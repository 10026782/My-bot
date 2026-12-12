# core/database_migrations.py — PostgreSQL migration runner
#
# Phase 4B0.1A — schema initialization for atomic coordination.
# Idempotent — safe to call repeatedly.
#
# CLI Usage:
#   python -m core.database_migrations
#
# Exits 0 on success (or no-op when PostgreSQL not configured).
# Exits 1 if any migration fails or PostgreSQL connection fails.
# Used as Render Pre-Deploy Command to ensure schema is initialized before app starts.

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


# Serializes concurrent migration runners (Render pre-deploy, gunicorn
# on_starting on a new instance, overlapping instances during a deploy).
# Transaction-scoped on purpose: pg_advisory_xact_lock is released at
# COMMIT/ROLLBACK, so it is safe behind a transaction-mode pooler (Neon's
# "-pooler" endpoint / PgBouncer), unlike a session-level advisory lock.
MIGRATION_LOCK_ID = 4_810_001

# Per-migration statement timeout. The migrations are small DDL files; this
# only exists so a lock wait or a hung statement can't block startup forever.
MIGRATION_STATEMENT_TIMEOUT = "60s"


def migration_files() -> list:
    """Sorted list of core/migrations/*.sql paths (empty if none)."""
    migrations_dir = Path(__file__).parent / "migrations"
    if not migrations_dir.exists():
        logger.warning(f"Migrations directory not found: {migrations_dir}")
        return []
    return sorted(migrations_dir.glob("*.sql"))


def apply_migrations(conn) -> bool:
    """
    Apply every core/migrations/*.sql file on an already-open connection.

    Each file runs in its own transaction, under MIGRATION_LOCK_ID and a
    local statement_timeout. All migration files are idempotent
    (IF NOT EXISTS / guarded DO blocks), so re-running them is a no-op.
    Returns True if every file succeeded, False on the first failure
    (that file's transaction is rolled back; earlier files stay committed).
    The caller owns the connection (open/close/release).
    """
    files = migration_files()
    if not files:
        logger.debug("No migration files found")
        return True

    for migration_file in files:
        try:
            with open(migration_file, "r") as f:
                sql = f.read()
            logger.info(f"Running migration: {migration_file.name}")
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (MIGRATION_STATEMENT_TIMEOUT,),
                )
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
                cur.execute(sql)
            conn.commit()
            logger.info(f"Migration succeeded: {migration_file.name}")
        except Exception as e:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001 — connection may already be dead
                pass
            logger.error(f"Migration failed ({migration_file.name}): {e}")
            return False

    logger.info("All migrations completed successfully")
    return True


def run_migrations() -> bool:
    """
    Run all pending migrations from core/migrations/*.sql.
    Returns True if all migrations succeeded, False if any failed.
    Returns True (no-op) if PostgreSQL not configured.
    """
    from core.database import get_conn, get_pool, release_conn

    # Configuration check only. (Previously this called get_conn() and never
    # released the result, leaking one pooled connection per run.)
    if get_pool() is None:
        logger.debug("PostgreSQL not configured — migrations skipped (no-op)")
        return True

    conn = None
    try:
        conn = get_conn()
        if conn is None:
            logger.error("Failed to get database connection for migrations")
            return False
        return apply_migrations(conn)
    except Exception as e:
        logger.error(f"Migration runner error: {e}")
        return False
    finally:
        if conn is not None:
            release_conn(conn)


# ══════════════════════════════════════════════════════════════════
# Startup migrations — run at server start (free-plan support)
# ══════════════════════════════════════════════════════════════════
#
# Render's Pre-Deploy Command (`python -m core.predeploy`) is only available
# on paid instance types. On the free web-service plan it never runs, so a
# fresh database (e.g. a new Neon project) would never get its tables.
# gunicorn.conf.py::on_starting calls on_starting_hook() below, which runs
# the SAME apply_migrations() once, in the gunicorn master, before any
# worker forks and before the listening socket is bound. Render's Start
# Command stays exactly `gunicorn app:app`.
#
#   * Own short-lived psycopg2 connection, closed before returning. It must
#     NOT touch core.database's global pool: a pooled socket opened in the
#     master would be inherited by the forked worker.
#   * Fail-open by default: on failure it logs CRITICAL and the server still
#     starts. FEATURE_ATOMIC_CLAIMS writes already fail closed without their
#     tables, and on the free plan this runs on every wake from sleep, so a
#     transient database blip must not take the whole bot down.
#     STARTUP_MIGRATIONS_STRICT=1 makes a failure abort the start instead;
#     STARTUP_MIGRATIONS=0 disables the hook.
#   * The Emergency Stop preflight is NOT run here: it is a deploy gate, and
#     the worker's run_startup_sequence() already hydrates Emergency Stop
#     state from Airtable on every start.
#
# Manual check, same code path as startup:
#   python3 -m core.database_migrations --startup

CONNECT_TIMEOUT_SECONDS = 10
CONNECT_ATTEMPTS = 2
CONNECT_RETRY_DELAY_SECONDS = 2

_FALSEY = {"0", "false", "no", "off"}
_TRUTHY = {"1", "true", "yes", "on"}


def startup_migrations_enabled() -> bool:
    return os.getenv("STARTUP_MIGRATIONS", "1").strip().lower() not in _FALSEY


def startup_migrations_strict() -> bool:
    return os.getenv("STARTUP_MIGRATIONS_STRICT", "0").strip().lower() in _TRUTHY


def _connect_kwargs():
    """
    Same configuration sources as core.database.get_pool(): DATABASE_URL
    first, then the legacy DATABASE_HOST/PORT/NAME/USER/PASSWORD set.
    Returns a kwargs dict for psycopg2.connect(), or None if not configured.
    """
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        return {"dsn": db_url, "connect_timeout": CONNECT_TIMEOUT_SECONDS}

    host = os.getenv("DATABASE_HOST")
    name = os.getenv("DATABASE_NAME")
    user = os.getenv("DATABASE_USER")
    password = os.getenv("DATABASE_PASSWORD")
    if not all([host, name, user, password]):
        return None
    return {
        "host": host,
        "port": int(os.getenv("DATABASE_PORT", "5432")),
        "dbname": name,
        "user": user,
        "password": password,
        "connect_timeout": CONNECT_TIMEOUT_SECONDS,
    }


def _connect(kwargs):
    """Open a dedicated connection, retrying once (a scaled-to-zero Neon
    compute wakes on the first connection attempt)."""
    import psycopg2

    last_error = None
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            return psycopg2.connect(**kwargs)
        except Exception as e:  # noqa: BLE001
            last_error = e
            logger.warning(
                f"[startup-migrations] connect attempt {attempt}/{CONNECT_ATTEMPTS} failed: "
                f"{type(e).__name__}: {e}"
            )
            if attempt < CONNECT_ATTEMPTS:
                time.sleep(CONNECT_RETRY_DELAY_SECONDS)
    raise last_error


def run_startup_migrations() -> bool:
    """
    Apply migrations on a dedicated connection. Returns True on success or
    when skipped (disabled / PostgreSQL not configured / psycopg2 missing),
    False on any failure. Never raises.
    """
    if not startup_migrations_enabled():
        logger.info("[startup-migrations] disabled (STARTUP_MIGRATIONS=0) — skipped")
        return True

    kwargs = _connect_kwargs()
    if kwargs is None:
        logger.info("[startup-migrations] PostgreSQL not configured — skipped")
        return True

    try:
        import psycopg2  # noqa: F401
    except ImportError:
        logger.warning("[startup-migrations] psycopg2 not installed — skipped")
        return True

    started = time.monotonic()
    conn = None
    try:
        conn = _connect(kwargs)
        ok = apply_migrations(conn)
    except Exception as e:  # noqa: BLE001 — must never crash the master by itself
        logger.error(f"[startup-migrations] error: {type(e).__name__}: {e}")
        ok = False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    elapsed = time.monotonic() - started
    if ok:
        logger.info(f"[startup-migrations] OK ({elapsed:.1f}s)")
    else:
        logger.critical(
            f"[startup-migrations] FAILED after {elapsed:.1f}s — database schema may be "
            f"missing or outdated; atomic-claims writes will fail closed until fixed"
        )
    return ok


def on_starting_hook() -> None:
    """Entry point for gunicorn.conf.py::on_starting. (Importing this module
    already ran logging.basicConfig with the same arguments as app.py, so the
    INFO lines below are visible from the gunicorn master and the forked
    worker's logging is unchanged.)"""
    ok = run_startup_migrations()
    if not ok and startup_migrations_strict():
        # Raising here makes gunicorn abort before binding the port.
        raise SystemExit("[startup-migrations] failed and STARTUP_MIGRATIONS_STRICT=1")


def main() -> int:
    """
    CLI entry point for migrations.
    Returns 0 on success, 1 on failure.
    """
    logger.info("PostgreSQL Migration Runner — Phase 4B0.1A Atomic Coordination")

    if run_migrations():
        logger.info("✅ Migration completed successfully")
        return 0
    else:
        logger.error("❌ Migration failed — aborting")
        return 1


if __name__ == "__main__":
    if "--startup" in sys.argv[1:]:
        sys.exit(0 if run_startup_migrations() else 1)
    exit_code = main()
    sys.exit(exit_code)
