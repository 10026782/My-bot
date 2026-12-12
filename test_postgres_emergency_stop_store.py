#!/usr/bin/env python3
"""
test_postgres_emergency_stop_store.py — emergency stop flags on Neon

Unit tests for adapters/postgres_emergency_stop_store.py against an
in-memory fake connection (no database needed), plus a real-PostgreSQL
section that runs only when DATABASE_URL points at a LOCAL database
(CI's postgres service) and psycopg2 is installed. The real section never
runs against a remote database, because it deletes the table's rows.
Mirrors test_airtable_emergency_stop_store.py's chk() convention.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import urlparse

import adapters.postgres_emergency_stop_store as mod
from adapters.postgres_emergency_stop_store import PostgresEmergencyStopStore
from core.emergency_stop import (
    KNOWN_EMERGENCY_STOP_FLAG_NAMES,
    EmergencyStopManager,
    FlagRecord,
    ReadResult,
)

passed = failed = 0


def chk(desc: str, cond: bool) -> None:
    global passed, failed
    if cond:
        print(f"✅ {desc}")
        passed += 1
    else:
        print(f"❌ {desc}")
        failed += 1


KNOWN = ("EMERGENCY_STOP_ALL", "EMERGENCY_STOP_WHATSAPP")


# ══════════════════════════════════════════════════════════════════
# Fake connection: an in-memory emergency_stop_flags table that
# understands exactly the adapter's SQL constants.
# ══════════════════════════════════════════════════════════════════

class FakeDB:
    def __init__(self, rows=None):
        # committed state: name -> dict
        self.rows = {r[0]: {"enabled": r[1], "operation_id": r[2]} for r in (rows or [])}
        self.fail_on = set()   # SQL constants (or "select_timeout") that raise
        self.commits = 0
        self.rollbacks = 0
        self.raw_rows = None   # override SELECT output (for malformed data tests)
        self.statements = []


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._result = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        db = self.conn.db
        db.statements.append(sql)
        if sql in db.fail_on:
            raise RuntimeError("simulated db error")
        pending = self.conn.pending
        if sql.startswith("SELECT set_config"):
            self._result = [("5s",)]
        elif sql == mod._SELECT_SQL:
            if db.raw_rows is not None:
                self._result = list(db.raw_rows)
            else:
                state = {**db.rows, **pending}
                self._result = [(n, v["enabled"], v["operation_id"]) for n, v in state.items()]
        elif sql == mod._SEED_SQL:
            name, enabled, op = params[0], params[1], params[2]
            if name not in db.rows and name not in pending:
                pending[name] = {"enabled": enabled, "operation_id": op}
            self._result = []
        elif sql == mod._UPSERT_SQL:
            name, enabled, op = params[0], params[1], params[2]
            pending[name] = {"enabled": enabled, "operation_id": op}
            self._result = []
        elif sql == mod._CONDITIONAL_UPSERT_SQL:
            name, enabled, op, expected = params[0], params[1], params[2], params[6]
            current = pending.get(name) or db.rows.get(name)
            if current is None or current["operation_id"] == expected:
                pending[name] = {"enabled": enabled, "operation_id": op}
                self._result = [(name,)]
            else:
                self._result = []
        elif sql == mod._READBACK_SQL:
            state = {**db.rows, **pending}
            v = state.get(params[0])
            self._result = [(v["enabled"], v["operation_id"])] if v else []
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchall(self):
        return self._result

    def fetchone(self):
        return self._result[0] if self._result else None


class FakeConn:
    def __init__(self, db):
        self.db = db
        self.pending = {}

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.db.rows.update(self.pending)
        self.pending = {}
        self.db.commits += 1

    def rollback(self):
        self.pending = {}
        self.db.rollbacks += 1


def make_store(db, *, known=KNOWN, seed=None, conn_none=False, clock=None, retry=300.0):
    released = []

    def get_conn():
        return None if conn_none else FakeConn(db)

    def release(conn):
        released.append(conn)

    kwargs = dict(
        connection_factory=get_conn,
        release_connection=release,
        seed_source_factory=seed,
        seed_retry_seconds=retry,
    )
    if clock is not None:
        kwargs["clock"] = clock
    return PostgresEmergencyStopStore(known_flag_names=known, **kwargs), released


class FakeSource:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def read(self):
        self.calls += 1
        return self.result


# ══════════════════════════════════════════════════════════════════
print("\n── constructor ──────────────────────")
try:
    PostgresEmergencyStopStore(known_flag_names=(), connection_factory=lambda: None,
                               release_connection=lambda c: None)
    chk("empty known_flag_names raises ValueError", False)
except ValueError:
    chk("empty known_flag_names raises ValueError", True)

# ══════════════════════════════════════════════════════════════════
print("\n── read(): success ──────────────────")
db = FakeDB([("EMERGENCY_STOP_ALL", True, "op-a"), ("EMERGENCY_STOP_WHATSAPP", False, None)])
store, released = make_store(db)
r = store.read()
chk("status == ok", r.status == "ok")
chk("flags parsed", r.flags == {
    "EMERGENCY_STOP_ALL": FlagRecord(True, "op-a"),
    "EMERGENCY_STOP_WHATSAPP": FlagRecord(False, None),
})
chk("connection released", len(released) == 1)
chk("statement timeout set before the query", db.statements[0].startswith("SELECT set_config"))

db = FakeDB([("EMERGENCY_STOP_ALL", False, "o"), ("EMERGENCY_STOP_WHATSAPP", False, "o"),
             ("EMERGENCY_STOP_EXTRA", True, "o")])
store, _ = make_store(db)
r = store.read()
chk("extra unknown flag kept, like the Airtable adapter", r.status == "ok" and "EMERGENCY_STOP_EXTRA" in r.flags)

# ══════════════════════════════════════════════════════════════════
print("\n── read(): failures fail closed ─────")
store, released = make_store(FakeDB(), conn_none=True)
r = store.read()
chk("no connection -> unavailable", r.status == "unavailable" and "connection unavailable" in r.error)
chk("nothing to release when no connection", released == [])

db = FakeDB([("EMERGENCY_STOP_ALL", False, "o")])
db.fail_on.add(mod._SELECT_SQL)
store, released = make_store(db)
r = store.read()
chk("query error -> unavailable", r.status == "unavailable" and "simulated db error" in r.error)
chk("query error rolls back", db.rollbacks == 1)
chk("query error still releases the connection", len(released) == 1)

db = FakeDB([("EMERGENCY_STOP_ALL", False, "o")])
store, _ = make_store(db)
r = store.read()
chk("missing known flag -> invalid", r.status == "invalid" and "EMERGENCY_STOP_WHATSAPP" in r.error)

db = FakeDB()
db.raw_rows = [("EMERGENCY_STOP_ALL", None, "o"), ("EMERGENCY_STOP_WHATSAPP", False, "o")]
store, _ = make_store(db)
r = store.read()
chk("non-boolean enabled -> invalid", r.status == "invalid" and "not a boolean" in r.error)

db = FakeDB()
db.raw_rows = [("  ", False, "o"), ("EMERGENCY_STOP_ALL", False, "o"), ("EMERGENCY_STOP_WHATSAPP", False, "o")]
store, _ = make_store(db)
r = store.read()
chk("blank flag_name -> invalid", r.status == "invalid")

db = FakeDB()
db.raw_rows = [("EMERGENCY_STOP_ALL", False, "o"), ("EMERGENCY_STOP_ALL ", True, "o"),
               ("EMERGENCY_STOP_WHATSAPP", False, "o")]
store, _ = make_store(db)
r = store.read()
chk("duplicate after trimming -> invalid", r.status == "invalid" and "duplicate" in r.error)

db = FakeDB()
db.raw_rows = [object()]
store, _ = make_store(db)
r = store.read()
chk("unexpected row shape -> invalid internal_error", r.status == "invalid" and r.error.startswith("internal_error"))

db = FakeDB()
store, _ = make_store(db)  # no seed source
r = store.read()
chk("empty table without a seed source -> invalid (fail closed)", r.status == "invalid")

# ══════════════════════════════════════════════════════════════════
print("\n── one-time seed from Airtable ──────")
src = FakeSource(ReadResult(status="ok", flags={
    "EMERGENCY_STOP_ALL": FlagRecord(True, "op-at-all"),
    "EMERGENCY_STOP_WHATSAPP": FlagRecord(False, "op-at-wa"),
}))
db = FakeDB()
store, _ = make_store(db, seed=lambda: src)
r = store.read()
chk("empty table seeded, read is ok", r.status == "ok")
chk("an active Airtable stop stays active after seeding", r.flags["EMERGENCY_STOP_ALL"].enabled is True)
chk("operation ids carried over", r.flags["EMERGENCY_STOP_WHATSAPP"].operation_id == "op-at-wa")
chk("seed committed to the table", db.rows["EMERGENCY_STOP_ALL"]["enabled"] is True)
r2 = store.read()
chk("second read does not call the seed source again", src.calls == 1 and r2.status == "ok")

db = FakeDB([("EMERGENCY_STOP_ALL", False, "o")])
src = FakeSource(ReadResult(status="ok", flags={
    "EMERGENCY_STOP_ALL": FlagRecord(True, "x"), "EMERGENCY_STOP_WHATSAPP": FlagRecord(True, "x")}))
store, _ = make_store(db, seed=lambda: src)
r = store.read()
chk("partially filled table is never auto-filled (invalid, no seed call)", r.status == "invalid" and src.calls == 0)

now = [1000.0]
src = FakeSource(ReadResult(status="unavailable", error="airtable down"))
db = FakeDB()
store, _ = make_store(db, seed=lambda: src, clock=lambda: now[0], retry=300.0)
r = store.read()
chk("seed source unavailable -> invalid, table stays empty", r.status == "invalid" and db.rows == {})
chk("seed error is reported", "airtable down" in r.error)
store.read()
chk("seed not retried inside the retry window", src.calls == 1)
now[0] += 301
src.result = ReadResult(status="ok", flags={
    "EMERGENCY_STOP_ALL": FlagRecord(False, "a"), "EMERGENCY_STOP_WHATSAPP": FlagRecord(False, "b")})
r = store.read()
chk("seed retried after the window and succeeds", src.calls == 2 and r.status == "ok")

src = FakeSource(ReadResult(status="ok", flags={"EMERGENCY_STOP_ALL": FlagRecord(False, "a")}))
db = FakeDB()
store, _ = make_store(db, seed=lambda: src)
r = store.read()
chk("seed source missing a known flag -> not seeded, invalid", r.status == "invalid" and db.rows == {})

def _boom():
    raise RuntimeError("cannot build airtable store")

db = FakeDB()
store, _ = make_store(db, seed=_boom)
r = store.read()
chk("seed factory raising -> invalid, never raises", r.status == "invalid" and "cannot build" in r.error)

src = FakeSource(ReadResult(status="ok", flags={
    "EMERGENCY_STOP_ALL": FlagRecord(True, "a"), "EMERGENCY_STOP_WHATSAPP": FlagRecord(False, "b")}))
db = FakeDB()
db.fail_on.add(mod._SEED_SQL)
store, _ = make_store(db, seed=lambda: src)
r = store.read()
chk("seed insert failure rolls back and reads invalid", r.status == "invalid" and db.rows == {} and db.rollbacks >= 1)

# ══════════════════════════════════════════════════════════════════
print("\n── write() ──────────────────────────")
W = dict(updated_by="owner", source="tma_owner_stop", reason="test")
db = FakeDB([("EMERGENCY_STOP_ALL", False, "op-1"), ("EMERGENCY_STOP_WHATSAPP", False, "op-1")])
store, released = make_store(db)
w = store.write("EMERGENCY_STOP_ALL", True, operation_id="op-2", **W)
chk("unconditional write ok and verified", w.ok and w.verified and not w.conflict)
chk("row updated", db.rows["EMERGENCY_STOP_ALL"] == {"enabled": True, "operation_id": "op-2"})
chk("write + readback each release their connection", len(released) == 2)

w = store.write("EMERGENCY_STOP_ALL", False, operation_id="op-3", expected_operation_id="op-2", **W)
chk("conditional write with matching operation id applies", w.ok and w.verified
    and db.rows["EMERGENCY_STOP_ALL"]["enabled"] is False)

w = store.write("EMERGENCY_STOP_ALL", True, operation_id="op-4", expected_operation_id="stale", **W)
chk("conditional write with stale operation id -> conflict, nothing changed",
    (not w.ok) and w.conflict and db.rows["EMERGENCY_STOP_ALL"]["operation_id"] == "op-3")

w = store.write("EMERGENCY_STOP_EMAIL", True, operation_id="op-e", expected_operation_id="anything", **W)
chk("conditional write on a missing row inserts (Airtable parity)", w.ok and "EMERGENCY_STOP_EMAIL" in db.rows)

store, _ = make_store(FakeDB(), conn_none=True)
w = store.write("EMERGENCY_STOP_ALL", True, operation_id="x", **W)
chk("no connection -> ok=False, never raises", (not w.ok) and not w.verified)

db = FakeDB([("EMERGENCY_STOP_ALL", False, "op-1")])
db.fail_on.add(mod._UPSERT_SQL)
store, _ = make_store(db)
w = store.write("EMERGENCY_STOP_ALL", True, operation_id="x", **W)
chk("write error -> ok=False, rolled back", (not w.ok) and db.rollbacks == 1 and db.rows["EMERGENCY_STOP_ALL"]["enabled"] is False)

db = FakeDB([("EMERGENCY_STOP_ALL", False, "op-1")])
db.fail_on.add(mod._READBACK_SQL)
store, _ = make_store(db)
w = store.write("EMERGENCY_STOP_ALL", True, operation_id="x", **W)
chk("readback error -> ok=True, verified=False", w.ok and not w.verified)

# ══════════════════════════════════════════════════════════════════
print("\n── with EmergencyStopManager ────────")
db = FakeDB([(n, False, "op") for n in KNOWN_EMERGENCY_STOP_FLAG_NAMES])
store, _ = make_store(db, known=KNOWN_EMERGENCY_STOP_FLAG_NAMES)
t = [0.0]
mgr = EmergencyStopManager(store=store, clock=lambda: t[0], ttl_seconds=900.0)
chk("all clear evaluates unblocked", mgr.evaluate("EMERGENCY_STOP_ALL").blocked is False)
reads_before = db.statements.count(mod._SELECT_SQL)
t[0] = 120.0
mgr.evaluate("EMERGENCY_STOP_AUTOMATION")
chk("inside the cache window the store is not read again", db.statements.count(mod._SELECT_SQL) == reads_before)
mgr.write("EMERGENCY_STOP_ALL", True, operation_id="op-stop", updated_by="o", source="tma_owner_stop", reason="r")
chk("a stop written through the manager blocks at once, despite the long cache",
    mgr.evaluate("EMERGENCY_STOP_ALL").blocked is True)
db.fail_on.add(mod._SELECT_SQL)
t[0] = 120.0 + 901
chk("database down after the cache expires -> blocked (fail closed)",
    mgr.evaluate("EMERGENCY_STOP_WHATSAPP").blocked is True)

# ══════════════════════════════════════════════════════════════════
# Real PostgreSQL (CI's local service only)
# ══════════════════════════════════════════════════════════════════
db_url = os.getenv("DATABASE_URL", "")
host = urlparse(db_url).hostname if db_url else None
try:
    import psycopg2  # noqa: F401
    have_psycopg2 = True
except ImportError:
    have_psycopg2 = False

if db_url and host in ("localhost", "127.0.0.1") and have_psycopg2:
    print("\n── real PostgreSQL (local) ──────────")
    from core.database import get_conn, release_conn
    from core.database_migrations import apply_migrations

    conn = get_conn()
    chk("local database reachable", conn is not None)
    if conn is not None:
        chk("migrations apply (incl. 007)", apply_migrations(conn))
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {mod.TABLE}")
        conn.commit()
        release_conn(conn)

        src = FakeSource(ReadResult(status="ok", flags={
            n: FlagRecord(n == "EMERGENCY_STOP_AI", f"seed-{n}") for n in KNOWN_EMERGENCY_STOP_FLAG_NAMES}))
        real = PostgresEmergencyStopStore(seed_source_factory=lambda: src)
        r = real.read()
        chk("real: empty table seeded and read ok", r.status == "ok")
        chk("real: seeded active stop preserved", r.status == "ok" and r.flags["EMERGENCY_STOP_AI"].enabled is True)
        w = real.write("EMERGENCY_STOP_ALL", True, operation_id="real-1", **W)
        chk("real: upsert verified", w.ok and w.verified)
        w = real.write("EMERGENCY_STOP_ALL", False, operation_id="real-2", expected_operation_id="nope", **W)
        chk("real: stale conditional write -> conflict", w.conflict and not w.ok)
        w = real.write("EMERGENCY_STOP_ALL", False, operation_id="real-2", expected_operation_id="real-1", **W)
        chk("real: matching conditional write verified", w.ok and w.verified)
        r = real.read()
        chk("real: read reflects writes", r.status == "ok" and r.flags["EMERGENCY_STOP_ALL"] == FlagRecord(False, "real-2"))

        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {mod.TABLE}")
        conn.commit()
        release_conn(conn)
else:
    print("\n(real PostgreSQL section skipped: needs a local DATABASE_URL and psycopg2)")


print(f"\n{'='*40}")
print(f"adapters/postgres_emergency_stop_store.py tests: {passed} passed, {failed} failed")

if __name__ == "__main__":
    sys.exit(0 if failed == 0 else 1)
