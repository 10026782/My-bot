#!/usr/bin/env python3
"""
test_airtable_neon_copy.py — copy, compare and restore for AIRTABLE-EXIT stage 1

Covers scripts/airtable_neon_copy.py (compare logic, field warnings, the
refusal for a Neon-only table, re-sync of a dual-write table, dry run vs apply),
scripts/neon_backup_restore.py, the gateway's always-Airtable full read
(at_list_all_from_airtable, paging with a fake HTTP client) and the store's
put_copies/dump. A real-PostgreSQL section runs only when DATABASE_URL
points at a LOCAL database and psycopg2 is installed, and only touches rows
of its own test table names.
Same chk() convention as test_postgres_record_store.py.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from adapters.postgres_record_store import PostgresRecordStore, RecordStoreError
from scripts import airtable_neon_copy as copy
from scripts import neon_backup_restore as restore_mod

passed = failed = 0


def chk(desc: str, cond: bool) -> None:
    global passed, failed
    if cond:
        print(f"✅ {desc}")
        passed += 1
    else:
        print(f"❌ {desc}")
        failed += 1


def raises(fn, exc=Exception):
    try:
        fn()
    except exc as e:  # noqa: BLE001
        return e
    return None


def rec(n: int, fields: dict, created: str = "2026-12-01T10:00:00.000Z") -> dict:
    return {"id": f"rec{n:014d}", "createdTime": created, "fields": fields}


# ── compare ───────────────────────────────────────────────────────────

src = [rec(1, {"A": 1}), rec(2, {"A": 2}), rec(3, {"A": 3, "Done": False, "Empty": ""})]
dst = [rec(1, {"A": 1}), rec(2, {"A": 99}), rec(3, {"A": 3}), rec(4, {"A": 4})]
result = copy.compare(src, dst)
chk("compare: counts both sides", result["airtable"] == 3 and result["neon"] == 4)
chk("compare: empty values don't count as a difference", result["matching"] == 2)
chk("compare: a changed field is 'different'", result["different"] == ["rec00000000000002"])
chk("compare: a record only in Neon is reported, not counted as missing",
    result["only_in_neon"] == ["rec00000000000004"] and result["missing_in_neon"] == [])
result = copy.compare([rec(5, {"A": 1})], [])
chk("compare: a record not yet in Neon is 'missing'", result["missing_in_neon"] == ["rec00000000000005"])
result = copy.compare([rec(1, {"A": 1}, "2026-12-01T10:00:00.000Z")],
                      [rec(1, {"A": 1}, "2026-12-02T10:00:00.000Z")])
chk("compare: a different createdTime is 'different'", result["different"] == ["rec00000000000001"])
result = copy.compare([rec(1, {"A": 1}, "2026-12-01T10:00:00.000Z")],
                      [rec(1, {"A": 1}, "2026-12-01T10:00:00Z")])
chk("compare: the same instant written two ways matches", result["matching"] == 1)

schema = {"fields": [
    {"name": "Total", "type": "formula"}, {"name": "Client", "type": "multipleRecordLinks"},
    {"name": "Files", "type": "multipleAttachments"}, {"name": "Name", "type": "singleLineText"},
    {"name": "Count", "type": "count"}, {"name": "Seen", "type": "multipleLookupValues"},
]}
kinds = copy.field_kinds(schema)
chk("field kinds: computed fields found",
    kinds["computed"] == ["Count", "Seen", "Total"])
chk("field kinds: links and attachments found",
    kinds["links"] == ["Client"] and kinds["attachments"] == ["Files"])
chk("field kinds: no schema → nothing", copy.field_kinds(None) == {"computed": [], "links": [], "attachments": []})


# ── run_table ─────────────────────────────────────────────────────────

class Fake:
    def __init__(self, airtable, neon=None, routed=False, schema=None, schema_error=None,
                 neon_only=False):
        self.airtable = airtable
        self.neon = list(neon or [])
        self.routed = routed or neon_only
        self.neon_only = neon_only
        self.schema = schema
        self.schema_error = schema_error
        self.writes = []

    def kw(self):
        return dict(read_airtable=lambda t: self.airtable,
                    read_neon=lambda t: list(self.neon),
                    write_neon=self.write,
                    read_schema=self.read_schema,
                    is_routed=lambda t: self.routed,
                    is_neon_only=lambda t: self.neon_only)

    def read_schema(self, t):
        if self.schema_error:
            raise self.schema_error
        return self.schema

    def write(self, table, records):
        self.writes.append((table, records))
        ids = {r["id"] for r in self.neon}
        self.neon = [r for r in self.neon if r["id"] not in {x["id"] for x in records}] + list(records)
        return {"inserted": len([r for r in records if r["id"] not in ids]), "updated": 0, "unchanged": 0}


fake = Fake(src, schema=schema)
report = copy.run_table("Interaction Log", apply=False, **fake.kw())
chk("dry run writes nothing", fake.writes == [] and not report["applied"])
chk("dry run reports counts", report["before"]["airtable"] == 3 and report["before"]["missing_in_neon"] == 3)
chk("dry run reports field warnings", report["fields"]["computed"] == ["Count", "Seen", "Total"])
chk("dry run: a table not yet copied is not 'ok' (exit still 0 without --apply)", copy.table_ok(report) is False)

fake = Fake(src, schema=schema)
report = copy.run_table("Interaction Log", apply=True, **fake.kw())
chk("apply writes the Airtable records once", len(fake.writes) == 1 and fake.writes[0][1] == src)
chk("apply compares again afterwards", report["after"]["matching"] == 3 and copy.table_ok(report))

fake = Fake(src, routed=True)
report = copy.run_table("Interaction Log", apply=True, **fake.kw())
chk("apply re-syncs a routed table written to both stores (Airtable is the full copy)",
    len(fake.writes) == 1 and copy.table_ok(report))

fake = Fake(src, neon_only=True)
report = copy.run_table("Interaction Log", apply=True, **fake.kw())
chk("apply refuses a Neon-only table", "error" in report and fake.writes == [])
chk("…and that counts as a failure", copy.table_ok(report) is False)
report = copy.run_table("Interaction Log", apply=False, **Fake(src, routed=True).kw())
chk("dry run of a routed table still compares", report["routed_to_neon"] and "before" in report)

report = copy.run_table("T", apply=False, **Fake(src, schema_error=RuntimeError("meta down")).kw())
chk("a schema failure only adds a note", "schema_error" in report and report["before"]["airtable"] == 3)

att = [rec(1, {"Files": [{"url": "u"}]}), rec(2, {"Files": []}), rec(3, {"A": 1})]
report = copy.run_table("T", apply=False, **Fake(att, schema=schema).kw())
chk("records with files are counted", report["attachment_records"] == 1)
text = copy.report_text(report)
chk("report text names the frozen, link and attachment fields",
    "frozen" in text and "Client" in text and "URLs expire" in text)
chk("report text never prints field values", "u'" not in text and "'url'" not in text)

refusal = copy.report_text(copy.run_table("T", apply=True, **Fake(src, neon_only=True).kw()))
chk("refusal text says so", "REFUSED" in refusal)


# ── restore ───────────────────────────────────────────────────────────

fake = Fake([], neon=[rec(1, {"A": "new"}), rec(9, {"A": 9})])
reports = restore_mod.restore({"T": [rec(1, {"A": "old"}), rec(2, {"A": 2})]}, apply=False,
                              read_neon=lambda t: list(fake.neon), write_neon=fake.write)
chk("restore dry run: counts, writes nothing",
    fake.writes == [] and reports[0]["before"]["different"] == 1 and reports[0]["before"]["missing_in_neon"] == 1)
reports = restore_mod.restore({"T": [rec(1, {"A": "old"}), rec(2, {"A": 2})]}, apply=True,
                              read_neon=lambda t: list(fake.neon), write_neon=fake.write)
chk("restore apply: writes the file's records and matches afterwards",
    len(fake.writes) == 1 and restore_mod.restored_ok(reports[0]))
chk("restore never deletes: a record only in Neon stays",
    any(r["id"] == "rec00000000000009" for r in fake.neon))


# ── gateway: always-Airtable full read ────────────────────────────────

import tools.airtable_gateway as gw  # noqa: E402


class Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)
        self.url = "https://api.airtable.com/x"
        self.reason_phrase = "x"

    def json(self):
        return self._payload


calls = []


def fake_get(url, headers=None, params=None, timeout=None):
    calls.append(dict(params))
    if "offset" not in params:
        return Resp(200, {"records": [rec(1, {})], "offset": "itr1/rec1"})
    return Resp(200, {"records": [rec(2, {})]})


env = {"AIRTABLE_API_KEY": "k", "AIRTABLE_BASE_ID": "appX", "NEON_TABLES": "Interaction Log"}
with patch.dict(os.environ, env), patch.object(gw.httpx, "get", side_effect=fake_get):
    got = gw.at_list_all_from_airtable("Interaction Log")
chk("full read pages through every Airtable page", [r["id"] for r in got] == [
    "rec00000000000001", "rec00000000000002"] and calls[1]["offset"] == "itr1/rec1")
chk("full read reads Airtable even when the table is routed to Neon", len(calls) == 2)

with patch.dict(os.environ, env), patch.object(gw.httpx, "get", return_value=Resp(500, {})):
    err = raises(lambda: gw.at_list_all_from_airtable("T"), gw.AirtableLookupError)
chk("full read: HTTP error → AirtableLookupError", err is not None)
with patch.dict(os.environ, env), patch.object(gw.httpx, "get", side_effect=OSError("down")):
    err = raises(lambda: gw.at_list_all_from_airtable("T"), gw.AirtableLookupError)
chk("full read: network error → AirtableLookupError", err is not None)
with patch.dict(os.environ, env), patch.object(gw.httpx, "get", return_value=Resp(200, {"records": {}})):
    err = raises(lambda: gw.at_list_all_from_airtable("T"), gw.AirtableLookupError)
chk("full read: a malformed page is refused", err is not None)


# ── store: put_copies input checks (no database) ──────────────────────

class NoConn:
    def __call__(self):
        raise AssertionError("must not connect")


store = PostgresRecordStore(connection_factory=NoConn(), release_connection=lambda c: None)
for bad, why in (
    ({"id": "bad", "createdTime": "2026-12-01T10:00:00.000Z", "fields": {}}, "bad id"),
    ({"id": "rec00000000000001", "fields": {}}, "no createdTime"),
    ({"id": "rec00000000000001", "createdTime": "yesterday", "fields": {}}, "bad createdTime"),
    ({"id": "rec00000000000001", "createdTime": "2026-12-01T10:00:00.000Z", "fields": []}, "fields not an object"),
):
    chk(f"put_copies refuses {why} before touching the database",
        raises(lambda: store.put_copies("T", [bad]), RecordStoreError) is not None)
chk("put_copies refuses the same id twice in one batch",
    raises(lambda: store.put_copies("T", [rec(1, {}), rec(1, {})]), RecordStoreError) is not None)


# ── real PostgreSQL (local only) ──────────────────────────────────────

db_url = os.getenv("DATABASE_URL", "")
host = urlparse(db_url).hostname if db_url else None
try:
    import psycopg2  # noqa: F401
    have_psycopg2 = True
except ImportError:
    have_psycopg2 = False

if db_url and host in ("localhost", "127.0.0.1") and have_psycopg2:
    import psycopg2

    T = "__test_copy_records__"
    OTHER = T + "_other"
    pg = psycopg2.connect(db_url)
    with pg.cursor() as cur:
        cur.execute(Path("core/migrations/008_airtable_records.sql").read_text(encoding="utf-8"))
        cur.execute("DELETE FROM airtable_records WHERE table_name IN (%s, %s)", (T, OTHER))
    pg.commit()
    real = PostgresRecordStore(connection_factory=lambda: pg, release_connection=lambda c: None)

    ids = ["recCopyTestAAAAAAA"[:17], "recCopyTestBBBBBBB"[:17]]
    batch = [
        {"id": ids[0], "createdTime": "2026-11-01T08:00:00.000Z", "fields": {"Name": "a", "N": 1, "Gone": ""}},
        {"id": ids[1], "createdTime": "2026-11-02T08:00:00.000Z", "fields": {"Name": "ב", "Tags": ["x"]}},
    ]
    counts = real.put_copies(T, batch)
    chk("real: first copy inserts every record", counts == {"inserted": 2, "updated": 0, "unchanged": 0})
    got = real.get(T, ids[0])
    chk("real: copied record keeps its id and createdTime",
        got["id"] == ids[0] and got["createdTime"] == "2026-11-01T08:00:00.000Z")
    chk("real: copied record drops empty values", got["fields"] == {"Name": "a", "N": 1})
    chk("real: copying again changes nothing", real.put_copies(T, batch) == {"inserted": 0, "updated": 0, "unchanged": 2})
    batch[1] = {**batch[1], "fields": {"Name": "ב2"}}
    chk("real: a changed record is updated, the rest left",
        real.put_copies(T, batch) == {"inserted": 0, "updated": 1, "unchanged": 1})
    chk("real: an update replaces the fields (a removed field goes)",
        real.get(T, ids[1])["fields"] == {"Name": "ב2"})
    chk("real: Neon now matches the batch", copy.compare(batch, real.list(T)[0])["matching"] == 2)

    err = raises(lambda: real.put_copies(OTHER, [batch[0], rec(7, {})]), RecordStoreError)
    chk("real: an id that belongs to another table stops the batch", err is not None and "another table" in str(err))
    chk("real: …and nothing of that batch was written", real.get(OTHER, "rec00000000000007") is None)
    chk("real: copy never deletes: one record copied alone leaves the other",
        real.put_copies(T, [batch[0]])["unchanged"] == 1 and real.get(T, ids[1]) is not None)

    grouped = real.dump()
    chk("real: dump groups records by table", [r["id"] for r in grouped.get(T, [])] == ids)
    chk("real: dump keeps the Airtable record shape", grouped[T][0]["createdTime"] == "2026-11-01T08:00:00.000Z")

    with pg.cursor() as cur:
        cur.execute("DELETE FROM airtable_records WHERE table_name IN (%s, %s)", (T, OTHER))
    pg.commit()
    pg.close()
else:
    print("\n(real PostgreSQL section skipped: needs a local DATABASE_URL and psycopg2)")


print(f"\n{passed} passed, {failed} failed")

if __name__ == "__main__":
    sys.exit(0 if failed == 0 else 1)
