# adapters/postgres_record_store.py — Airtable-shaped records on Neon
#
# AIRTABLE-EXIT stage 1. Stores the records of any table listed in
# NEON_TABLES in the generic table airtable_records
# (core/migrations/008_airtable_records.sql), through the shared
# core.database pool, and hands them back in exactly the shape the Airtable
# REST API uses: {"id": "rec…", "createdTime": "…Z", "fields": {...}}.
#
# Only tools/airtable_gateway.py uses this module, and only for a table that
# is listed in NEON_TABLES. With NEON_TABLES empty (the default) it is never
# imported, so it can't change behaviour.
#
# Contract:
#   - Every method raises RecordStoreError when the database can't be
#     reached or a statement fails. The gateway turns that into the same
#     failure its Airtable path reports (a False/None write, an
#     AirtableLookupError read). There is no silent fallback to Airtable:
#     a table lives in exactly one store at a time.
#   - Field values are stored the way Airtable returns them: an empty value
#     (None, "", [], False) is left out of "fields", and writing one clears
#     the field, like a PATCH with null in Airtable.
#   - New records get an id in Airtable's format (rec + 14 letters/digits),
#     so linked-record fields keep working while some tables are still in
#     Airtable.
#   - Each transaction runs in UTC with a statement timeout, so date
#     formulas match Airtable's defaults and a stuck query can't hang a
#     request.
#
# No I/O at import time.

from __future__ import annotations

import json
import logging
import secrets
import string
from datetime import datetime, timezone
from typing import Callable, Optional

from adapters.postgres_record_query import UnsupportedQuery, translate
from core.query_contract import Query

logger = logging.getLogger(__name__)

TABLE = "airtable_records"
STATEMENT_TIMEOUT = "10s"

_ID_ALPHABET = string.ascii_letters + string.digits
_ID_ATTEMPTS = 3


class RecordStoreError(RuntimeError):
    """The database couldn't be reached or a statement failed.

    outcome_unknown is True only when the COMMIT itself failed: the write may
    or may not have landed. Every other error was rolled back (or never
    started), so nothing was written.
    """

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


def new_record_id() -> str:
    """A fresh id in Airtable's format: rec + 14 letters/digits."""
    return "rec" + "".join(secrets.choice(_ID_ALPHABET) for _ in range(14))


def _is_empty(value: object) -> bool:
    return value is None or value == "" or value == [] or value is False


def _split_fields(fields: dict) -> tuple[dict, list[str]]:
    """(values to store, names to clear) — Airtable's view of empty values."""
    keep: dict = {}
    clear: list[str] = []
    for name, value in fields.items():
        if _is_empty(value):
            clear.append(str(name))
        else:
            keep[str(name)] = value
    return keep, clear


def _iso(ts: datetime) -> str:
    """Airtable's createdTime format: 2026-12-06T10:00:00.000Z."""
    ts = ts.astimezone(timezone.utc)
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def _record(record_id: str, fields: object, created_time: datetime) -> dict:
    if isinstance(fields, str):
        fields = json.loads(fields)
    return {"id": record_id, "createdTime": _iso(created_time), "fields": dict(fields or {})}


def _project(record: dict, wanted: Optional[list[str]]) -> dict:
    if not wanted:
        return record
    names = set(wanted)
    return {**record, "fields": {k: v for k, v in record["fields"].items() if k in names}}


def _order_by(sort: Optional[list[dict]], params: list) -> str:
    parts = []
    for item in sort or []:
        field = item.get("field")
        if not field:
            continue
        direction = str(item.get("direction", "asc")).lower()
        if direction not in {"asc", "desc"}:
            raise RecordStoreError(f"bad sort direction: {direction!r}")
        params.append(str(field))
        nulls = "NULLS FIRST" if direction == "asc" else "NULLS LAST"
        parts.append(f"(fields -> %s) {direction.upper()} {nulls}")
    parts.append("created_time ASC")
    parts.append("record_id ASC")
    return "ORDER BY " + ", ".join(parts)


def _positive_int(value: object) -> Optional[int]:
    if value in (None, "", 0, "0"):
        return None
    number = int(value)
    if number < 0:
        raise RecordStoreError(f"negative limit: {value!r}")
    return number


_OFFSET_PREFIX = "neon:"


def _parse_offset(offset: str) -> int:
    if not offset:
        return 0
    if not offset.startswith(_OFFSET_PREFIX):
        raise RecordStoreError(f"not a Neon page offset: {offset!r}")
    try:
        value = int(offset[len(_OFFSET_PREFIX):])
    except ValueError as exc:
        raise RecordStoreError(f"bad page offset: {offset!r}") from exc
    if value < 0:
        raise RecordStoreError(f"bad page offset: {offset!r}")
    return value


class PostgresRecordStore:
    """Airtable-shaped records in the airtable_records table."""

    def __init__(
        self,
        *,
        connection_factory: Optional[Callable[[], object]] = None,
        release_connection: Optional[Callable[[object], None]] = None,
        id_factory: Callable[[], str] = new_record_id,
    ) -> None:
        if connection_factory is None:
            from core.database import get_conn
            connection_factory = get_conn
        if release_connection is None:
            from core.database import release_conn
            release_connection = release_conn
        self._get_conn = connection_factory
        self._release_conn = release_connection
        self._new_id = id_factory

    # ── plumbing ──────────────────────────────────────────────────────

    def _run(self, work: Callable[[object], object]) -> object:
        conn = self._get_conn()
        if conn is None:
            raise RecordStoreError("postgres connection unavailable")
        try:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT set_config('statement_timeout', %s, true)", (STATEMENT_TIMEOUT,)
                    )
                    cur.execute("SELECT set_config('TimeZone', 'UTC', true)")
                    result = work(cur)
            except RecordStoreError:
                _safe_rollback(conn)
                raise
            except Exception as e:  # noqa: BLE001 — one error type for the gateway
                _safe_rollback(conn)
                raise RecordStoreError(f"{type(e).__name__}: {e}") from e
            try:
                conn.commit()
            except Exception as e:  # noqa: BLE001
                _safe_rollback(conn)
                raise RecordStoreError(
                    f"commit failed: {type(e).__name__}: {e}", outcome_unknown=True
                ) from e
            return result
        finally:
            self._release_conn(conn)

    # ── writes ────────────────────────────────────────────────────────

    def create(self, table: str, fields: dict) -> dict:
        """Insert one record and return it in Airtable's shape."""
        keep, _clear = _split_fields(fields)
        payload = json.dumps(keep, ensure_ascii=False)

        def work(cur):
            for _ in range(_ID_ATTEMPTS):
                record_id = self._new_id()
                cur.execute(
                    f"INSERT INTO {TABLE} (table_name, record_id, fields) "
                    "VALUES (%s, %s, %s::jsonb) ON CONFLICT (record_id) DO NOTHING "
                    "RETURNING record_id, fields, created_time",
                    (table, record_id, payload),
                )
                row = cur.fetchone()
                if row is not None:
                    return _record(row[0], row[1], row[2])
            raise RecordStoreError(f"no free record id after {_ID_ATTEMPTS} tries")

        return self._run(work)

    def patch(self, table: str, record_id: str, fields: dict) -> bool:
        """Change some fields of one record. False when there is no such record."""
        keep, clear = _split_fields(fields)
        payload = json.dumps(keep, ensure_ascii=False)

        def work(cur):
            cur.execute(
                f"UPDATE {TABLE} SET fields = (fields || %s::jsonb) - %s::text[], "
                "updated_at = NOW() WHERE table_name = %s AND record_id = %s "
                "RETURNING record_id",
                (payload, clear, table, record_id),
            )
            return cur.fetchone() is not None

        return bool(self._run(work))

    def delete(self, table: str, record_id: str) -> bool:
        """Delete one record. False when there is no such record."""

        def work(cur):
            cur.execute(
                f"DELETE FROM {TABLE} WHERE table_name = %s AND record_id = %s RETURNING record_id",
                (table, record_id),
            )
            return cur.fetchone() is not None

        return bool(self._run(work))

    # ── reads ─────────────────────────────────────────────────────────

    def get(self, table: str, record_id: str) -> Optional[dict]:
        def work(cur):
            cur.execute(
                f"SELECT record_id, fields, created_time FROM {TABLE} "
                "WHERE table_name = %s AND record_id = %s",
                (table, record_id),
            )
            row = cur.fetchone()
            return _record(row[0], row[1], row[2]) if row else None

        return self._run(work)

    def get_by_field(self, table: str, field: str, value: object) -> Optional[dict]:
        """First record whose field equals value as text — {field}='value'."""
        records, _ = self.list(
            table, Query("equals", (field, str(value), False, False)), max_records=1
        )
        return records[0] if records else None

    def list(
        self,
        table: str,
        query: Query | str = "",
        *,
        max_records: object = None,
        page_size: object = None,
        offset: str = "",
        fields: Optional[list[str]] = None,
        sort: Optional[list[dict]] = None,
    ) -> tuple[list[dict], Optional[str]]:
        """Records matching query, and the offset of the next page (or None).

        max_records caps the total across pages, like Airtable's maxRecords;
        page_size caps one call. Without page_size every match up to
        max_records comes back in one call.
        """
        try:
            where, params = translate(query)
        except UnsupportedQuery as e:
            raise RecordStoreError(f"query not supported on Neon: {e}") from e

        cap = _positive_int(max_records)
        size = _positive_int(page_size)
        start = _parse_offset(offset)
        if cap is not None and start >= cap:
            return [], None
        limit = size
        if cap is not None:
            limit = cap - start if limit is None else min(limit, cap - start)

        sql_params: list = [table]
        sql = f"SELECT record_id, fields, created_time FROM {TABLE} WHERE table_name = %s"
        if where:
            sql += f" AND {where}"
            sql_params.extend(params)
        sql += " " + _order_by(sort, sql_params)
        if limit is not None:
            # One extra row tells whether another page exists.
            sql += " LIMIT %s"
            sql_params.append(limit + 1)
        if start:
            sql += " OFFSET %s"
            sql_params.append(start)

        def work(cur):
            cur.execute(sql, tuple(sql_params))
            return list(cur.fetchall())

        rows = self._run(work)
        more = limit is not None and len(rows) > limit
        rows = rows[:limit] if limit is not None else rows
        records = [_project(_record(r[0], r[1], r[2]), fields) for r in rows]
        next_start = start + len(records)
        has_next = more and (cap is None or next_start < cap)
        return records, (f"{_OFFSET_PREFIX}{next_start}" if has_next else None)


def _safe_rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001
        pass
