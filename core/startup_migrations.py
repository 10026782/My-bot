# core/startup_migrations.py — run database migrations at server start
#
# Why: Render's Pre-Deploy Command (`python -m core.predeploy`) is only
# available on paid instance types. On the free web-service plan it never
# runs, so a fresh database (e.g. a new Neon project) would never get its
# tables. This runs the SAME idempotent migrations
# (core.database_migrations.apply_migrations) from gunicorn's `on_starting`
# hook — once, in the gunicorn master, before any worker forks and before
# the listening socket is bound, so no request can arrive before the
# schema exists.
#
# Called from gunicorn.conf.py::on_starting. Render's Start Command stays
# exactly `gunicorn app:app` — no dashboard change needed.
#
# Design constraints:
#   * Uses its own short-lived psycopg2 connection and closes it before
#     returning. It must NOT touch core.database's global pool: this runs in
#     the gunicorn master, and a pooled socket opened here would be inherited
#     by the forked worker.
#   * Fail-open by default: on failure it logs CRITICAL and lets the server
#     start. FEATURE_ATOMIC_CLAIMS writes already fail closed without their
#     tables, and on the free plan this runs on every wake from sleep — a
#     transient database blip must not take the whole bot (Telegram webhook,
#     TMA) down. Set STARTUP_MIGRATIONS_STRICT=1 to make a failure abort the
#     server start instead.
#   * STARTUP_MIGRATIONS=0 disables it entirely (e.g. if the pre-deploy
#     command is kept and startup time matters).
#   * The Emergency Stop preflight is NOT run here: it is a deploy gate, and
#     the worker's run_startup_sequence() already hydrates Emergency Stop
#     state from Airtable on every start.
#
# CLI (manual check, same code path as startup):
#   python3 -m core.startup_migrations

from __future__ import annotations

import logging
import os
import sys
import time

logger = logging.getLogger(__name__)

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

    from core.database_migrations import apply_migrations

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


def _configure_logging() -> None:
    # Byte-identical to app.py's (and core.database_migrations') basicConfig,
    # so configuring the root logger here in the gunicorn master changes
    # nothing for the forked worker; without it, INFO lines emitted before
    # app.py is imported would be dropped.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def on_starting_hook() -> None:
    """Entry point for gunicorn.conf.py::on_starting."""
    _configure_logging()
    ok = run_startup_migrations()
    if not ok and startup_migrations_strict():
        # Raising here makes gunicorn abort before binding the port.
        raise SystemExit("[startup-migrations] failed and STARTUP_MIGRATIONS_STRICT=1")


def main() -> int:
    _configure_logging()
    return 0 if run_startup_migrations() else 1


if __name__ == "__main__":
    sys.exit(main())
