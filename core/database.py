# core/database.py — PostgreSQL connection pool for atomic coordination
#
# Phase 4B0.1 — transactional claims for ActionContract execution.
# Single source of truth for DB connection — all atomic operations route through
# get_pool() to ensure serialization and cache consistency.
#
# Feature flag: FEATURE_ATOMIC_CLAIMS (default OFF)
# Only activated when explicitly enabled + PostgreSQL env vars configured.

from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

_pool: Optional[object] = None  # psycopg2.pool.ThreadedConnectionPool

# How many times get_conn() may discard a dead pooled connection and try
# again before giving up (returning None, i.e. fail closed).
_GET_CONN_ATTEMPTS = 2


def get_pool():
    """
    Lazy-initialize PostgreSQL connection pool.
    Returns None if PostgreSQL is not configured.

    Environment variables (all required):
      DATABASE_URL — full connection string (postgresql://user:password@host:port/dbname)
      or legacy format:
      DATABASE_HOST, DATABASE_PORT, DATABASE_NAME, DATABASE_USER, DATABASE_PASSWORD
    """
    global _pool

    if _pool is not None:
        return _pool

    try:
        import psycopg2
        from psycopg2 import pool
    except ImportError:
        logger.warning("psycopg2 not installed — atomic claims disabled")
        return None

    # Try DATABASE_URL first (Render standard)
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        try:
            _pool = pool.ThreadedConnectionPool(
                1, 5,
                db_url,
                connect_timeout=5
            )
            logger.info("PostgreSQL pool initialized from DATABASE_URL")
            return _pool
        except Exception as e:
            logger.error(f"Failed to initialize pool from DATABASE_URL: {e}")
            return None

    # Fall back to individual env vars
    host = os.getenv("DATABASE_HOST")
    port = os.getenv("DATABASE_PORT", "5432")
    name = os.getenv("DATABASE_NAME")
    user = os.getenv("DATABASE_USER")
    password = os.getenv("DATABASE_PASSWORD")

    if not all([host, name, user, password]):
        logger.debug("PostgreSQL env vars not fully configured — atomic claims disabled")
        return None

    try:
        _pool = pool.ThreadedConnectionPool(
            1, 5,
            host=host,
            port=int(port),
            database=name,
            user=user,
            password=password,
            connect_timeout=5
        )
        logger.info("PostgreSQL pool initialized from env vars")
        return _pool
    except Exception as e:
        logger.error(f"Failed to initialize pool from env vars: {e}")
        return None


def _is_usable(conn) -> bool:
    """
    True if a pooled connection is still alive.

    Neon scales an idle compute to zero after ~5 minutes and that closes
    every open connection; Render/Neon proxies also drop idle TCP
    connections. A connection that sat in the pool through that is dead,
    and the first query on it raises OperationalError. One `SELECT 1` round
    trip catches it before the caller uses it. The ping's implicit
    transaction is rolled back so the connection is handed out idle.
    """
    if conn is None or getattr(conn, "closed", 1):
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.rollback()
        return True
    except Exception as e:  # noqa: BLE001 — any failure means "don't use it"
        logger.warning(f"Discarding dead pooled PostgreSQL connection: {type(e).__name__}: {e}")
        return False


def _discard(pool, conn) -> None:
    """Return a connection to the pool closed, so the pool forgets it."""
    try:
        pool.putconn(conn, close=True)
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to discard connection: {e}")


def get_conn():
    """
    Get a live connection from the pool. Returns None if the pool is
    unavailable or no live connection could be obtained (callers fail
    closed on None).
    """
    pool = get_pool()
    if pool is None:
        return None
    for attempt in range(1, _GET_CONN_ATTEMPTS + 1):
        try:
            conn = pool.getconn()
        except Exception as e:
            logger.error(f"Failed to get connection from pool: {e}")
            return None
        if _is_usable(conn):
            return conn
        _discard(pool, conn)
    logger.error(
        f"No live PostgreSQL connection after {_GET_CONN_ATTEMPTS} attempts — database unreachable?"
    )
    return None


def release_conn(conn):
    """Release a connection back to the pool."""
    if conn is not None:
        pool = get_pool()
        if pool is not None:
            try:
                pool.putconn(conn)
            except Exception as e:
                # putconn() rolls back an unfinished transaction; on a broken
                # connection that raises BEFORE the pool forgets it, which
                # would leak the slot. Close it instead so the slot is freed.
                logger.error(f"Failed to release connection: {e}")
                _discard(pool, conn)
