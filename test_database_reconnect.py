#!/usr/bin/env python3
"""
test_database_reconnect.py — dead pooled connections after a Neon suspend

Neon scales an idle compute to zero after ~5 minutes, which closes every
open connection. core.database.get_conn() must notice a dead pooled
connection, drop it from the pool, and hand out a fresh one; and
release_conn() must not leak a pool slot when putconn() fails on a broken
connection. Fake pool/connections only, except section 5, which kills a
real pooled backend with pg_terminate_backend() when DATABASE_URL is set
(CI's Postgres service) and is skipped otherwise.
"""

from __future__ import annotations

import os
import sys
from unittest.mock import patch

import core.database as cdb

passed = failed = 0


def chk(desc: str, cond: bool) -> None:
    global passed, failed
    if cond:
        print(f"✅ {desc}")
        passed += 1
    else:
        print(f"❌ {desc}")
        failed += 1


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.queries.append(sql)
        if self.conn.dead:
            raise RuntimeError("server closed the connection unexpectedly")


class FakeConn:
    def __init__(self, dead=False, closed=0):
        self.dead = dead
        self.closed = closed
        self.queries = []
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def rollback(self):
        self.rollbacks += 1


class FakePool:
    def __init__(self, conns, putconn_error_once=False):
        self._conns = list(conns)
        self.handed = []
        self.put = []  # (conn, close)
        self.putconn_error_once = putconn_error_once

    def getconn(self):
        if not self._conns:
            raise RuntimeError("connection pool exhausted")
        c = self._conns.pop(0)
        self.handed.append(c)
        return c

    def putconn(self, conn, close=False):
        if self.putconn_error_once and not close:
            self.putconn_error_once = False
            raise RuntimeError("rollback failed: connection broken")
        self.put.append((conn, close))


# ══════════════════════════════════════════════════════════════════
# 1. Healthy connection
# ══════════════════════════════════════════════════════════════════
print("\n── healthy connection ─────────────────")
good = FakeConn()
pool = FakePool([good])
with patch.object(cdb, "get_pool", return_value=pool):
    got = cdb.get_conn()
chk("live connection is returned", got is good)
chk("live connection is pinged once with SELECT 1", good.queries == ["SELECT 1"])
chk("ping's transaction is rolled back (connection handed out idle)", good.rollbacks == 1)
chk("nothing discarded", pool.put == [])


# ══════════════════════════════════════════════════════════════════
# 2. Dead connection (server side closed it) -> replaced
# ══════════════════════════════════════════════════════════════════
print("\n── dead connection is replaced ────────")
dead, fresh = FakeConn(dead=True), FakeConn()
pool = FakePool([dead, fresh])
with patch.object(cdb, "get_pool", return_value=pool):
    got = cdb.get_conn()
chk("fresh connection is returned after a dead one", got is fresh)
chk("dead connection is put back with close=True", pool.put == [(dead, True)])

closed, fresh = FakeConn(closed=2), FakeConn()
pool = FakePool([closed, fresh])
with patch.object(cdb, "get_pool", return_value=pool):
    got = cdb.get_conn()
chk("connection already marked closed is replaced without a ping",
    got is fresh and closed.queries == [])
chk("closed connection is discarded from the pool", pool.put == [(closed, True)])


# ══════════════════════════════════════════════════════════════════
# 3. Database really down -> None (fail closed), bounded attempts
# ══════════════════════════════════════════════════════════════════
print("\n── database down ──────────────────────")
d1, d2, d3 = FakeConn(dead=True), FakeConn(dead=True), FakeConn(dead=True)
pool = FakePool([d1, d2, d3])
with patch.object(cdb, "get_pool", return_value=pool):
    got = cdb.get_conn()
chk("all dead -> None (callers fail closed)", got is None)
chk("bounded: only _GET_CONN_ATTEMPTS connections tried", len(pool.handed) == cdb._GET_CONN_ATTEMPTS)
chk("every tried connection discarded", all(close for (_, close) in pool.put) and len(pool.put) == cdb._GET_CONN_ATTEMPTS)

pool = FakePool([])
with patch.object(cdb, "get_pool", return_value=pool):
    chk("pool exhausted -> None", cdb.get_conn() is None)
with patch.object(cdb, "get_pool", return_value=None):
    chk("no pool -> None", cdb.get_conn() is None)


# ══════════════════════════════════════════════════════════════════
# 4. release_conn() frees the slot when putconn fails
# ══════════════════════════════════════════════════════════════════
print("\n── release_conn ───────────────────────")
c = FakeConn()
pool = FakePool([], putconn_error_once=True)
with patch.object(cdb, "get_pool", return_value=pool):
    cdb.release_conn(c)
chk("failed putconn -> connection discarded with close=True", pool.put == [(c, True)])

c = FakeConn()
pool = FakePool([])
with patch.object(cdb, "get_pool", return_value=pool):
    cdb.release_conn(c)
chk("normal release -> plain putconn", pool.put == [(c, False)])

chk("pool class is thread-safe (gunicorn runs gthread with 4 threads)",
    "ThreadedConnectionPool(" in open(cdb.__file__).read()
    and "SimpleConnectionPool(" not in open(cdb.__file__).read())


# ══════════════════════════════════════════════════════════════════
# 5. Real database: a killed pooled backend is replaced
# ══════════════════════════════════════════════════════════════════
print("\n── real database (optional) ───────────")
try:
    import psycopg2  # noqa: F401
    _have_psycopg2 = True
except ImportError:
    _have_psycopg2 = False

db_url = os.environ.get("DATABASE_URL")
if db_url and _have_psycopg2:
    saved_pool = cdb._pool
    cdb._pool = None
    try:
        conn = cdb.get_conn()
        chk("real DB: first connection obtained", conn is not None)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid = cur.fetchone()[0]
        conn.rollback()
        cdb.release_conn(conn)

        killer = psycopg2.connect(db_url, connect_timeout=10)
        killer.autocommit = True
        with killer.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
            chk("real DB: pooled backend terminated (simulated Neon suspend)", cur.fetchone()[0] is True)
        killer.close()

        conn2 = cdb.get_conn()
        chk("real DB: get_conn() returns a connection after the kill", conn2 is not None)
        with conn2.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid2 = cur.fetchone()[0]
            cur.execute("SELECT 1")
            chk("real DB: the new connection works", cur.fetchone()[0] == 1)
        chk("real DB: it is a different backend", pid2 != pid)
        conn2.rollback()
        cdb.release_conn(conn2)
    finally:
        if cdb._pool is not None:
            try:
                cdb._pool.closeall()
            except Exception:
                pass
        cdb._pool = saved_pool
else:
    print("⏭️  skipped (no DATABASE_URL or psycopg2 not installed)")


print(f"\n{'=' * 50}\n{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
