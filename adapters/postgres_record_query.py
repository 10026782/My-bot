# adapters/postgres_record_query.py — provider-neutral queries as SQL
#
# AIRTABLE-EXIT stage 1. Translates core/query_contract.Query (the same
# intent tools/airtable_read_adapter.render_query turns into an Airtable
# formula) into a SQL WHERE fragment over the airtable_records table
# (core/migrations/008_airtable_records.sql). Values are always bound
# parameters, never pasted into the SQL text.
#
# Each operation copies what its Airtable formula does:
#   equals        {f}='v'            text compare (arrays joined with ', ')
#                 {f}=5              number compare, a blank field counts as 0
#   not_equals    {f}!='v'
#   contains      SEARCH('v', {f})   case-insensitive substring
#                 FIND('v', {f})     case-sensitive substring
#   array_contains FIND('v', ARRAYJOIN({f}))
#   record_id_equals RECORD_ID()='v'
#   before/after  IS_BEFORE/IS_AFTER  timestamps in UTC; a blank or non-date
#                 field matches neither (Airtable errors on it, and an erroring
#                 row is left out — NOT() of it stays out too, via SQL NULL)
#   same_day      IS_SAME(a, b, 'day') in UTC
#   date_add      DATEADD(v, n, unit)
#   today         TODAY()  (UTC midnight, like Airtable's formula default)
#   created_time  CREATED_TIME()
#   greater_or_equal {f}>=n          number compare, blank counts as 0
#   all_of/any_of/negate             AND()/OR()/NOT()
#
# A raw formula string has no translation: there is no safe way to parse
# arbitrary Airtable formula text. translate() raises UnsupportedQuery for
# it, so a caller that still builds a formula by hand fails loudly on a
# table in Neon instead of silently getting a wrong answer. Each migration
# stage converts the hand-built formulas of its own tables first.
#
# Pure: no I/O, no imports beyond the query contract.

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from core.query_contract import Query


class UnsupportedQuery(ValueError):
    """The query (or a part of it) has no SQL translation."""


# Airtable DATEADD units → PostgreSQL interval units.
_DATE_UNITS = {
    "minute": "minutes", "minutes": "minutes", "m": "minutes",
    "hour": "hours", "hours": "hours", "h": "hours",
    "day": "days", "days": "days", "d": "days",
    "week": "weeks", "weeks": "weeks", "w": "weeks",
    "month": "months", "months": "months", "M": "months",
    "year": "years", "years": "years", "y": "years",
}


def _field(name: object, params: list) -> str:
    if not isinstance(name, str) or not name:
        raise UnsupportedQuery(f"field name must be a non-empty string, got {name!r}")
    params.append(name)
    return "(fields -> %s)"


def _text(name: object, params: list) -> str:
    return f"airtable_text{_field(name, params)}"


def _number(value: object) -> Decimal:
    if isinstance(value, bool):
        raise UnsupportedQuery(f"not a number: {value!r}")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise UnsupportedQuery(f"not a number: {value!r}") from exc
    if not number.is_finite():
        raise UnsupportedQuery(f"not a finite number: {value!r}")
    return number


def _timestamp(value: object, params: list) -> str:
    """A timestamp operand: a nested date Query, or a literal date string."""
    if isinstance(value, Query):
        if value.operation not in {"today", "created_time", "date_add"}:
            raise UnsupportedQuery(f"{value.operation} is not a date expression")
        return _translate(value, params)
    params.append(str(value))
    return "airtable_ts(to_jsonb(%s::text))"


def _field_timestamp(field: object, params: list) -> str:
    if isinstance(field, Query):
        return _timestamp(field, params)
    return f"airtable_ts{_field(field, params)}"


def translate(query: Query | str) -> tuple[str, list[Any]]:
    """Return (sql, params) for a WHERE clause; ("", []) means "every row"."""
    if isinstance(query, str):
        if query.strip():
            raise UnsupportedQuery(
                "a hand-built Airtable formula can't run on a table stored in "
                "Neon; express it with core.query_contract instead"
            )
        return "", []
    if not isinstance(query, Query):
        raise UnsupportedQuery(f"unsupported query type: {type(query).__name__}")
    params: list[Any] = []
    sql = _translate(query, params)
    return sql, params


def _translate(query: Query, params: list) -> str:
    op, args = query.operation, query.arguments

    if op == "empty":
        return ""

    if op == "equals":
        field, value, _spaced, case_insensitive = args
        if isinstance(value, bool):
            # A checkbox: Airtable leaves an unticked box out entirely.
            column = _field(field, params)
            if value:
                return f"({column} = 'true'::jsonb)"
            return f"(coalesce({column}, 'false'::jsonb) = 'false'::jsonb)"
        if isinstance(value, (int, float, Decimal)):
            number = _number(value)
            column = _field(field, params)
            params.append(number)
            return f"(coalesce(airtable_num{column}, 0) = %s)"
        text = _text(field, params)
        params.append(str(value))
        if case_insensitive:
            return f"(lower({text}) = lower(%s))"
        return f"({text} = %s)"

    if op == "not_equals":
        field, value, _spaced = args
        text = _text(field, params)
        params.append(str(value))
        return f"({text} <> %s)"

    if op == "contains":
        field, value, case_sensitive, case_insensitive = args
        text = _text(field, params)
        params.append(str(value))
        if case_sensitive and not case_insensitive:
            return f"(strpos({text}, %s) > 0)"
        return f"(strpos(lower({text}), lower(%s)) > 0)"

    if op == "array_contains":
        field, value = args
        text = _text(field, params)
        params.append(str(value))
        return f"(strpos({text}, %s) > 0)"

    if op == "record_id_equals":
        params.append(str(args[0]))
        return "(record_id = %s)"

    if op in {"before", "after"}:
        field, value = args
        left = _field_timestamp(field, params)
        right = _timestamp(value, params)
        comparison = "<" if op == "before" else ">"
        return f"({left} {comparison} {right})"

    if op == "same_day":
        field, value = args
        left = _field_timestamp(field, params)
        right = _timestamp(value, params)
        return (
            f"(date_trunc('day', {left} AT TIME ZONE 'UTC') = "
            f"date_trunc('day', {right} AT TIME ZONE 'UTC'))"
        )

    if op == "date_add":
        value, amount, unit = args
        interval_unit = _DATE_UNITS.get(str(unit).strip())
        if interval_unit is None:
            raise UnsupportedQuery(f"unsupported DATEADD unit: {unit!r}")
        base = _timestamp(value, params)
        params.append(f"{_number(amount)} {interval_unit}")
        return f"({base} + %s::interval)"

    if op == "today":
        return "(date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"

    if op == "created_time":
        return "created_time"

    if op == "greater_or_equal":
        field, value = args
        number = _number(value)
        column = _field(field, params)
        params.append(number)
        return f"(coalesce(airtable_num{column}, 0) >= %s)"

    if op in {"all_of", "any_of"}:
        parts = []
        for part in args:
            if not part:
                continue
            if isinstance(part, str):
                raise UnsupportedQuery(
                    "a hand-built formula inside all_of/any_of can't run on Neon"
                )
            rendered = _translate(part, params)
            if rendered:
                parts.append(rendered)
        if not parts:
            return ""
        if len(parts) == 1:
            return parts[0]
        joiner = " AND " if op == "all_of" else " OR "
        return "(" + joiner.join(parts) + ")"

    if op == "negate":
        inner = args[0]
        if isinstance(inner, str):
            raise UnsupportedQuery("a hand-built formula inside negate can't run on Neon")
        rendered = _translate(inner, params)
        return f"(NOT {rendered})" if rendered else ""

    raise UnsupportedQuery(f"unsupported query operation: {op}")
