#!/usr/bin/env python3
"""AIRTABLE-EXIT stage 1: copy Airtable tables into Neon and compare them.

Manual, owner-run tool. Nothing schedules it and nothing in the app imports
it. By default it only reads and prints counts: how many records each side
has, how many a copy would add or change, and which fields will need care
once the table moves (computed fields, links, attachments). It never prints
field values.

    python3 scripts/airtable_neon_copy.py --table "Interaction Log"
    python3 scripts/airtable_neon_copy.py --table "Interaction Log" --apply

--apply writes the Airtable records into Neon's airtable_records table,
keeping every record id and createdTime, then compares again and exits 1 if
the two sides still differ. It never deletes anything in either store.

A table already listed in NEON_TABLES is written to both stores (dual write,
see tools/airtable_gateway.py), so Airtable still holds the full copy and
--apply on it re-syncs Neon after a failed Neon write. A table listed in
NEON_ONLY_TABLES is refused: Neon holds the newer data for it, and a copy
from Airtable would overwrite it.

The table name must be the exact name the code passes to the gateway (the
same name that will go in NEON_TABLES), because records are stored under it.

Needs AIRTABLE_API_KEY, AIRTABLE_BASE_ID and DATABASE_URL in the environment.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Field types whose value Airtable works out itself. Copied, they become
# fixed values: in Neon nothing recalculates them.
COMPUTED_TYPES = frozenset({
    "formula", "rollup", "multipleLookupValues", "lookup", "count",
    "autoNumber", "createdTime", "lastModifiedTime", "createdBy",
    "lastModifiedBy", "button",
})
# Links are two-way in Airtable. In Neon a link written on one side does not
# update the other table's matching field.
LINK_TYPES = frozenset({"multipleRecordLinks"})
# Attachment URLs from the Airtable API expire after a few hours.
ATTACHMENT_TYPES = frozenset({"multipleAttachments"})


def _is_empty(value: object) -> bool:
    return value is None or value == "" or value == [] or value is False


def normalize_fields(fields: object) -> dict:
    """Fields the way both stores keep them: empty values left out."""
    if not isinstance(fields, dict):
        return {}
    return {str(k): v for k, v in fields.items() if not _is_empty(v)}


def field_kinds(schema: Optional[dict]) -> dict[str, list[str]]:
    """Names of the computed, link and attachment fields in a table schema."""
    kinds: dict[str, list[str]] = {"computed": [], "links": [], "attachments": []}
    for field in (schema or {}).get("fields", []) or []:
        name, kind = field.get("name"), field.get("type")
        if not name:
            continue
        if kind in COMPUTED_TYPES:
            kinds["computed"].append(name)
        elif kind in LINK_TYPES:
            kinds["links"].append(name)
        elif kind in ATTACHMENT_TYPES:
            kinds["attachments"].append(name)
    return {k: sorted(v) for k, v in kinds.items()}


def compare(airtable_records: list[dict], neon_records: list[dict]) -> dict:
    """Ids missing from Neon, ids whose content differs, ids only in Neon."""
    source = {r["id"]: r for r in airtable_records}
    target = {r["id"]: r for r in neon_records}
    missing = sorted(set(source) - set(target))
    extra = sorted(set(target) - set(source))
    different = []
    for record_id in sorted(set(source) & set(target)):
        a, n = source[record_id], target[record_id]
        if normalize_fields(a.get("fields")) != normalize_fields(n.get("fields")):
            different.append(record_id)
        elif _same_instant(a.get("createdTime"), n.get("createdTime")) is False:
            different.append(record_id)
    return {
        "airtable": len(source),
        "neon": len(target),
        "missing_in_neon": missing,
        "different": different,
        "only_in_neon": extra,
        "matching": len(source) - len(missing) - len(different),
    }


def _same_instant(a: object, b: object) -> Optional[bool]:
    from datetime import datetime

    try:
        ta = datetime.fromisoformat(str(a).replace("Z", "+00:00"))
        tb = datetime.fromisoformat(str(b).replace("Z", "+00:00"))
    except ValueError:
        return None
    # Airtable keeps milliseconds; compare at that precision.
    return abs((ta - tb).total_seconds()) < 0.001


def records_with_values(records: list[dict], names: list[str]) -> int:
    wanted = set(names)
    return sum(
        1 for r in records
        if any(not _is_empty(v) for k, v in (r.get("fields") or {}).items() if k in wanted)
    )


def run_table(
    table: str,
    *,
    apply: bool,
    read_airtable: Callable[[str], list[dict]],
    read_neon: Callable[[str], list[dict]],
    write_neon: Callable[[str, list[dict]], dict],
    read_schema: Callable[[str], Optional[dict]],
    is_routed: Callable[[str], bool],
    is_neon_only: Callable[[str], bool],
) -> dict:
    """Compare one table and, with apply, copy it. Returns the report."""
    report: dict = {"table": table, "applied": False}
    routed = is_routed(table)
    report["routed_to_neon"] = routed
    neon_only = is_neon_only(table)
    report["neon_only"] = neon_only
    if apply and neon_only:
        report["error"] = (
            "listed in NEON_ONLY_TABLES: Neon holds the newer data, "
            "so a copy from Airtable is refused"
        )
        return report

    airtable_records = read_airtable(table)
    try:
        schema = read_schema(table)
    except Exception as e:  # noqa: BLE001 — the schema only adds warnings
        schema = None
        report["schema_error"] = f"{type(e).__name__}: {e}"
    kinds = field_kinds(schema)
    report["fields"] = kinds
    report["attachment_records"] = records_with_values(airtable_records, kinds["attachments"])

    before = compare(airtable_records, read_neon(table))
    report["before"] = _summary(before)
    if not apply:
        return report

    report["written"] = write_neon(table, airtable_records)
    report["applied"] = True
    after = compare(airtable_records, read_neon(table))
    report["after"] = _summary(after)
    return report


def _summary(result: dict) -> dict:
    return {
        "airtable": result["airtable"],
        "neon": result["neon"],
        "matching": result["matching"],
        "missing_in_neon": len(result["missing_in_neon"]),
        "different": len(result["different"]),
        "only_in_neon": len(result["only_in_neon"]),
        "sample_ids": (result["missing_in_neon"] + result["different"])[:5],
    }


def table_ok(report: dict) -> bool:
    if report.get("error"):
        return False
    result = report.get("after") or report.get("before") or {}
    return not result.get("missing_in_neon") and not result.get("different")


def report_text(report: dict) -> str:
    lines = [f"== {report['table']} =="]
    if report.get("error"):
        lines.append(f"  REFUSED: {report['error']}")
        return "\n".join(lines)
    for label in ("before", "after"):
        r = report.get(label)
        if not r:
            continue
        lines.append(
            f"  {label}: airtable={r['airtable']} neon={r['neon']} matching={r['matching']} "
            f"missing_in_neon={r['missing_in_neon']} different={r['different']} "
            f"only_in_neon={r['only_in_neon']}"
        )
        if r["sample_ids"]:
            lines.append(f"    sample ids: {', '.join(r['sample_ids'])}")
    if report.get("written"):
        w = report["written"]
        lines.append(
            f"  written: inserted={w['inserted']} updated={w['updated']} unchanged={w['unchanged']}"
        )
    kinds = report.get("fields") or {}
    if kinds.get("computed"):
        lines.append(f"  computed fields (frozen once in Neon): {', '.join(kinds['computed'])}")
    if kinds.get("links"):
        lines.append(f"  link fields (other side not updated from Neon): {', '.join(kinds['links'])}")
    if kinds.get("attachments"):
        lines.append(
            f"  attachment fields (URLs expire): {', '.join(kinds['attachments'])} "
            f"— {report.get('attachment_records', 0)} records have files"
        )
    if report.get("schema_error"):
        lines.append(f"  schema not read: {report['schema_error']}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--table", action="append", required=True,
                        help="exact table name as the code uses it; repeat for more")
    parser.add_argument("--apply", action="store_true",
                        help="copy into Neon (default: compare and print counts only)")
    parser.add_argument("--json", action="store_true", help="print the reports as JSON")
    args = parser.parse_args(argv)

    from adapters.postgres_record_store import PostgresRecordStore
    from tools.airtable_gateway import (
        at_list_all_from_airtable, get_table_schema, is_neon_only_table, is_neon_table,
    )

    store = PostgresRecordStore()
    reports = []
    for table in args.table:
        reports.append(run_table(
            table,
            apply=args.apply,
            read_airtable=at_list_all_from_airtable,
            read_neon=lambda t: store.list(t)[0],
            write_neon=store.put_copies,
            read_schema=get_table_schema,
            is_routed=is_neon_table,
            is_neon_only=is_neon_only_table,
        ))

    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    else:
        mode = "APPLY" if args.apply else "DRY RUN (nothing written)"
        print(f"airtable -> neon copy: {mode}")
        for report in reports:
            print(report_text(report))
    return 0 if all(table_ok(r) for r in reports) or not args.apply else 1


if __name__ == "__main__":
    sys.exit(main())
