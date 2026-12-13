#!/usr/bin/env python3
"""
test_airtable_neon_routing.py — NEON_TABLES routing in the gateway (AIRTABLE-EXIT stage 1)

Checks tools/airtable_gateway.py and tools/airtable_read_adapter.py:
  1. With NEON_TABLES empty (the default) nothing changes: every call goes
     to Airtable and adapters.postgres_record_store is never imported.
  2. A table listed in NEON_TABLES and NEON_ONLY_TABLES goes to the Neon
     store for every gateway operation, and Airtable (httpx) is never called
     for it; other tables still go to Airtable.
  3. For that table a Neon failure fails closed exactly like an Airtable
     failure (False / None / failed / outcome_unknown / AirtableLookupError)
     and never falls back to Airtable.
  5. Dual write (a table in NEON_TABLES only, the default once listed):
     reads come from Neon; every write goes to Airtable first and the record
     Airtable sends back is copied into Neon. An Airtable failure leaves
     Neon untouched; a Neon failure after Airtable succeeded keeps a create
     "created" (with the error), makes a patch/delete False, and logs it.
  4. The read adapter hands the Query itself to Neon (not a rendered
     formula), and a hand-built formula string on a listed table fails.
No network, no database. Same chk() convention as the other tests.
"""

from __future__ import annotations

import importlib.abc
import os
import sys
from unittest.mock import MagicMock, patch

os.environ.pop("NEON_TABLES", None)
os.environ.pop("NEON_ONLY_TABLES", None)

import tools.airtable_gateway as gw
import tools.airtable_read_adapter as ra
from adapters.postgres_record_store import RecordStoreError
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


T = "__neon_test__"          # a table name the schema validator passes through
OTHER = "__airtable_test__"
REC = "recAAAAAAAAAAAAAA"


def http_ok(payload=None, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload if payload is not None else {"id": REC, "fields": {}}
    response.text = ""
    return response


def fake_httpx():
    mock = MagicMock()
    for verb in ("get", "post", "patch", "delete"):
        getattr(mock, verb).return_value = http_ok({"id": REC, "fields": {}, "records": []})
    return mock


class FakeStore:
    def __init__(self, fail=None, outcome_unknown=False):
        self.calls = []
        self.fail = fail
        self.outcome_unknown = outcome_unknown
        self.records = {}

    def _maybe_fail(self, name):
        if self.fail in (name, "all"):
            raise RecordStoreError(f"simulated {name} failure", outcome_unknown=self.outcome_unknown)

    def create(self, table, fields):
        self.calls.append(("create", table, fields))
        self._maybe_fail("create")
        record = {"id": REC, "createdTime": "2026-12-06T10:00:00.000Z", "fields": dict(fields)}
        self.records[REC] = record
        return record

    def patch(self, table, record_id, fields):
        self.calls.append(("patch", table, record_id, fields))
        self._maybe_fail("patch")
        return record_id in self.records

    def delete(self, table, record_id):
        self.calls.append(("delete", table, record_id))
        self._maybe_fail("delete")
        return self.records.pop(record_id, None) is not None

    def get(self, table, record_id):
        self.calls.append(("get", table, record_id))
        self._maybe_fail("get")
        return self.records.get(record_id)

    def get_by_field(self, table, field, value):
        self.calls.append(("get_by_field", table, field, value))
        self._maybe_fail("get_by_field")
        for record in self.records.values():
            if str(record["fields"].get(field)) == str(value):
                return record
        return None

    def put_copies(self, table, records):
        self.calls.append(("put_copies", table, records))
        self._maybe_fail("put_copies")
        for record in records:
            self.records[record["id"]] = record
        return {"inserted": len(records), "updated": 0, "unchanged": 0}

    def list(self, table, query="", **kw):
        self.calls.append(("list", table, query, kw))
        self._maybe_fail("list")
        if isinstance(query, str) and query.strip():
            raise RecordStoreError("query not supported on Neon: hand-built formula")
        return list(self.records.values()), None


def use_store(store):
    gw._neon_store_instance = store


# ══════════════════════════════════════════════════════════════════
# 1. Default: NEON_TABLES empty → Airtable only, store never imported
# ══════════════════════════════════════════════════════════════════

print("\n── default (NEON_TABLES empty) ──────")

chk("no table is routed by default", gw.neon_tables() == frozenset() and not gw.is_neon_table(T))
with patch.dict(os.environ, {"NEON_TABLES": " , "}):
    chk("blank entries route nothing", gw.neon_tables() == frozenset() and not gw.is_neon_table(T))
with patch.dict(os.environ, {"NEON_TABLES": f" {T} , Tasks ,"}):
    chk("names are comma-separated and trimmed", gw.neon_tables() == frozenset({T, "Tasks"}))
    chk("matching is exact (no partial names)", not gw.is_neon_table("Task"))


class BlockStoreImport(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name == "adapters.postgres_record_store":
            raise ImportError("blocked: the Neon store must not load by default")
        return None


saved = sys.modules.pop("adapters.postgres_record_store", None)
blocker = BlockStoreImport()
sys.meta_path.insert(0, blocker)
gw._neon_store_instance = None
http = fake_httpx()
try:
    with patch.object(gw, "httpx", http), patch.dict(os.environ, {"AIRTABLE_BASE_ID": "appTEST", "AIRTABLE_API_KEY": "k"}):
        ok_patch = gw.airtable_patch(T, REC, {"Name": "x"})
        created = gw.airtable_create(T, {"Name": "x"})
        gw.at_get_by_field(T, "Name", "x")
        gw.at_get_record(T, REC)
        gw.at_list_by_formula(T, "{Name}='x'")
        gw.at_list_page(T, "")
        gw.airtable_delete(T, REC)
        ra.list_records(T, q.equals("Name", "x"))
    default_ok = True
    loaded_during = "adapters.postgres_record_store" in sys.modules
except ImportError as e:
    loaded_during = True
    default_ok = False
    print("   ", e)
finally:
    sys.meta_path.remove(blocker)
    if saved is not None:
        sys.modules["adapters.postgres_record_store"] = saved

chk("default: every operation ran without loading the Neon store", default_ok)
chk("default: the store module was never imported", not loaded_during)
chk("default: the store singleton was never created", gw._neon_store_instance is None)
chk("default: writes and reads went to Airtable",
    http.patch.called and http.post.called and http.delete.called and http.get.call_count >= 5)
chk("default: the read adapter still renders a formula for Airtable",
    any("filterByFormula" in (c.kwargs.get("params") or {}) and
        c.kwargs["params"]["filterByFormula"] == "{Name}='x'" for c in http.get.call_args_list))


# ══════════════════════════════════════════════════════════════════
# 2. A Neon-only table goes to Neon, never to Airtable
# ══════════════════════════════════════════════════════════════════

print("\n── Neon-only table ───────────────────")

store = FakeStore()
use_store(store)
http = fake_httpx()
env = {"NEON_TABLES": T, "NEON_ONLY_TABLES": T, "AIRTABLE_BASE_ID": "appTEST", "AIRTABLE_API_KEY": "k"}
with patch.dict(os.environ, {"NEON_ONLY_TABLES": T}):
    chk("NEON_ONLY_TABLES alone routes nothing (the table must be in NEON_TABLES too)",
        not gw.is_neon_table(T) and not gw.is_neon_only_table(T) and not gw.is_dual_write_table(T))
with patch.object(gw, "httpx", http), patch.dict(os.environ, env):
    chk("a table in both lists is Neon-only, not dual write",
        gw.is_neon_only_table(T) and not gw.is_dual_write_table(T))
    created = gw.airtable_create(T, {"Name": "x"}, source="test")
    chk("create → Neon, returns the record", created and created["id"] == REC and store.calls[-1][0] == "create")
    outcome = gw.airtable_create(T, {"Name": "x"}, return_outcome=True)
    chk("create with return_outcome → created", outcome.status == "created" and outcome.record["id"] == REC)

    chk("patch → Neon, True for an existing record", gw.airtable_patch(T, REC, {"Name": "y"}) is True)
    chk("patch passes the validated fields", store.calls[-1] == ("patch", T, REC, {"Name": "y"}))
    chk("patch of a missing record → False", gw.airtable_patch(T, "recZZZZZZZZZZZZZZ", {"Name": "y"}) is False)
    chk("patch still blocks an empty payload before Neon",
        gw.airtable_patch(T, REC, {}) is False and store.calls[-1][2] == "recZZZZZZZZZZZZZZ")

    chk("get_by_field → Neon", gw.at_get_by_field(T, "Name", "x")["id"] == REC)
    chk("get_record → Neon", gw.at_get_record(T, REC)["id"] == REC)
    try:
        gw.at_get_record(T, "recZZZZZZZZZZZZZZ")
        missing_404 = False
    except gw.AirtableLookupError as e:
        missing_404 = e.status_code == 404
    chk("get_record of a missing id → AirtableLookupError 404, like Airtable", missing_404)

    rows = gw.at_list_by_formula(T, "")
    chk("list with an empty formula → Neon", len(rows) == 1 and store.calls[-1][0] == "list")
    chk("list without paginate asks Neon for one 100-record page",
        store.calls[-1][3].get("page_size") == 100)
    try:
        gw.at_list_by_formula(T, "{Name}='x'")
        formula_refused = False
    except gw.AirtableLookupError:
        formula_refused = True
    chk("a hand-built formula on a routed table fails (no guessing, no Airtable)", formula_refused)

    page, nxt = gw.at_list_page(T, "")
    chk("list_page → Neon with the default page size", len(page) == 1 and store.calls[-1][3]["page_size"] == 100)

    chk("upsert updates through Neon", gw.at_upsert(T, {"Name": "x", "K": "1"}, "Name") is True
        and store.calls[-1][0] == "patch")

    records = ra.list_records(T, q.equals("Name", "x"))
    chk("read adapter hands the Query itself to Neon",
        store.calls[-1][0] == "list" and store.calls[-1][2] == q.equals("Name", "x") and len(records) == 1)
    ra.list_records_page(T, q.equals("Name", "x"), page_size=5)
    chk("read adapter page → Neon with the Query", store.calls[-1][2] == q.equals("Name", "x")
        and store.calls[-1][3]["page_size"] == 5)
    try:
        ra.list_records(T, "{Name}='x'")
        adapter_refused = False
    except ra.AirtableReadError:
        adapter_refused = True
    chk("read adapter: a formula string on a routed table → AirtableReadError", adapter_refused)
    chk("read adapter get_record → Neon", ra.get_record(T, REC)["id"] == REC)

    chk("delete → Neon", gw.airtable_delete(T, REC) is True and store.calls[-1][0] == "delete")

    chk("no Airtable call was made for the routed table",
        not http.get.called and not http.post.called and not http.patch.called and not http.delete.called)

    # Another table in the same process still goes to Airtable.
    gw.airtable_patch(OTHER, REC, {"Name": "z"})
    gw.at_list_by_formula(OTHER, "")
    chk("an unlisted table still goes to Airtable", http.patch.called and http.get.called)
    chk("…and never reaches the Neon store", all(c[1] == T for c in store.calls))


# ══════════════════════════════════════════════════════════════════
# 3. Neon failures fail closed, never fall back to Airtable
# ══════════════════════════════════════════════════════════════════

print("\n── Neon failure ─────────────────────")

http = fake_httpx()
with patch.object(gw, "httpx", http), patch.dict(os.environ, env):
    use_store(FakeStore(fail="all"))
    chk("create failure → None", gw.airtable_create(T, {"Name": "x"}) is None)
    chk("create failure with return_outcome → failed",
        gw.airtable_create(T, {"Name": "x"}, return_outcome=True).status == "failed")
    use_store(FakeStore(fail="all", outcome_unknown=True))
    chk("commit lost → outcome_unknown",
        gw.airtable_create(T, {"Name": "x"}, return_outcome=True).status == "outcome_unknown")
    use_store(FakeStore(fail="all"))
    chk("patch failure → False", gw.airtable_patch(T, REC, {"Name": "x"}) is False)
    chk("delete failure → False", gw.airtable_delete(T, REC) is False)
    for name, call in (
        ("get_by_field", lambda: gw.at_get_by_field(T, "Name", "x")),
        ("get_record", lambda: gw.at_get_record(T, REC)),
        ("list", lambda: gw.at_list_by_formula(T, "")),
        ("list_page", lambda: gw.at_list_page(T, "")),
    ):
        try:
            call()
            raised = False
        except gw.AirtableLookupError:
            raised = True
        chk(f"{name} failure → AirtableLookupError", raised)
    try:
        ra.list_records(T, q.equals("Name", "x"))
        adapter_raised = False
    except ra.AirtableReadError:
        adapter_raised = True
    chk("read adapter failure → AirtableReadError", adapter_raised)
    chk("upsert with fail_closed lookup → False without writing",
        gw.at_upsert(T, {"Name": "x"}, "Name", fail_closed_on_lookup_error=True) is False)
    chk("no failure fell back to Airtable",
        not http.get.called and not http.post.called and not http.patch.called and not http.delete.called)

# ══════════════════════════════════════════════════════════════════
# 5. Dual write: read from Neon, write to Airtable then Neon
# ══════════════════════════════════════════════════════════════════

print("\n── dual write ───────────────────────")

AT_RECORD = {"id": REC, "createdTime": "2026-12-06T10:00:00.000Z",
             "fields": {"Name": "x", "Total": 7}}   # Total: a computed field Airtable worked out
dual_env = {"NEON_TABLES": T, "AIRTABLE_BASE_ID": "appTEST", "AIRTABLE_API_KEY": "k"}


def airtable_answering(status=200, payload=AT_RECORD):
    mock = fake_httpx()
    for verb in ("post", "patch", "delete"):
        getattr(mock, verb).return_value = http_ok(payload, status=status)
    return mock


with patch.dict(os.environ, dual_env):
    chk("a table in NEON_TABLES alone is written to both stores",
        gw.is_dual_write_table(T) and not gw.is_neon_only_table(T))
    with patch.dict(os.environ, {"NEON_ONLY_TABLES": f"{OTHER}, "}):
        chk("NEON_ONLY_TABLES naming another table keeps this one dual", gw.is_dual_write_table(T))

store = FakeStore()
use_store(store)
http = airtable_answering()
with patch.object(gw, "httpx", http), patch.dict(os.environ, dual_env):
    created = gw.airtable_create(T, {"Name": "x"}, source="test")
    chk("create goes to Airtable first and returns Airtable's record",
        http.post.called and created == AT_RECORD)
    chk("…then copies Airtable's record into Neon as it is (same id, computed values)",
        store.calls[-1] == ("put_copies", T, [AT_RECORD]))
    chk("…and never makes its own id in Neon", not any(c[0] == "create" for c in store.calls))
    outcome = gw.airtable_create(T, {"Name": "x"}, return_outcome=True)
    chk("create with return_outcome → created, no error", outcome.status == "created" and outcome.error == "")

    chk("patch → Airtable then Neon, True", gw.airtable_patch(T, REC, {"Name": "y"}) is True
        and http.patch.called and store.calls[-1] == ("put_copies", T, [AT_RECORD]))
    chk("…Neon gets Airtable's whole record back, not the partial PATCH",
        not any(c[0] == "patch" for c in store.calls))

    reads_before = http.get.call_count
    chk("reads still come from Neon", gw.at_get_record(T, REC)["id"] == REC
        and store.calls[-1][0] == "get" and http.get.call_count == reads_before)

    chk("delete → Airtable then Neon, True", gw.airtable_delete(T, REC) is True
        and http.delete.called and store.calls[-1] == ("delete", T, REC))

    chk("upsert lookup reads Neon and the write goes to both",
        gw.at_upsert(T, {"Name": "x"}, "Name") is True and store.calls[-1][0] == "put_copies")

# Airtable fails → Neon untouched, same result as before the table moved.
store = FakeStore()
use_store(store)
http = airtable_answering(status=422, payload={"error": "bad"})
with patch.object(gw, "httpx", http), patch.dict(os.environ, dual_env):
    chk("Airtable create fails → None", gw.airtable_create(T, {"Name": "x"}) is None)
    chk("Airtable create fails → failed outcome",
        gw.airtable_create(T, {"Name": "x"}, return_outcome=True).status == "failed")
    chk("Airtable patch fails → False", gw.airtable_patch(T, REC, {"Name": "x"}) is False)
    chk("Airtable delete fails (not 404) → False", gw.airtable_delete(T, REC) is False)
    chk("…and none of them touched Neon", store.calls == [])

http = airtable_answering(status=500, payload={})
http.post.side_effect = RuntimeError("timeout")
with patch.object(gw, "httpx", http), patch.dict(os.environ, dual_env):
    chk("Airtable create timeout → outcome_unknown, Neon untouched",
        gw.airtable_create(T, {"Name": "x"}, return_outcome=True).status == "outcome_unknown"
        and store.calls == [])

# Airtable ok, Neon fails → logged; create stays created, patch/delete False.
store = FakeStore(fail="put_copies")
use_store(store)
http = airtable_answering()
with patch.object(gw, "httpx", http), patch.dict(os.environ, dual_env), \
        patch.object(gw.logger, "error") as log_error:
    created = gw.airtable_create(T, {"Name": "x"})
    chk("Neon copy fails after Airtable create → still returns the record (it exists)",
        created == AT_RECORD)
    chk("…tried Neon twice", [c[0] for c in store.calls] == ["put_copies", "put_copies"])
    chk("…and logged an ERROR that names the re-sync",
        log_error.called and "airtable_neon_copy" in log_error.call_args[0][0])
    outcome = gw.airtable_create(T, {"Name": "x"}, return_outcome=True)
    chk("…with return_outcome: created, error says Neon is behind",
        outcome.status == "created" and "neon copy failed" in outcome.error)
    chk("Neon copy fails after Airtable patch → False (repeating it is harmless)",
        gw.airtable_patch(T, REC, {"Name": "y"}) is False)

store = FakeStore(fail="delete")
use_store(store)
with patch.object(gw, "httpx", http), patch.dict(os.environ, dual_env):
    chk("Neon delete fails after Airtable delete → False", gw.airtable_delete(T, REC) is False)

store = FakeStore()
store.records[REC] = dict(AT_RECORD)
use_store(store)
http = airtable_answering(status=404, payload={"error": "NOT_FOUND"})
with patch.object(gw, "httpx", http), patch.dict(os.environ, dual_env):
    chk("repeated delete: already gone from Airtable, Neon copy removed → True",
        gw.airtable_delete(T, REC) is True and REC not in store.records)
    chk("delete of a record in neither store → False", gw.airtable_delete(T, REC) is False)

store = FakeStore()
use_store(store)
http = airtable_answering(payload={"fields": {}})
with patch.object(gw, "httpx", http), patch.dict(os.environ, dual_env):
    chk("Airtable patch answer without an id → False, nothing copied",
        gw.airtable_patch(T, REC, {"Name": "y"}) is False and store.calls == [])

gw._neon_store_instance = None


print(f"\n{passed} passed, {failed} failed")

if __name__ == "__main__":
    sys.exit(0 if failed == 0 else 1)
