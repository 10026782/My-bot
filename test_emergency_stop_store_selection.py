#!/usr/bin/env python3
"""
test_emergency_stop_store_selection.py — EMERGENCY_STOP_STORE /
EMERGENCY_STOP_CACHE_SECONDS in core/emergency_stop_bootstrap.py.

No network and no database: the store is replaced with an in-memory fake
where a bootstrap run is needed. Mirrors the chk() convention.
"""

from __future__ import annotations

import os
import sys
from unittest.mock import patch

import core.emergency_stop_bootstrap as boot
import feature_flags
from core.emergency_stop import KNOWN_EMERGENCY_STOP_FLAG_NAMES, FlagRecord, ReadResult, WriteResult

passed = failed = 0


def chk(desc: str, cond: bool) -> None:
    global passed, failed
    if cond:
        print(f"✅ {desc}")
        passed += 1
    else:
        print(f"❌ {desc}")
        failed += 1


def env(**values):
    """patch.dict that also removes keys given as None."""
    clean = {k: v for k, v in values.items() if v is not None}
    p = patch.dict(os.environ, clean)
    p.start()
    for k, v in values.items():
        if v is None:
            os.environ.pop(k, None)
    return p


print("\n── selected_store_kind() ────────────")
for raw, expected in [(None, "airtable"), ("", "airtable"), ("airtable", "airtable"),
                      ("postgres", "postgres"), (" Postgres ", "postgres"), ("neon", "airtable"),
                      ("postgress", "airtable")]:
    p = env(EMERGENCY_STOP_STORE=raw)
    try:
        chk(f"EMERGENCY_STOP_STORE={raw!r} -> {expected}", boot.selected_store_kind() == expected)
    finally:
        p.stop()

print("\n── cache_seconds_for() ──────────────")
p = env(EMERGENCY_STOP_CACHE_SECONDS=None)
chk("airtable default stays 7s", boot.cache_seconds_for("airtable") == 7.0)
chk("postgres default is 900s", boot.cache_seconds_for("postgres") == 900.0)
p.stop()
for raw, expected in [("1800", 1800.0), ("0", 1.0), ("-5", 1.0), ("99999", 3600.0),
                      ("abc", 900.0), ("nan", 900.0), ("  ", 900.0)]:
    p = env(EMERGENCY_STOP_CACHE_SECONDS=raw)
    try:
        chk(f"EMERGENCY_STOP_CACHE_SECONDS={raw!r} -> {expected} (postgres)",
            boot.cache_seconds_for("postgres") == expected)
    finally:
        p.stop()

print("\n── _build_store() ───────────────────")
store = boot._build_store("postgres")
from adapters.postgres_emergency_stop_store import PostgresEmergencyStopStore  # noqa: E402
chk("postgres -> PostgresEmergencyStopStore", isinstance(store, PostgresEmergencyStopStore))
chk("postgres store is wired to seed itself from Airtable", store._seed_source_factory is not None)


class FakeStore:
    def __init__(self):
        self.reads = 0

    def read(self):
        self.reads += 1
        return ReadResult(status="ok", flags={n: FlagRecord(False, "op") for n in KNOWN_EMERGENCY_STOP_FLAG_NAMES})

    def write(self, *a, **k):
        return WriteResult(ok=True, verified=True)


print("\n── bootstrap with postgres selected ─")
feature_flags._reset_emergency_stop_manager_for_tests()
fake = FakeStore()
built = []
p = env(EMERGENCY_STOP_STORE="postgres", EMERGENCY_STOP_CACHE_SECONDS=None)
try:
    with patch.object(boot, "_build_store", lambda kind: (built.append(kind), fake)[1]):
        result = boot.bootstrap_emergency_stop()
finally:
    p.stop()
chk("bootstrap built the postgres store", built == ["postgres"])
chk("result reports store_kind=postgres", result.store_kind == "postgres")
chk("hydrated ok", result.store_status == "ok" and result.flags_loaded == len(KNOWN_EMERGENCY_STOP_FLAG_NAMES))
manager = feature_flags._emergency_stop_manager
chk("manager uses the 900s postgres cache", manager is not None and manager._ttl_seconds == 900.0)
feature_flags._reset_emergency_stop_manager_for_tests()

print("\n── bootstrap default stays airtable ─")
fake = FakeStore()
built = []
p = env(EMERGENCY_STOP_STORE=None, EMERGENCY_STOP_CACHE_SECONDS=None)
try:
    with patch.object(boot, "_build_store", lambda kind: (built.append(kind), fake)[1]):
        result = boot.bootstrap_emergency_stop()
finally:
    p.stop()
chk("default builds the airtable store", built == ["airtable"])
chk("result reports store_kind=airtable", result.store_kind == "airtable")
chk("manager keeps the 7s airtable cache", feature_flags._emergency_stop_manager._ttl_seconds == 7.0)
feature_flags._reset_emergency_stop_manager_for_tests()

print(f"\n{'='*40}")
print(f"emergency stop store selection tests: {passed} passed, {failed} failed")

if __name__ == "__main__":
    sys.exit(0 if failed == 0 else 1)
