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
import sys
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
    exit_code = main()
    sys.exit(exit_code)
