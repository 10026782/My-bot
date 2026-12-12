# adapters/postgres_emergency_stop_store.py — emergency stop flags on Neon
#
# Concrete EmergencyStopStore (core/emergency_stop.py Protocol) backed by the
# PostgreSQL table emergency_stop_flags (core/migrations/007_*.sql), through
# the shared core.database pool. Selected by core.emergency_stop_bootstrap
# only when EMERGENCY_STOP_STORE=postgres; the default store stays Airtable.
#
# Same contract as adapters/airtable_emergency_stop_store.py:
#   - read() and write() never raise.
#   - database unreachable / query failed      -> status="unavailable"
#   - a known flag missing, a non-boolean value -> status="invalid"
#   - an unexpected bug while parsing           -> status="invalid" with an
#                                                  "internal_error: " prefix
#   - write() is followed by an independent readback that sets verified.
# Every non-"ok" read makes EmergencyStopManager fail closed (blocked=True).
#
# One-time seed: while the table is EMPTY, read() copies the current flags
# from a seed source (the Airtable store, wired by the bootstrap) in one
# transaction with ON CONFLICT DO NOTHING, then reads again. If the seed
# source can't be read the table stays empty and read() returns "invalid",
# so a stop that is active in Airtable is never lifted by defaulting to
# False. Seed attempts are rate-limited (seed_retry_seconds) so a broken
# Airtable isn't called on every evaluation. A table that has SOME rows but
# misses a known flag is never auto-filled: that is a data problem a person
# must look at, and it reads "invalid" (fail closed).
#
# No I/O at import time. core/emergency_stop.py does not import this module.

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Iterable, Optional

from core.emergency_stop import (
    KNOWN_EMERGENCY_STOP_FLAG_NAMES,
    FlagRecord,
    ReadResult,
    WriteResult,
)

logger = logging.getLogger(__name__)

TABLE = "emergency_stop_flags"

# Upper bound for any single statement, so a lock wait or a hung connection
# can't hold the manager's refresh lock (and every caller behind it) forever.
# Transaction-local (set_config(..., true)), so it is safe behind Neon's
# transaction-mode pooler.
STATEMENT_TIMEOUT = "5s"

_SELECT_SQL = f"SELECT flag_name, enabled, operation_id FROM {TABLE}"

_SEED_SQL = (
    f"INSERT INTO {TABLE} "
    "(flag_name, enabled, operation_id, updated_at, updated_by, source, reason) "
    "VALUES (%s, %s, %s, NOW(), %s, %s, %s) "
    "ON CONFLICT (flag_name) DO NOTHING"
)

_UPSERT_SQL = (
    f"INSERT INTO {TABLE} "
    "(flag_name, enabled, operation_id, updated_at, updated_by, source, reason) "
    "VALUES (%s, %s, %s, NOW(), %s, %s, %s) "
    "ON CONFLICT (flag_name) DO UPDATE SET "
    "enabled = EXCLUDED.enabled, operation_id = EXCLUDED.operation_id, "
    "updated_at = EXCLUDED.updated_at, updated_by = EXCLUDED.updated_by, "
    "source = EXCLUDED.source, reason = EXCLUDED.reason"
)

# Conditional write: the update only happens while the stored operation_id
# still equals the expected one, in the same statement (no read-then-write
# race, unlike the Airtable adapter's lookup + patch). No existing row means
# a plain insert, matching the Airtable adapter's "no record -> create".
_CONDITIONAL_UPSERT_SQL = (
    _UPSERT_SQL
    + f" WHERE {TABLE}.operation_id IS NOT DISTINCT FROM %s RETURNING flag_name"
)

_READBACK_SQL = f"SELECT enabled, operation_id FROM {TABLE} WHERE flag_name = %s"


class PostgresEmergencyStopStore:
    """EmergencyStopStore over the emergency_stop_flags table."""

    def __init__(
        self,
        known_flag_names: Iterable[str] = KNOWN_EMERGENCY_STOP_FLAG_NAMES,
        *,
        connection_factory: Optional[Callable[[], object]] = None,
        release_connection: Optional[Callable[[object], None]] = None,
        seed_source_factory: Optional[Callable[[], object]] = None,
        seed_retry_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._known_flag_names = frozenset(known_flag_names)
        if not self._known_flag_names:
            raise ValueError(
                "known_flag_names must not be empty — omit the argument to use "
                "KNOWN_EMERGENCY_STOP_FLAG_NAMES, the canonical default."
            )
        if connection_factory is None:
            from core.database import get_conn
            connection_factory = get_conn
        if release_connection is None:
            from core.database import release_conn
            release_connection = release_conn
        self._get_conn = connection_factory
        self._release_conn = release_connection
        self._seed_source_factory = seed_source_factory
        self._seed_retry_seconds = seed_retry_seconds
        self._clock = clock
        self._seed_lock = threading.Lock()
        self._next_seed_attempt_at: Optional[float] = None
        self._last_seed_error = ""

    # ── EmergencyStopStore.read() ─────────────────────────────────────

    def read(self) -> ReadResult:
        rows, error = self._select_all()
        if error:
            return ReadResult(status="unavailable", error=error)

        if not rows and self._seed_source_factory is not None:
            seeded, seed_error = self._maybe_seed()
            if not seeded:
                return ReadResult(
                    status="invalid",
                    error=f"{TABLE} is empty and was not seeded: {seed_error}",
                )
            rows, error = self._select_all()
            if error:
                return ReadResult(status="unavailable", error=error)

        try:
            return self._parse_rows(rows)
        except Exception as e:  # noqa: BLE001 — a parsing bug is not a network blip
            return ReadResult(
                status="invalid",
                error=f"internal_error: unexpected {type(e).__name__} parsing rows: {e}",
            )

    def _select_all(self) -> tuple[list, str]:
        conn = self._get_conn()
        if conn is None:
            return [], "postgres connection unavailable"
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)", (STATEMENT_TIMEOUT,)
                )
                cur.execute(_SELECT_SQL)
                rows = list(cur.fetchall())
            conn.commit()
            return rows, ""
        except Exception as e:  # noqa: BLE001 — Protocol contract: never raise
            _safe_rollback(conn)
            return [], f"read failed: {type(e).__name__}: {e}"
        finally:
            self._release_conn(conn)

    def _parse_rows(self, rows: list) -> ReadResult:
        flags: dict[str, FlagRecord] = {}
        invalid: list[str] = []
        duplicates: set[str] = set()

        for row in rows:
            name, enabled, operation_id = row[0], row[1], row[2]
            if not isinstance(name, str) or not name.strip():
                invalid.append(f"row with missing/blank flag_name: {name!r}")
                continue
            name = name.strip()
            if not isinstance(enabled, bool):
                invalid.append(f"{name}: enabled={enabled!r} is not a boolean")
                continue
            if name in flags:
                duplicates.add(name)
                continue
            flags[name] = FlagRecord(enabled=enabled, operation_id=operation_id)

        if invalid:
            return ReadResult(status="invalid", error=f"invalid rows: {invalid}")
        if duplicates:
            return ReadResult(status="invalid", error=f"duplicate flag_name rows: {sorted(duplicates)}")

        missing = sorted(self._known_flag_names - flags.keys())
        if missing:
            return ReadResult(status="invalid", error=f"missing flag rows: {missing}")

        return ReadResult(status="ok", flags=flags)

    # ── one-time seed from the old store ──────────────────────────────

    def _maybe_seed(self) -> tuple[bool, str]:
        with self._seed_lock:
            now = self._clock()
            if self._next_seed_attempt_at is not None and now < self._next_seed_attempt_at:
                return False, f"waiting to retry seed (last error: {self._last_seed_error})"
            self._next_seed_attempt_at = now + self._seed_retry_seconds
            ok, error = self._seed_once()
            self._last_seed_error = error
            if ok:
                self._next_seed_attempt_at = None
                logger.warning("[EmergencyStop] %s seeded from the previous store", TABLE)
            else:
                logger.error("[EmergencyStop] %s seed failed: %s", TABLE, error)
            return ok, error

    def _seed_once(self) -> tuple[bool, str]:
        try:
            source = self._seed_source_factory()
            result = source.read()
        except Exception as e:  # noqa: BLE001
            return False, f"seed source raised {type(e).__name__}: {e}"
        if getattr(result, "status", None) != "ok" or not result.flags:
            return False, (
                f"seed source status={getattr(result, 'status', None)!r} "
                f"error={getattr(result, 'error', '')!r}"
            )
        missing = sorted(self._known_flag_names - result.flags.keys())
        if missing:
            return False, f"seed source is missing flags: {missing}"

        conn = self._get_conn()
        if conn is None:
            return False, "postgres connection unavailable"
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)", (STATEMENT_TIMEOUT,)
                )
                for name in sorted(result.flags):
                    record = result.flags[name]
                    cur.execute(
                        _SEED_SQL,
                        (
                            name,
                            bool(record.enabled),
                            record.operation_id,
                            "system",
                            "airtable_seed",
                            "one-time copy from Airtable when the Postgres store was first used",
                        ),
                    )
            conn.commit()
            return True, ""
        except Exception as e:  # noqa: BLE001
            _safe_rollback(conn)
            return False, f"seed insert failed: {type(e).__name__}: {e}"
        finally:
            self._release_conn(conn)

    # ── EmergencyStopStore.write() ────────────────────────────────────

    def write(
        self,
        flag_name: str,
        enabled: bool,
        *,
        operation_id: str,
        updated_by: str,
        source: str,
        reason: str,
        expected_operation_id: Optional[str] = None,
    ) -> WriteResult:
        conn = self._get_conn()
        if conn is None:
            return WriteResult(ok=False, verified=False, error="postgres connection unavailable")
        params = (flag_name, bool(enabled), operation_id, updated_by, source, reason)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)", (STATEMENT_TIMEOUT,)
                )
                if expected_operation_id is None:
                    cur.execute(_UPSERT_SQL, params)
                    applied = True
                else:
                    cur.execute(_CONDITIONAL_UPSERT_SQL, params + (expected_operation_id,))
                    applied = cur.fetchone() is not None
            if not applied:
                _safe_rollback(conn)
                return WriteResult(
                    ok=False,
                    verified=False,
                    conflict=True,
                    error=(
                        f"expected_operation_id={expected_operation_id!r} "
                        "but the stored row has a different operation_id"
                    ),
                )
            conn.commit()
        except Exception as e:  # noqa: BLE001 — Protocol contract: never raise
            _safe_rollback(conn)
            return WriteResult(ok=False, verified=False, error=f"write failed: {type(e).__name__}: {e}")
        finally:
            self._release_conn(conn)

        return self._verify_write(flag_name, bool(enabled), operation_id)

    def _verify_write(self, flag_name: str, enabled: bool, operation_id: str) -> WriteResult:
        conn = self._get_conn()
        if conn is None:
            return WriteResult(ok=True, verified=False, error="readback failed: postgres connection unavailable")
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)", (STATEMENT_TIMEOUT,)
                )
                cur.execute(_READBACK_SQL, (flag_name,))
                row = cur.fetchone()
            conn.commit()
        except Exception as e:  # noqa: BLE001
            _safe_rollback(conn)
            return WriteResult(ok=True, verified=False, error=f"readback failed: {type(e).__name__}: {e}")
        finally:
            self._release_conn(conn)

        if row is None:
            return WriteResult(ok=True, verified=False, error="readback found no row")
        if row[0] != enabled:
            return WriteResult(ok=True, verified=False, error="readback mismatch: enabled")
        if row[1] != operation_id:
            return WriteResult(ok=True, verified=False, error="readback mismatch: operation_id")
        return WriteResult(ok=True, verified=True)


def _safe_rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 — a broken connection; release_conn discards it
        pass
