#!/usr/bin/env python3
"""
test_postgres_record_store.py — Airtable-shaped records on Neon (AIRTABLE-EXIT stage 1)

Unit tests for adapters/postgres_record_store.py against a scripted fake
connection (no database needed): transaction plumbing, error mapping,
the "outcome unknown" case, record shape, empty-value handling, ids and
page offsets. Then a real-PostgreSQL section that runs only when
DATABASE_URL points at a LOCAL database (CI's postgres service) and
psycopg2 is installed: it applies migration 008 and checks create / patch /
delete / get / list, paging, sorting and every query operation against the
SQL itself. The real section only ever touches rows of its own test table
name, and never runs against a remote database.
Same chk() convention as test_postgres_emergency_stop_store.py.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import adapters.postgres_record_store as mod
from adapters.postgres_record_store import PostgresRecordStore, RecordStoreError
from core import query_contract as q

passed = failed = 0


def chk(desc: str, cond: bool) -> None:
    global passed, failed
    if cond:
        print(f"✅ {desc}")
        passed += 1
    else:
        print(f"❌ {desc}")
        failed += 1


def raises(fn, exc=RecordStoreError):
    try:
        fn()
    except exc as e:
        return e
    return None


# ══════════════════════════════════════════════════════════════════
# Fake connection: answers scripted results, records every statement.
# ══════════════════════════════════════════════════════════════════

NOW = datetime(2026, 12, 6, 10, 0, 0, 123456, tzinfo=timezone.utc)


class FakeConn:
    def __init__(self, results=None, fail_sql=None, fail_commit=False):
        self.results = list(results or [])   # one entry per non-set_config statement
        self.fail_sql = fail_sql              # substring that makes execute raise
        self.fail_commit = fail_commit
        self.statements = []
        self.commits = self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("connection lost during commit")
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.statements.append((sql, params))
        if self.conn.fail_sql and self.conn.fail_sql in sql:
            raise RuntimeError("simulated db error")
        if sql.startswith("SELECT set_config"):
            self.rows = [("ok",)]
            return
        self.rows = list(self.conn.results.pop(0)) if self.conn.results else []

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


def make(conn, ids=None):
    released = []
    id_iter = iter(ids or [])
    store = PostgresRecordStore(
        connection_factory=lambda: conn,
        release_connection=released.append,
        id_factory=(lambda: next(id_iter)) if ids else mod.new_record_id,
    )
    return store, released


# ── record ids ────────────────────────────────────────────────────

rid = mod.new_record_id()
chk("new ids look like Airtable's (rec + 14 letters/digits)",
    re.fullmatch(r"rec[A-Za-z0-9]{14}", rid) is not None)
chk("new ids differ", len({mod.new_record_id() for _ in range(50)}) == 50)

# ── create ────────────────────────────────────────────────────────

conn = FakeConn(results=[[("recAAAAAAAAAAAAAA", {"Name": "x"}, NOW)]])
store, released = make(conn, ids=["recAAAAAAAAAAAAAA"])
rec = store.create("Tasks", {"Name": "x", "Note": "", "Tags": [], "Done": False, "Gone": None})
chk("create returns Airtable's record shape",
    rec == {"id": "recAAAAAAAAAAAAAA", "createdTime": "2026-12-06T10:00:00.123Z",
            "fields": {"Name": "x"}})
insert_sql, insert_params = conn.statements[-1]
chk("create stores only non-empty values", insert_params[2] == '{"Name": "x"}')
chk("create binds table and id as parameters", insert_params[:2] == ("Tasks", "recAAAAAAAAAAAAAA"))
chk("create commits once and releases the connection", conn.commits == 1 and released == [conn])
chk("each transaction sets a statement timeout and UTC",
    [s for s, _ in conn.statements[:2]] == [
        "SELECT set_config('statement_timeout', %s, true)",
        "SELECT set_config('TimeZone', 'UTC', true)",
    ])

# id clash: first insert returns nothing (ON CONFLICT DO NOTHING), second wins
conn = FakeConn(results=[[], [("recBBBBBBBBBBBBBB", {"A": 1}, NOW)]])
store, _ = make(conn, ids=["recAAAAAAAAAAAAAA", "recBBBBBBBBBBBBBB"])
rec = store.create("Tasks", {"A": 1})
chk("create retries with a new id when the id is taken", rec["id"] == "recBBBBBBBBBBBBBB")

conn = FakeConn(results=[[], [], []])
store, released = make(conn, ids=["recA1", "recA2", "recA3"])
err = raises(lambda: store.create("Tasks", {"A": 1}))
chk("create gives up after 3 taken ids", err is not None and not err.outcome_unknown)
chk("…and rolls back and releases", conn.rollbacks == 1 and conn.commits == 0 and released == [conn])

# ── errors ────────────────────────────────────────────────────────

conn = FakeConn(fail_sql="INSERT")
store, released = make(conn)
err = raises(lambda: store.create("Tasks", {"A": 1}))
chk("a failing statement → RecordStoreError, outcome known (nothing committed)",
    err is not None and err.outcome_unknown is False)
chk("…rolled back, connection released", conn.rollbacks == 1 and released == [conn])

conn = FakeConn(results=[[("recAAAAAAAAAAAAAA", {"A": 1}, NOW)]], fail_commit=True)
store, released = make(conn, ids=["recAAAAAAAAAAAAAA"])
err = raises(lambda: store.create("Tasks", {"A": 1}))
chk("a failing commit → outcome_unknown (the row may or may not exist)",
    err is not None and err.outcome_unknown is True)
chk("…connection still released", released == [conn])

store = PostgresRecordStore(connection_factory=lambda: None, release_connection=lambda c: None)
err = raises(lambda: store.get("Tasks", "recAAAAAAAAAAAAAA"))
chk("no connection → RecordStoreError", err is not None and "unavailable" in str(err))

# ── patch / delete / get ──────────────────────────────────────────

conn = FakeConn(results=[[("recAAAAAAAAAAAAAA",)]])
store, _ = make(conn)
ok = store.patch("Tasks", "recAAAAAAAAAAAAAA", {"Name": "y", "Note": None, "Tags": []})
sql, params = conn.statements[-1]
chk("patch returns True when the record exists", ok is True)
chk("patch merges new values and removes cleared ones",
    "(fields || %s::jsonb) - %s::text[]" in sql
    and params[0] == '{"Name": "y"}' and params[1] == ["Note", "Tags"])
chk("patch is scoped to the table", "table_name = %s AND record_id = %s" in sql
    and params[2:] == ("Tasks", "recAAAAAAAAAAAAAA"))

conn = FakeConn(results=[[]])
store, _ = make(conn)
chk("patch returns False when there is no such record",
    store.patch("Tasks", "recAAAAAAAAAAAAAA", {"A": 1}) is False)

conn = FakeConn(results=[[("recAAAAAAAAAAAAAA",)], []])
store, _ = make(conn)
chk("delete True when found", store.delete("Tasks", "recAAAAAAAAAAAAAA") is True)
chk("delete False when missing", store.delete("Tasks", "recAAAAAAAAAAAAAA") is False)

conn = FakeConn(results=[[("recAAAAAAAAAAAAAA", '{"A": 1}', NOW)], []])
store, _ = make(conn)
chk("get parses fields given as JSON text",
    store.get("Tasks", "recAAAAAAAAAAAAAA")["fields"] == {"A": 1})
chk("get returns None when missing", store.get("Tasks", "recAAAAAAAAAAAAAA") is None)

# ── list: paging and offsets (SQL shape) ──────────────────────────

rows = [(f"rec{i:014d}", {"N": i}, NOW) for i in range(3)]
conn = FakeConn(results=[rows])
store, _ = make(conn)
page, nxt = store.list("Tasks", "", page_size=2)
sql, params = conn.statements[-1]
chk("list asks for one extra row to know about a next page",
    sql.endswith("LIMIT %s") and params[-1] == 3)
chk("list returns page_size records and a neon offset", len(page) == 2 and nxt == "neon:2")
chk("list orders by created time then id",
    "ORDER BY created_time ASC, record_id ASC" in sql)

conn = FakeConn(results=[rows[2:]])
store, _ = make(conn)
page, nxt = store.list("Tasks", "", page_size=2, offset="neon:2")
sql, params = conn.statements[-1]
chk("second page uses OFFSET and ends", "OFFSET %s" in sql and params[-1] == 2 and nxt is None)

conn = FakeConn(results=[rows[:2]])
store, _ = make(conn)
page, nxt = store.list("Tasks", "", max_records=2, page_size=100)
chk("max_records caps the total: no next page at the cap", len(page) == 2 and nxt is None)

conn = FakeConn()
store, _ = make(conn)
chk("an offset past max_records returns nothing without a query",
    store.list("Tasks", "", max_records=2, offset="neon:2") == ([], None) and conn.statements == [])

for bad in ("itrXYZ/rec1", "neon:abc", "neon:-1"):
    chk(f"bad offset {bad!r} is refused", raises(lambda: make(FakeConn())[0].list("T", "", offset=bad)) is not None)

chk("a raw formula is refused before any query",
    raises(lambda: make(FakeConn())[0].list("T", "{A}='1'")) is not None)
chk("a bad sort direction is refused",
    raises(lambda: make(FakeConn())[0].list("T", "", sort=[{"field": "A", "direction": "up"}])) is not None)

conn = FakeConn(results=[[("recAAAAAAAAAAAAAA", {"A": 1, "B": 2}, NOW)]])
store, _ = make(conn)
page, _ = store.list("Tasks", "", fields=["A"])
chk("fields projection keeps only the asked fields", page[0]["fields"] == {"A": 1})

conn = FakeConn(results=[[]])
store, _ = make(conn)
store.list("Tasks", "", sort=[{"field": "Due", "direction": "desc"}, {"field": "Name"}])
sql, params = conn.statements[-1]
chk("sort: each field bound as a parameter, desc NULLS LAST, asc NULLS FIRST",
    "(fields -> %s) DESC NULLS LAST, (fields -> %s) ASC NULLS FIRST" in sql
    and params == ("Tasks", "Due", "Name"))


# ══════════════════════════════════════════════════════════════════
# Real PostgreSQL (local only)
# ══════════════════════════════════════════════════════════════════

db_url = os.getenv("DATABASE_URL", "")
host = urlparse(db_url).hostname if db_url else None
try:
    import psycopg2  # noqa: F401
    have_psycopg2 = True
except ImportError:
    have_psycopg2 = False

if db_url and host in ("localhost", "127.0.0.1") and have_psycopg2:
    import psycopg2

    T = "__test_airtable_records__"
    pg = psycopg2.connect(db_url)
    with pg.cursor() as cur:
        cur.execute(Path("core/migrations/008_airtable_records.sql").read_text(encoding="utf-8"))
        cur.execute("DELETE FROM airtable_records WHERE table_name IN (%s, %s)", (T, T + "_other"))
    pg.commit()

    real = PostgresRecordStore(connection_factory=lambda: pg, release_connection=lambda c: None)

    a = real.create(T, {"Name": "Alpha", "Amount": 10, "Tags": ["x", "y"], "Done": True,
                        "Due": "2026-12-01", "Owner": {"name": "Eli", "id": "usr1"}})
    b = real.create(T, {"Name": "beta", "Amount": "25.5", "Due": "2026-12-20T15:30:00.000Z"})
    c = real.create(T, {"Name": "Gamma", "Note": "café ☕", "Due": "not a date"})
    real.create(T + "_other", {"Name": "Alpha"})

    chk("real: created ids look like Airtable's",
        all(re.fullmatch(r"rec[A-Za-z0-9]{14}", r["id"]) for r in (a, b, c)))
    chk("real: get returns the record with unicode intact",
        real.get(T, c["id"])["fields"]["Note"] == "café ☕")
    chk("real: get of another table's id is None", real.get(T + "_other", a["id"]) is None)

    def names(query, **kw):
        records, _ = real.list(T, query, **kw)
        return sorted(r["fields"].get("Name") for r in records)

    chk("real: empty query lists only this table", names("") == ["Alpha", "Gamma", "beta"])
    chk("real: equals text", names(q.equals("Name", "Alpha")) == ["Alpha"])
    chk("real: equals is case-sensitive by default", names(q.equals("Name", "alpha")) == [])
    chk("real: equals case_insensitive", names(q.equals("Name", "alpha", case_insensitive=True)) == ["Alpha"])
    chk("real: equals number (numeric string counts)", names(q.equals("Amount", 25.5)) == ["beta"])
    chk("real: equals 0 matches a blank number like Airtable", names(q.equals("Amount", 0)) == ["Gamma"])
    chk("real: checkbox ticked", names(q.equals("Done", True)) == ["Alpha"])
    chk("real: checkbox unticked includes missing", names(q.equals("Done", False)) == ["Gamma", "beta"])
    chk("real: not_equals keeps blanks", names(q.not_equals("Name", "Alpha")) == ["Gamma", "beta"])
    chk("real: contains is case-insensitive", names(q.contains("Name", "ALP")) == ["Alpha"])
    chk("real: contains case_sensitive", names(q.contains("Name", "ALP", case_sensitive=True)) == [])
    chk("real: array_contains on a list field", names(q.array_contains("Tags", "y")) == ["Alpha"])
    chk("real: a collaborator object compares by its name", names(q.equals("Owner", "Eli")) == ["Alpha"])
    chk("real: record_id_equals", names(q.record_id_equals(b["id"])) == ["beta"])
    chk("real: greater_or_equal", names(q.greater_or_equal("Amount", 10)) == ["Alpha", "beta"])
    chk("real: before a date (non-dates left out)", names(q.before("Due", "2026-12-10")) == ["Alpha"])
    chk("real: after a date", names(q.after("Due", "2026-12-10")) == ["beta"])
    chk("real: NOT(before) still leaves out the non-date row",
        names(q.negate(q.before("Due", "2026-12-10"))) == ["beta"])
    chk("real: same_day with a datetime in UTC", names(q.same_day("Due", "2026-12-20")) == ["beta"])
    chk("real: created after TODAY()-1 day matches all new rows",
        names(q.after(q.created_time(), q.date_add(q.today(), -1, "days"))) == ["Alpha", "Gamma", "beta"])
    chk("real: all_of / any_of",
        names(q.all_of(q.any_of(q.equals("Name", "Alpha"), q.equals("Name", "beta")),
                       q.greater_or_equal("Amount", 20))) == ["beta"])

    # patch: change, add and clear
    chk("real: patch existing", real.patch(T, a["id"], {"Name": "Alpha2", "Tags": [], "New": "n"}) is True)
    after_patch = real.get(T, a["id"])["fields"]
    chk("real: patch merged and cleared",
        after_patch.get("Name") == "Alpha2" and "Tags" not in after_patch and after_patch.get("New") == "n"
        and after_patch.get("Amount") == 10)
    chk("real: patch of a missing record is False", real.patch(T, "recZZZZZZZZZZZZZZ", {"A": 1}) is False)
    chk("real: patch can't reach another table's record", real.patch(T + "_other", a["id"], {"A": 1}) is False)

    # get_by_field
    chk("real: get_by_field finds by text", real.get_by_field(T, "Name", "beta")["id"] == b["id"])
    chk("real: get_by_field none", real.get_by_field(T, "Name", "nope") is None)

    # sorting and paging
    by_amount, _ = real.list(T, "", sort=[{"field": "Amount", "direction": "desc"}])
    chk("real: sort desc puts blanks last",
        [r["fields"].get("Name") for r in by_amount][-1] == "Gamma")
    p1, o1 = real.list(T, "", page_size=2)
    p2, o2 = real.list(T, "", page_size=2, offset=o1)
    chk("real: two pages cover every row once",
        len(p1) == 2 and len(p2) == 1 and o2 is None
        and len({r["id"] for r in p1 + p2}) == 3)
    capped, oc = real.list(T, "", max_records=1, page_size=100)
    chk("real: max_records=1 returns one row and no next page", len(capped) == 1 and oc is None)

    # created time is in Airtable's format and recent
    created = datetime.strptime(a["createdTime"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    chk("real: createdTime is recent UTC", abs(datetime.now(timezone.utc) - created) < timedelta(minutes=5))

    # constraints
    with pg.cursor() as cur:
        try:
            cur.execute("INSERT INTO airtable_records (table_name, record_id) VALUES (%s, %s)", (T, "bad"))
            bad_id_rejected = False
        except Exception:
            bad_id_rejected = True
    pg.rollback()
    chk("real: a malformed record id is rejected by the table", bad_id_rejected)

    chk("real: delete", real.delete(T, c["id"]) is True and real.get(T, c["id"]) is None)
    chk("real: delete again is False", real.delete(T, c["id"]) is False)

    with pg.cursor() as cur:
        cur.execute(Path("core/migrations/008_airtable_records.sql").read_text(encoding="utf-8"))
        cur.execute("SELECT count(*) FROM airtable_records WHERE table_name = %s", (T,))
        count_after_rerun = cur.fetchone()[0]
        cur.execute("DELETE FROM airtable_records WHERE table_name IN (%s, %s)", (T, T + "_other"))
    pg.commit()
    chk("real: running migration 008 again keeps the data", count_after_rerun == 2)
    pg.close()
else:
    print("\n(real PostgreSQL section skipped: needs a local DATABASE_URL and psycopg2)")


print(f"\n{passed} passed, {failed} failed")

if __name__ == "__main__":
    sys.exit(0 if failed == 0 else 1)
