#!/usr/bin/env python3
"""
test_postgres_record_query.py — provider-neutral queries as SQL (AIRTABLE-EXIT stage 1)

Pure unit tests for adapters/postgres_record_query.translate(): every
core.query_contract operation turns into a parameterised WHERE fragment
over airtable_records, values are always bound parameters, and a
hand-built Airtable formula string is refused instead of being guessed at.
The SQL itself is exercised against a real database in
test_postgres_record_store.py. Same chk() convention as the other tests.
"""

from __future__ import annotations

import sys
from decimal import Decimal

from adapters.postgres_record_query import UnsupportedQuery, translate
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


def refused(query) -> bool:
    try:
        translate(query)
    except UnsupportedQuery:
        return True
    return False


# ── empty queries ─────────────────────────────────────────────────

chk("empty string → every row", translate("") == ("", []))
chk("whitespace string → every row", translate("   ") == ("", []))
chk("Query('empty') → every row", translate(q.Query("empty")) == ("", []))
chk("negate('') → every row", translate(q.negate("")) == ("", []))
chk("all_of() with no clauses → every row", translate(q.all_of()) == ("", []))

# ── raw formulas are refused ──────────────────────────────────────

chk("hand-built formula string is refused", refused("{Status}='Open'"))
chk("formula string inside all_of is refused",
    refused(q.Query("all_of", (q.equals("A", "1"), "{B}='2'"))))
chk("formula string inside any_of is refused",
    refused(q.Query("any_of", ("{B}='2'",))))
chk("formula string inside negate is refused", refused(q.Query("negate", ("{B}='2'",))))
chk("unknown operation is refused", refused(q.Query("regex_match", ("A", ".*"))))
chk("non-query object is refused", refused(42))
chk("empty field name is refused", refused(q.equals("", "x")))

# ── equals ────────────────────────────────────────────────────────

sql, params = translate(q.equals("Status", "Open"))
chk("equals text: compares airtable_text of the field",
    sql == "(airtable_text(fields -> %s) = %s)" and params == ["Status", "Open"])

sql, params = translate(q.equals("Status", "open", case_insensitive=True))
chk("equals case_insensitive: lower() both sides",
    sql == "(lower(airtable_text(fields -> %s)) = lower(%s))" and params == ["Status", "open"])

sql, params = translate(q.equals("Amount", 12.5))
chk("equals number: numeric compare, blank counts as 0",
    sql == "(coalesce(airtable_num(fields -> %s), 0) = %s)"
    and params == ["Amount", Decimal("12.5")])

sql, params = translate(q.equals("Done", True))
chk("equals True: checkbox ticked", sql == "((fields -> %s) = 'true'::jsonb)" and params == ["Done"])

sql, params = translate(q.equals("Done", False))
chk("equals False: checkbox unticked or missing",
    sql == "(coalesce((fields -> %s), 'false'::jsonb) = 'false'::jsonb)"
    and params == ["Done"])

# Field names are bound parameters, never pasted into the SQL.
sql, params = translate(q.equals("x'); DROP TABLE t; --", "v"))
chk("field name with quotes stays a parameter", "DROP" not in sql and params[0].startswith("x'"))
sql, params = translate(q.equals("A", "'; DROP TABLE t; --"))
chk("value with quotes stays a parameter", "DROP" not in sql and params[1].startswith("'"))

# ── not_equals / contains / array_contains / record id ────────────

sql, params = translate(q.not_equals("Status", "Done"))
chk("not_equals", sql == "(airtable_text(fields -> %s) <> %s)" and params == ["Status", "Done"])

sql, params = translate(q.contains("Name", "abc"))
chk("contains default: case-insensitive like SEARCH()",
    sql == "(strpos(lower(airtable_text(fields -> %s)), lower(%s)) > 0)")

sql, _ = translate(q.contains("Name", "abc", case_sensitive=True))
chk("contains case_sensitive: like FIND()",
    sql == "(strpos(airtable_text(fields -> %s), %s) > 0)")

sql, _ = translate(q.contains("Name", "abc", case_sensitive=True, case_insensitive=True))
chk("contains: case_insensitive wins over case_sensitive", "lower(" in sql)

sql, params = translate(q.array_contains("Tags", "recABC"))
chk("array_contains: substring of the joined array",
    sql == "(strpos(airtable_text(fields -> %s), %s) > 0)" and params == ["Tags", "recABC"])

sql, params = translate(q.record_id_equals("rec12345678901234"))
chk("record_id_equals", sql == "(record_id = %s)" and params == ["rec12345678901234"])

# ── dates ─────────────────────────────────────────────────────────

sql, params = translate(q.before("Due", "2026-12-06"))
chk("before a literal date",
    sql == "(airtable_ts(fields -> %s) < airtable_ts(to_jsonb(%s::text)))"
    and params == ["Due", "2026-12-06"])

sql, params = translate(q.after("Due", q.today()))
chk("after TODAY()",
    sql == "(airtable_ts(fields -> %s) > "
    "(date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'))"
    and params == ["Due"])

sql, params = translate(q.after(q.created_time(), q.date_add(q.today(), -7, "days")))
chk("created after TODAY() - 7 days",
    sql.startswith("(created_time > (") and "%s::interval" in sql
    and params == [f"{Decimal('-7')} days"])

sql, params = translate(q.same_day("Date", "2026-12-06"))
chk("same_day compares UTC days",
    "date_trunc('day', airtable_ts(fields -> %s) AT TIME ZONE 'UTC')" in sql
    and params == ["Date", "2026-12-06"])

for unit, expected in (("day", "days"), ("hours", "hours"), ("M", "months"), ("w", "weeks")):
    _, params = translate(q.date_add("2026-01-01", 2, unit))
    chk(f"date_add unit {unit!r} → {expected}", params[-1] == f"2 {expected}")
chk("date_add unknown unit is refused", refused(q.date_add("2026-01-01", 1, "fortnight")))
chk("a non-date operand is refused", refused(q.before("Due", q.equals("A", "1"))))

# ── numbers / combinators ─────────────────────────────────────────

sql, params = translate(q.greater_or_equal("Amount", "100"))
chk("greater_or_equal",
    sql == "(coalesce(airtable_num(fields -> %s), 0) >= %s)"
    and params == ["Amount", Decimal("100")])
chk("greater_or_equal with a non-number is refused", refused(q.greater_or_equal("A", "abc")))
chk("greater_or_equal with NaN is refused", refused(q.greater_or_equal("A", "NaN")))
chk("greater_or_equal with a boolean is refused", refused(q.greater_or_equal("A", True)))

sql, params = translate(q.all_of(q.equals("A", "1"), q.not_equals("B", "2")))
chk("all_of joins with AND and keeps params in order",
    sql == "((airtable_text(fields -> %s) = %s) AND (airtable_text(fields -> %s) <> %s))"
    and params == ["A", "1", "B", "2"])

sql, params = translate(q.any_of(q.equals("A", "1"), q.equals("A", "2")))
chk("any_of joins with OR", " OR " in sql and params == ["A", "1", "A", "2"])

sql, _ = translate(q.all_of(q.equals("A", "1")))
chk("all_of with one clause has no extra wrapping", sql == "(airtable_text(fields -> %s) = %s)")

sql, params = translate(q.negate(q.equals("A", "1")))
chk("negate wraps in NOT", sql == "(NOT (airtable_text(fields -> %s) = %s))" and params == ["A", "1"])

# Placeholder count always matches the parameter count.
complex_query = q.all_of(
    q.any_of(q.equals("A", "1"), q.contains("B", "x")),
    q.negate(q.before("Due", q.date_add(q.today(), 3, "days"))),
    q.greater_or_equal("N", 5),
)
sql, params = translate(complex_query)
chk("nested query: one parameter per placeholder", sql.count("%s") == len(params))


print(f"\n{passed} passed, {failed} failed")

if __name__ == "__main__":
    sys.exit(0 if failed == 0 else 1)
