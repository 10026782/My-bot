#!/usr/bin/env python3
"""
test_startup_migrations.py — migrations at server start (free-plan support)

Covers the startup hook in core/database_migrations.py (gunicorn
on_starting -> on_starting_hook / run_startup_migrations), apply_migrations() (per-file transaction +
transaction-scoped advisory lock) and the run_migrations() connection-leak
fix. Fake connections only, except section 9, which runs the real
migrations twice against DATABASE_URL when one is configured (CI's
Postgres service) and is skipped otherwise.
"""

from __future__ import annotations

import os
import sys
import types
from unittest.mock import patch

_DB_ENV_KEYS = (
    "DATABASE_URL", "DATABASE_HOST", "DATABASE_PORT", "DATABASE_NAME",
    "DATABASE_USER", "DATABASE_PASSWORD",
    "STARTUP_MIGRATIONS", "STARTUP_MIGRATIONS_STRICT",
)
_REAL_DATABASE_URL = os.environ.get("DATABASE_URL")

_pre_import_modules = set(sys.modules)
import core.database_migrations as dm  # noqa: E402
sm = dm  # the startup hook lives in the same module
import core.database as cdb  # noqa: E402
_new_modules_from_import = set(sys.modules) - _pre_import_modules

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
        self.conn.executed.append((sql, params))
        if self.conn.fail_on is not None and self.conn.fail_on in sql:
            raise RuntimeError("boom")


class FakeConn:
    def __init__(self, fail_on=None):
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.closed_calls = 0
        self.fail_on = fail_on

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed_calls += 1


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in _DB_ENV_KEYS}
    env.update(extra)
    return patch.dict(os.environ, env, clear=True)


fake_psycopg2 = types.ModuleType("psycopg2")
fake_psycopg2.connect = lambda **kw: (_ for _ in ()).throw(AssertionError("real connect called"))
MIGRATION_FILES = dm.migration_files()


# ══════════════════════════════════════════════════════════════════
# 0. Import boundary
# ══════════════════════════════════════════════════════════════════
print("\n── import boundary ────────────────────")
chk("importing core.database_migrations does not import psycopg2",
    "psycopg2" not in _new_modules_from_import or "psycopg2" in _pre_import_modules)
chk("there are migration files to apply", len(MIGRATION_FILES) > 0)


# ══════════════════════════════════════════════════════════════════
# 1. Skips
# ══════════════════════════════════════════════════════════════════
print("\n── skips ──────────────────────────────")
with clean_env(STARTUP_MIGRATIONS="0", DATABASE_URL="postgresql://x/y"), \
     patch.object(sm, "_connect") as m_connect:
    chk("STARTUP_MIGRATIONS=0 -> True", sm.run_startup_migrations() is True)
    chk("STARTUP_MIGRATIONS=0 -> never connects", m_connect.call_count == 0)

with clean_env(), patch.object(sm, "_connect") as m_connect:
    chk("no database configured -> True (no-op)", sm.run_startup_migrations() is True)
    chk("no database configured -> never connects", m_connect.call_count == 0)


# ══════════════════════════════════════════════════════════════════
# 2. Success path
# ══════════════════════════════════════════════════════════════════
print("\n── success path ───────────────────────")
conn = FakeConn()
with clean_env(DATABASE_URL="postgresql://u:p@h/db"), \
     patch.dict(sys.modules, {"psycopg2": fake_psycopg2}), \
     patch.object(sm, "_connect", return_value=conn) as m_connect, \
     patch.object(cdb, "get_pool") as m_pool, \
     patch.object(cdb, "get_conn") as m_get_conn:
    ok = sm.run_startup_migrations()
    chk("success -> True", ok is True)
    chk("connect called once with DATABASE_URL as dsn",
        m_connect.call_count == 1 and m_connect.call_args[0][0].get("dsn") == "postgresql://u:p@h/db")
    chk("global pool is never touched in the master (get_pool not called)", m_pool.call_count == 0)
    chk("global pool is never touched in the master (get_conn not called)", m_get_conn.call_count == 0)

chk("one commit per migration file", conn.commits == len(MIGRATION_FILES))
chk("no rollback on success", conn.rollbacks == 0)
chk("dedicated connection closed exactly once", conn.closed_calls == 1)
locks = [p for (s, p) in conn.executed if "pg_advisory_xact_lock" in s]
chk("transaction-scoped advisory lock taken once per file", len(locks) == len(MIGRATION_FILES))
chk("advisory lock uses MIGRATION_LOCK_ID", all(p == (dm.MIGRATION_LOCK_ID,) for p in locks))
chk("no session-level advisory lock is used",
    not any("pg_advisory_lock(" in s for (s, _) in conn.executed))
timeouts = [p for (s, p) in conn.executed if "statement_timeout" in s]
chk("local statement_timeout set once per file", len(timeouts) == len(MIGRATION_FILES))
# Order inside each file's transaction: timeout, lock, then the migration SQL.
first_three = [s for (s, _) in conn.executed[:3]]
chk("per-file order is timeout -> lock -> migration SQL",
    "statement_timeout" in first_three[0] and "pg_advisory_xact_lock" in first_three[1]
    and first_three[2] == MIGRATION_FILES[0].read_text())


# ══════════════════════════════════════════════════════════════════
# 3. A failing migration
# ══════════════════════════════════════════════════════════════════
print("\n── failing migration ──────────────────")
marker = MIGRATION_FILES[1].read_text()[:40] if len(MIGRATION_FILES) > 1 else MIGRATION_FILES[0].read_text()[:40]
conn = FakeConn(fail_on=marker)
with clean_env(DATABASE_URL="postgresql://u:p@h/db"), \
     patch.dict(sys.modules, {"psycopg2": fake_psycopg2}), \
     patch.object(sm, "_connect", return_value=conn):
    ok = sm.run_startup_migrations()
chk("failing migration -> False", ok is False)
chk("failing migration -> rolled back", conn.rollbacks == 1)
chk("failing migration -> later files not attempted",
    conn.commits == (1 if len(MIGRATION_FILES) > 1 else 0))
chk("failing migration -> connection still closed", conn.closed_calls == 1)


# ══════════════════════════════════════════════════════════════════
# 4. Connection failure, fail-open vs strict
# ══════════════════════════════════════════════════════════════════
print("\n── connection failure ─────────────────")
with clean_env(DATABASE_URL="postgresql://u:p@h/db"), \
     patch.dict(sys.modules, {"psycopg2": fake_psycopg2}), \
     patch.object(sm, "_connect", side_effect=RuntimeError("neon down")):
    try:
        ok = sm.run_startup_migrations()
        chk("connect failure -> returns False (does not raise)", ok is False)
    except Exception:
        chk("connect failure -> returns False (does not raise)", False)
    try:
        sm.on_starting_hook()
        chk("default (fail-open): hook does not abort the server", True)
    except SystemExit:
        chk("default (fail-open): hook does not abort the server", False)

with clean_env(DATABASE_URL="postgresql://u:p@h/db", STARTUP_MIGRATIONS_STRICT="1"), \
     patch.dict(sys.modules, {"psycopg2": fake_psycopg2}), \
     patch.object(sm, "_connect", side_effect=RuntimeError("neon down")):
    try:
        sm.on_starting_hook()
        chk("STARTUP_MIGRATIONS_STRICT=1: hook aborts the server", False)
    except SystemExit:
        chk("STARTUP_MIGRATIONS_STRICT=1: hook aborts the server", True)

attempts = []


def _flaky_connect(**kw):
    attempts.append(kw)
    if len(attempts) == 1:
        raise RuntimeError("compute waking up")
    return "conn"


flaky = types.ModuleType("psycopg2")
flaky.connect = _flaky_connect
with patch.dict(sys.modules, {"psycopg2": flaky}), patch.object(sm.time, "sleep"):
    got = sm._connect({"dsn": "x", "connect_timeout": 10})
chk("_connect retries once after a failed attempt", got == "conn" and len(attempts) == 2)


# ══════════════════════════════════════════════════════════════════
# 5. Legacy env vars
# ══════════════════════════════════════════════════════════════════
print("\n── configuration sources ──────────────")
with clean_env(DATABASE_HOST="h", DATABASE_NAME="n", DATABASE_USER="u", DATABASE_PASSWORD="p"):
    kw = sm._connect_kwargs()
chk("legacy DATABASE_* vars are honored",
    kw is not None and kw["host"] == "h" and kw["dbname"] == "n" and kw["port"] == 5432)
with clean_env(DATABASE_HOST="h"):
    chk("partial legacy config -> not configured", sm._connect_kwargs() is None)


# ══════════════════════════════════════════════════════════════════
# 6. run_migrations() no longer leaks a pooled connection
# ══════════════════════════════════════════════════════════════════
print("\n── run_migrations leak fix ────────────")
conn = FakeConn()
with patch.object(cdb, "get_pool", return_value=object()), \
     patch.object(cdb, "get_conn", return_value=conn) as m_get, \
     patch.object(cdb, "release_conn") as m_rel:
    ok = dm.run_migrations()
chk("run_migrations -> True", ok is True)
chk("run_migrations checks out exactly one connection", m_get.call_count == 1)
chk("run_migrations releases that connection", m_rel.call_count == 1 and m_rel.call_args[0][0] is conn)

with patch.object(cdb, "get_pool", return_value=None), \
     patch.object(cdb, "get_conn") as m_get:
    chk("run_migrations without a pool -> True (no-op)", dm.run_migrations() is True)
    chk("run_migrations without a pool -> no connection checked out", m_get.call_count == 0)


# ══════════════════════════════════════════════════════════════════
# 7. gunicorn.conf.py wiring
# ══════════════════════════════════════════════════════════════════
print("\n── gunicorn.conf.py wiring ────────────")
ns: dict = {}
with open("gunicorn.conf.py") as f:
    exec(compile(f.read(), "gunicorn.conf.py", "exec"), ns)
chk("gunicorn.conf.py defines on_starting", callable(ns.get("on_starting")))
chk("gunicorn.conf.py still pins workers = 1", ns.get("workers") == 1)
chk("gunicorn.conf.py still defines post_worker_init", callable(ns.get("post_worker_init")))
with patch("core.database_migrations.on_starting_hook") as m_hook:
    ns["on_starting"](object())
chk("on_starting calls core.database_migrations.on_starting_hook", m_hook.call_count == 1)


# ══════════════════════════════════════════════════════════════════
# 8. predeploy CLI path still uses run_migrations
# ══════════════════════════════════════════════════════════════════
print("\n── predeploy unchanged ────────────────")
import core.predeploy  # noqa: E402
with patch("core.database_migrations.run_migrations", return_value=True) as m_mig, \
     patch("core.emergency_stop_preflight.run_preflight", return_value=0):
    chk("core.predeploy.main() still exits 0 via run_migrations", core.predeploy.main() == 0)
    chk("core.predeploy.main() calls run_migrations once", m_mig.call_count == 1)


# ══════════════════════════════════════════════════════════════════
# 9. Real database (CI Postgres) — idempotent, runs twice
# ══════════════════════════════════════════════════════════════════
print("\n── real database (optional) ───────────")
try:
    import psycopg2 as _real_psycopg2  # noqa: F401
    _have_psycopg2 = True
except ImportError:
    _have_psycopg2 = False

if _REAL_DATABASE_URL and _have_psycopg2:
    with clean_env(DATABASE_URL=_REAL_DATABASE_URL):
        first = sm.run_startup_migrations()
        second = sm.run_startup_migrations()
    chk("real DB: first run succeeds", first is True)
    chk("real DB: second run succeeds (idempotent)", second is True)
    c = _real_psycopg2.connect(_REAL_DATABASE_URL, connect_timeout=10)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT to_regclass('public.action_execution_claims') IS NOT NULL")
            chk("real DB: action_execution_claims exists", cur.fetchone()[0] is True)
            cur.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'")
            chk("real DB: no advisory lock left behind", cur.fetchone()[0] == 0)
    finally:
        c.close()
else:
    print("⏭️  skipped (no DATABASE_URL or psycopg2 not installed)")


print(f"\n{'=' * 50}\n{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
