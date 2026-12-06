"""A tiny in-process cache for Airtable reads — fewer API calls, one owner.

The FCC screens read the same few tables many times per screen (the owner's Profile row alone is looked up on every permission filter), and the free Airtable plan
counts every call. This keeps a table read for a short time (``FCC_READ_CACHE_SECONDS``, default 60; 0 turns it off) and the strict owner -> Profile resolution for a
longer one (``OWNER_RESOLUTION_CACHE_SECONDS``, default 600; 0 turns it off).

Rules that keep it honest:
* any write through ``tools.airtable_gateway`` (create / patch / delete) bumps an EPOCH: every cached read made before it is stale, so the app never shows data older
  than its own last write; a manual edit in the Airtable UI shows up after at most the TTL;
* only SUCCESSFUL answers are cached — a failed lookup is retried at once and still fails closed;
* callers get a deep copy, so nobody can change what the next caller reads;
* the key carries the identity of the function that does the reading, so a replaced reader (a test double) never shares entries with the real one.
Nothing here is shared between processes: it is a per-worker memo, not a store.
"""

from __future__ import annotations

import copy
import os
import threading
import time

_lock = threading.Lock()
_epoch = 0
_entries: dict[tuple, tuple[float, int, object]] = {}
_stats = {"hits": 0, "misses": 0}


def _ttl(env: str, default: float) -> float:
    try:
        return max(float(os.getenv(env, default)), 0.0)
    except (TypeError, ValueError):
        return default


def read_ttl() -> float:
    return _ttl("FCC_READ_CACHE_SECONDS", 60.0)


def owner_ttl() -> float:
    return _ttl("OWNER_RESOLUTION_CACHE_SECONDS", 600.0)


def bump() -> None:
    """A write happened: everything read before now is stale."""
    global _epoch
    with _lock:
        _epoch += 1
        _entries.clear()


def clear() -> None:
    with _lock:
        _entries.clear()
        _stats.update(hits=0, misses=0)


def stats() -> dict:
    with _lock:
        return {**_stats, "entries": len(_entries), "epoch": _epoch}


def get(key: tuple, ttl: float):
    """The cached value (a deep copy) or None; ``ttl`` 0 never hits."""
    if ttl <= 0:
        return None
    with _lock:
        hit = _entries.get(key)
        if hit is not None and hit[1] == _epoch and time.monotonic() - hit[0] <= ttl:
            _stats["hits"] += 1
            return copy.deepcopy(hit[2])
        _stats["misses"] += 1
        return None


def put(key: tuple, value, ttl: float) -> None:
    if ttl <= 0:
        return
    with _lock:
        _entries[key] = (time.monotonic(), _epoch, copy.deepcopy(value))
        if len(_entries) > 256:                       # a handful of tables x formulas: this is only a runaway guard
            _entries.pop(next(iter(_entries)))
