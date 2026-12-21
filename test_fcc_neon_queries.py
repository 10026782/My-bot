#!/usr/bin/env python3
"""
test_fcc_neon_queries.py — the finance screen's hand-built formulas (AIRTABLE-EXIT stage 3)

A table listed in NEON_TABLES is read from Neon, where a hand-built Airtable
formula string has no SQL translation and fails closed. Stage 3 moves the
13 finance tables, so the four formulas they used are now provider-neutral
Queries (or, for the one with no exact Query form, a Neon-only path):

  1. service.my_events: on Airtable the formula string is unchanged; on Neon
     the read gets only the date bound as a Query (or nothing) and the
     import rule is still applied in code, so the result is the same.
  2. service.my_commute_trips: a Query that Airtable renders as the same
     IS_AFTER({Trip Date}, '<day before>').
  3. approval_actions._existing_batch_keys / _existing_event_rows: OR of
     equals Queries, rendered by Airtable exactly as the old OR({key}='v').
No network, no database. Same chk() convention as the other tests.
"""

from __future__ import annotations

import os
import sys
from datetime import date
from unittest.mock import patch

os.environ.pop("NEON_TABLES", None)
os.environ.pop("NEON_ONLY_TABLES", None)

from airtable_schema import CashflowRuleFields as CR, CommuteTripFields as CT, FinEventFields as EF, Tables
from core.financial_control import service
from core.query_contract import Query
from tools import approval_actions
from tools.airtable_read_adapter import render_query

passed = failed = 0


def chk(desc: str, cond: bool) -> None:
    global passed, failed
    if cond:
        print(f"✅ {desc}")
        passed += 1
    else:
        print(f"❌ {desc}")
        failed += 1


def run_read(fn, *args, neon_tables: str = "", rows=None):
    """Call fn with the store read captured; returns (result, the formula passed to list_records)."""
    seen = {}

    def fake_list(table, formula="", **kwargs):
        seen["table"], seen["formula"] = table, formula
        return list(rows or [])

    env = {"NEON_TABLES": neon_tables} if neon_tables else {}
    with patch.dict(os.environ, env, clear=False), \
         patch("tools.airtable_read_adapter.list_records", side_effect=fake_list), \
         patch("core.data_access_policy.filter_records", side_effect=lambda t, recs, ident: recs), \
         patch("core.read_cache.get", return_value=None), \
         patch("core.read_cache.put"):
        if not neon_tables:
            os.environ.pop("NEON_TABLES", None)
        result = fn(*args)
    return result, seen.get("formula")


SINCE = date(2026, 12, 1)
IMPORT_ROW = {"id": "recIMPORT0000000A", "fields": {EF.SOURCE: "import:max", EF.OCCURRED_AT: "2026-12-05"}}
OLD_IMPORT = {"id": "recIMPORT0000000B", "fields": {EF.SOURCE: "import:max", EF.OCCURRED_AT: "2026-11-20"}}
OWN_ROW = {"id": "recOWNEVENT00000A", "fields": {EF.SOURCE: "tma", EF.OCCURRED_AT: "2026-12-06"}}

print("\n── 1. my_events: Airtable formula unchanged ────────────────────")
_, f = run_read(service.my_events, None)
chk("exclude: the same NOT(LEFT()) string as before", f == "NOT(LEFT({Source},7)='import:')")
_, f = run_read(service.my_events, None, "only", SINCE)
chk("only + since: the same AND(LEFT(), IS_AFTER()) string as before",
    f == "AND(LEFT({Source},7)='import:',IS_AFTER({Occurred At},'2026-11-30'))")

print("\n── 1b. my_events on Neon: a Query or nothing, same result ─────")
rows = [IMPORT_ROW, OLD_IMPORT, OWN_ROW]
res, f = run_read(service.my_events, None, neon_tables=Tables.FIN_EVENTS, rows=rows)
chk("exclude on Neon: no formula string goes to the store", f == "")
chk("exclude on Neon: imports are still left out in code", [r["id"] for r in res] == [OWN_ROW["id"]])
res, f = run_read(service.my_events, None, "only", SINCE, neon_tables=Tables.FIN_EVENTS, rows=rows)
chk("only + since on Neon: a Query, not a string", isinstance(f, Query))
chk("only + since on Neon: it is the same date bound", render_query(f) == "IS_AFTER({Occurred At}, '2026-11-30')")
chk("only + since on Neon: only imports on/after since remain", [r["id"] for r in res] == [IMPORT_ROW["id"]])
res, f = run_read(service.my_events, None, "all", neon_tables=Tables.FIN_EVENTS, rows=rows)
chk("all on Neon: no filter, every row", f == "" and len(res) == 3)

print("\n── 2. my_commute_trips: a Query with the same meaning ──────────")
_, f = run_read(service.my_commute_trips, None, SINCE)
chk("since: a Query", isinstance(f, Query))
chk("since: Airtable renders IS_AFTER({Trip Date}, '<day before>')",
    render_query(f) == "IS_AFTER({%s}, '2026-11-30')" % CT.TRIP_DATE)
_, f = run_read(service.my_commute_trips, None)
chk("no since: no filter", f == "")

print("\n── 3. batch-key lookups: OR of equals ──────────────────────────")
events = [{"Idempotency Key": "a'b"}, {"Idempotency Key": "c"}]
_, f = run_read(approval_actions._existing_batch_keys, Tables.FIN_EVENTS, events, None)
chk("events: a Query", isinstance(f, Query))
chk("events: the same OR({Idempotency Key}='v', ...) on Airtable",
    render_query(f) == "OR({%s}='a\\'b', {%s}='c')" % (EF.IDEMPOTENCY_KEY, EF.IDEMPOTENCY_KEY))
rules = [{"Row Key": "r1"}, {"Match": "שופרסל"}]
_, f = run_read(approval_actions._existing_batch_keys, Tables.CASHFLOW_RULES, rules, None)
chk("rules: Row Key or Match per row",
    render_query(f) == "OR({%s}='r1', {%s}='שופרסל')" % (CR.ROW_KEY, CR.MATCH))
_, f = run_read(approval_actions._existing_event_rows, events, None)
chk("existing event rows: the same OR on Airtable",
    render_query(f) == "OR({%s}='a\\'b', {%s}='c')" % (EF.IDEMPOTENCY_KEY, EF.IDEMPOTENCY_KEY))

print(f"\n{'=' * 50}")
print(f"FCC Neon query tests: {passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
