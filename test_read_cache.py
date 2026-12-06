"""core.read_cache — the in-process memo that keeps the free Airtable plan's API calls low: TTL, invalidation by any write, deep copies, failures never cached,
the owner -> Profile resolution remembered only when it is a unique match, and the FCC read path that uses both."""
from __future__ import annotations

import os

os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-rc-test")
os.environ.setdefault("TELEGRAM_TOKEN", "123456789:RC_TEST_TOKEN")
os.environ.setdefault("AIRTABLE_API_KEY", "patRcTest")
os.environ.setdefault("AIRTABLE_BASE_ID", "appRcTest")
os.environ.setdefault("ELIYAHU_CHAT_ID", "1")

import pytest

from core import owner_resolution, read_cache
from core.financial_control import service


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    read_cache.clear()
    monkeypatch.delenv("FCC_READ_CACHE_SECONDS", raising=False)
    monkeypatch.delenv("OWNER_RESOLUTION_CACHE_SECONDS", raising=False)
    yield
    read_cache.clear()


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_a_value_is_served_until_its_ttl_and_then_read_again(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(read_cache.time, "monotonic", clock)
    read_cache.put(("k",), [{"id": "r1"}], 60)
    assert read_cache.get(("k",), 60) == [{"id": "r1"}]
    clock.now += 61
    assert read_cache.get(("k",), 60) is None
    assert read_cache.get(("k",), 0) is None                                   # a ttl of 0 turns it off
    read_cache.put(("z",), 1, 0)
    assert read_cache.get(("z",), 60) is None


def test_any_write_invalidates_everything_and_callers_cannot_change_the_cache():
    read_cache.put(("k",), [{"id": "r1", "fields": {"a": 1}}], 60)
    got = read_cache.get(("k",), 60)
    got[0]["fields"]["a"] = 99                                                  # a caller changing its copy ...
    assert read_cache.get(("k",), 60)[0]["fields"]["a"] == 1                    # ... never changes what the next caller reads
    read_cache.bump()
    assert read_cache.get(("k",), 60) is None and read_cache.stats()["epoch"] == 1


def test_the_gateway_writes_bump_the_epoch(monkeypatch):
    import tools.airtable_gateway as gw
    read_cache.put(("k",), 1, 60)
    class R:                                                                    # a failed write still invalidates (never the other way round)
        status_code = 500
        text = "x"
    monkeypatch.setattr(gw.httpx, "delete", lambda *a, **k: R())
    gw.airtable_delete("Loans", "recX", source="t")
    assert read_cache.get(("k",), 60) is None


def test_the_fcc_read_is_cached_per_table_and_formula_and_a_write_makes_it_read_again(monkeypatch):
    calls = []
    def fake(table, formula="", **kw):
        calls.append((table, formula))
        return [{"id": "rec1", "fields": {"n": len(calls)}}]
    monkeypatch.setattr("tools.airtable_read_adapter.list_records", fake)
    first = service._read("Loans")
    assert service._read("Loans") == first and len(calls) == 1
    service._read("Loans", "AND(1)")
    service._read("Assets")
    assert len(calls) == 3                                                      # another formula / table is another read
    first[0]["fields"]["n"] = 777
    assert service._read("Loans")[0]["fields"]["n"] == 1                        # a caller cannot poison the cache
    read_cache.bump()
    service._read("Loans")
    assert len(calls) == 4


def test_the_fcc_read_cache_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("FCC_READ_CACHE_SECONDS", "0")
    calls = []
    monkeypatch.setattr("tools.airtable_read_adapter.list_records", lambda t, f="", **k: calls.append(t) or [])
    service._read("Loans")
    service._read("Loans")
    assert len(calls) == 2


def test_the_owner_profile_is_looked_up_once_and_only_a_unique_match_is_remembered(monkeypatch):
    seen = []
    state = {"rows": [{"id": "recEli"}]}
    def fake(table, query, **kw):
        seen.append(table)
        return list(state["rows"])
    monkeypatch.setattr(owner_resolution, "list_records", fake)
    assert owner_resolution.resolve_profile_record_strict("eliyahu") == ("recEli", "ok")
    assert owner_resolution.resolve_profile_record_strict("Eliyahu") == ("recEli", "ok") and len(seen) == 1       # same person, any case: one lookup
    read_cache.clear()
    state["rows"] = [{"id": "recA"}, {"id": "recB"}]
    assert owner_resolution.resolve_profile_record_strict("eliyahu") == (None, owner_resolution.AMBIGUOUS)
    state["rows"] = []
    assert owner_resolution.resolve_profile_record_strict("eliyahu") == (None, owner_resolution.NOT_FOUND)       # failures are never remembered ...
    state["rows"] = [{"id": "recEli"}]
    assert owner_resolution.resolve_profile_record_strict("eliyahu") == ("recEli", "ok")                          # ... so the next call looks again
    def boom(*a, **k):
        raise RuntimeError("down")
    read_cache.clear()
    monkeypatch.setattr(owner_resolution, "list_records", boom)
    assert owner_resolution.resolve_profile_record_strict("eliyahu") == (None, owner_resolution.LOOKUP_FAILED)
    assert owner_resolution.resolve_profile_record_strict("") == (None, owner_resolution.EMPTY_ID)


def test_a_replaced_reader_never_shares_entries_with_the_real_one(monkeypatch):
    monkeypatch.setattr(owner_resolution, "list_records", lambda *a, **k: [{"id": "recOne"}])
    assert owner_resolution.resolve_profile_record_strict("eliyahu")[0] == "recOne"
    monkeypatch.setattr(owner_resolution, "list_records", lambda *a, **k: [{"id": "recTwo"}])
    assert owner_resolution.resolve_profile_record_strict("eliyahu")[0] == "recTwo"
