#!/usr/bin/env python3
"""
test_stage5_neon_queries.py — Sessions and lead lookups as Queries (AIRTABLE-EXIT stage 5)

A table listed in NEON_TABLES is read from Neon, where a hand-built Airtable
formula string has no SQL translation and fails closed. Stage 5 prepares
Sessions, Leads and Lead Events, so the lookups that built a formula by hand
now pass a core.query_contract Query:

  1. session_store.PersistentSessionStore._lookup_formula: Sender ID and
     Channel (or Sender ID alone).
  2. Leads by memory key / external id / sender id.

Each Query must (a) render for Airtable to exactly the formula the code
built before, value escaped the same way, and (b) translate to SQL for Neon.
No network, no database. Same chk() convention as the other tests.
"""

from __future__ import annotations

import os
import sys

os.environ.pop("NEON_TABLES", None)
os.environ.pop("NEON_ONLY_TABLES", None)

from airtable_schema import LeadFields, SessionsFields as SF  # noqa: E402
from adapters.postgres_record_query import translate  # noqa: E402
from core.query_contract import equals  # noqa: E402
from session_store import PersistentSessionStore  # noqa: E402
from tools.airtable_gateway import escape_formula_value  # noqa: E402
from tools.airtable_read_adapter import render_query  # noqa: E402

passed = failed = 0


def chk(desc: str, ok: bool) -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  PASS {desc}")
    else:
        failed += 1
        print(f"  FAIL {desc}")


def old_sessions_formula(sender: str, channel: str = "") -> str:
    """The formula _lookup_formula returned before stage 5."""
    safe_sender = escape_formula_value(sender)
    if channel:
        safe_channel = escape_formula_value(str(channel))
        return f"AND({{{SF.SENDER_ID}}}='{safe_sender}', {{{SF.CHANNEL}}}='{safe_channel}')"
    return f"{{{SF.SENDER_ID}}}='{safe_sender}'"


def translates(query) -> bool:
    sql, params = translate(query)
    return bool(sql) and bool(params)


print("1. Sessions lookup")
for sender, channel in (("7228089151", "telegram"), ("972501234567", ""), ("o'brien", "whatsapp")):
    q = PersistentSessionStore._lookup_formula(sender, channel)
    chk(f"renders as before ({sender!r}, {channel!r})", render_query(q) == old_sessions_formula(sender, channel))
    chk(f"translates to SQL for Neon ({sender!r}, {channel!r})", translates(q))

print("2. Leads lookups")
for field in (LeadFields.MEMORY_KEY, LeadFields.EXTERNAL_ID, LeadFields.SENDER_ID):
    for value in ("boss_hq:972501234567", "it's"):
        q = equals(field, value)
        old = f"{{{field}}}='{escape_formula_value(value)}'"
        chk(f"{field}={value!r} renders as before", render_query(q) == old)
        chk(f"{field}={value!r} translates to SQL for Neon", translates(q))

print("3. Source no longer builds these formulas by hand")
for path, needle in (
    ("session_store.py", "AND({{{SF.SENDER_ID}}}"),
    ("lead_memory.py", "{{{LeadFields.MEMORY_KEY}}}='"),
    ("lead_capture.py", "{{{LeadFields.MEMORY_KEY}}}='"),
    ("core/lead_buffer.py", "{{{LeadFields.MEMORY_KEY}}}='"),
    ("inbound_handler.py", "{{{LeadFields.EXTERNAL_ID}}}='"),
    ("inbound_handler.py", "{{{LeadFields.SENDER_ID}}}='"),
):
    chk(f"{path} has no hand-built {needle[:30]!r}", needle not in open(path, encoding="utf-8").read())

print(f"\n{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
