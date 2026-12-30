#!/usr/bin/env python3
"""
test_stage5_action_contracts_neon_query.py — pending approvals lookup as a Query

ActionContracts (the approval requests) is moving to Neon with stage 5. Every
other read and write of the table already goes through gateway calls that
know Neon (at_get_by_field, at_upsert, airtable_patch). The one hand-built
formula left was ActionContractRepository.find_pending_by_canonical_user,
and a hand-built formula can't run on a NEON_TABLES table, so it now builds
a core.query_contract Query:

  1. On Airtable the Query is rendered to exactly the formula built before,
     with the value escaped the same way.
  2. On Neon the Query itself reaches the gateway and translates to SQL.
  3. A failed lookup still raises ActionContractLookupError (fail closed).
  4. No hand-built formula is left in the repository.

No network, no database. Same chk() convention as the other tests.
"""

from __future__ import annotations

import os
import pathlib
from unittest.mock import patch

os.environ.pop("NEON_TABLES", None)
os.environ.pop("NEON_ONLY_TABLES", None)

from airtable_schema import ActionContractsFields as ACF, Tables  # noqa: E402
from adapters.postgres_record_query import translate  # noqa: E402
from core.action_contract_repository import (  # noqa: E402
    ActionContractLookupError,
    ActionContractRepository,
)
from core.query_contract import Query  # noqa: E402
from tools.airtable_gateway import AirtableLookupError, escape_formula_value  # noqa: E402

passed = failed = 0
MOD = "core.action_contract_repository"


def chk(desc: str, ok: bool) -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  PASS {desc}")
    else:
        failed += 1
        print(f"  FAIL {desc}")


def old_formula(user: str) -> str:
    """The formula find_pending_by_canonical_user built before stage 5."""
    return (
        f"AND({{{ACF.CANONICAL_USER_ID}}}='{escape_formula_value(user)}', "
        f"{{{ACF.STATUS}}}='pending')"
    )


def captured_arg(neon: bool, user: str):
    seen = {}

    def fake_list(table, formula, *args, **kwargs):
        seen["table"] = table
        seen["formula"] = formula
        return []

    with patch(f"{MOD}.is_neon_table", return_value=neon), \
         patch(f"{MOD}.at_list_by_formula", side_effect=fake_list), \
         patch("core.approval_turn_metrics.record_action_contract_read", lambda: None):
        result = ActionContractRepository().find_pending_by_canonical_user(user)
    return seen, result


print("\n1. Airtable: same formula as before")
for user in ("boss_hq:eliyahu", "boss_hq:o'brien", 'boss_hq:a"b\\c'):
    seen, result = captured_arg(False, user)
    chk(f"table is ActionContracts ({user!r})", seen.get("table") == Tables.ACTION_CONTRACTS)
    chk(f"formula string equals the old one ({user!r})", seen.get("formula") == old_formula(user))
    chk(f"empty list stays empty ({user!r})", result == [])

print("\n2. Neon: the Query itself, and it translates to SQL")
seen, _ = captured_arg(True, "boss_hq:eliyahu")
query = seen.get("formula")
chk("a Query reaches the gateway", isinstance(query, Query))
sql, params = translate(query)
chk("translates to SQL", bool(sql))
chk("user id is a parameter", "boss_hq:eliyahu" in params)
chk("status pending is a parameter", "pending" in params)
chk("user id is not inlined into the SQL", "boss_hq:eliyahu" not in sql)

print("\n3. A failed lookup still fails closed")
for neon in (False, True):
    with patch(f"{MOD}.is_neon_table", return_value=neon), \
         patch(f"{MOD}.at_list_by_formula", side_effect=AirtableLookupError("down")), \
         patch("core.approval_turn_metrics.record_action_contract_read", lambda: None):
        try:
            ActionContractRepository().find_pending_by_canonical_user("boss_hq:eliyahu")
            raised = False
        except ActionContractLookupError:
            raised = True
    chk(f"ActionContractLookupError raised (neon={neon})", raised)

print("\n4. No hand-built formula left")
source = pathlib.Path(__file__).with_name("core").joinpath("action_contract_repository.py").read_text()
chk("no escape_formula_value", "escape_formula_value" not in source)
chk("no AND( formula string", "f\"AND(" not in source and "f'AND(" not in source)

print(f"\n{passed} passed, {failed} failed")
if failed:
    raise SystemExit(1)
