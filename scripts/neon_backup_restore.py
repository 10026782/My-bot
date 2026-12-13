#!/usr/bin/env python3
"""AIRTABLE-EXIT stage 1: check or restore a Neon backup file from Drive.

Manual, owner-run tool for the backup files that core/neon_backup.py writes
(neon-backup-<date>.json.gz). Download a file from Drive first, then:

    python3 scripts/neon_backup_restore.py neon-backup-2026-12-14-0812Z.json.gz
    python3 scripts/neon_backup_restore.py neon-backup-2026-12-14-0812Z.json.gz --apply

By default it only reads the file and Neon and prints, per table, how many
records match, are missing from Neon, or differ. It never prints field
values. --apply writes the file's records back into airtable_records with
their ids and createdTime. That overwrites any record that changed after
the backup, so read the dry run first. Nothing is ever deleted: records that
are in Neon but not in the file stay.

Needs DATABASE_URL in the environment.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Callable, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.airtable_neon_copy import _summary, compare  # noqa: E402


def restore(
    tables: dict[str, list[dict]],
    *,
    apply: bool,
    read_neon: Callable[[str], list[dict]],
    write_neon: Callable[[str, list[dict]], dict],
) -> list[dict]:
    reports = []
    for table in sorted(tables):
        records = tables[table]
        report: dict = {"table": table, "before": _summary(compare(records, read_neon(table)))}
        if apply:
            report["written"] = write_neon(table, records)
            report["after"] = _summary(compare(records, read_neon(table)))
        reports.append(report)
    return reports


def restored_ok(report: dict) -> bool:
    result = report.get("after") or {}
    return not result.get("missing_in_neon") and not result.get("different")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("file", help="a neon-backup-*.json.gz file downloaded from Drive")
    parser.add_argument("--apply", action="store_true",
                        help="write the file's records into Neon (default: compare only)")
    args = parser.parse_args(argv)

    from adapters.postgres_record_store import PostgresRecordStore
    from core.neon_backup import read_backup

    tables = read_backup(Path(args.file).read_bytes())
    store = PostgresRecordStore()
    reports = restore(
        tables, apply=args.apply,
        read_neon=lambda t: store.list(t)[0], write_neon=store.put_copies,
    )
    print(f"neon backup restore: {'APPLY' if args.apply else 'DRY RUN (nothing written)'}")
    for report in reports:
        for label in ("before", "after"):
            r = report.get(label)
            if r:
                print(
                    f"{report['table']} {label}: file={r['airtable']} neon={r['neon']} "
                    f"matching={r['matching']} missing_in_neon={r['missing_in_neon']} "
                    f"different={r['different']} only_in_neon={r['only_in_neon']}"
                )
        if report.get("written"):
            w = report["written"]
            print(f"  written: inserted={w['inserted']} updated={w['updated']} unchanged={w['unchanged']}")
    if args.apply:
        return 0 if all(restored_ok(r) for r in reports) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
