# core/neon_backup.py — daily backup of the Neon records to Google Drive
#
# AIRTABLE-EXIT stage 1. Once tables move from Airtable to Neon
# (NEON_TABLES), Neon is the only copy of their records. This job writes all
# of airtable_records to one gzip JSON file in Drive, at most once a day.
#
# Off by default: nothing runs unless NEON_DRIVE_BACKUP is on.
#
# When it runs. Render's free plan puts the server to sleep after 15 idle
# minutes, and a sleeping server runs no scheduled job. So the check runs
# about a minute after each start (the first wake of the day does the
# backup) and then hourly while the server stays up. The time of the last
# good backup is kept in Neon (neon_backup_runs, migration 009), because /tmp
# is wiped on every start. Between checks the next due time is kept in
# memory, so an hourly check that isn't due doesn't touch Neon at all — the
# stage 1 rule: no job may wake Neon more often than hourly.
#
# Where. The Drive folder NEON_BACKUP_DRIVE_FOLDER_ID if set, otherwise a
# folder "neon-backups" under the BOSS root folder (GOOGLE_DRIVE_FOLDER_ID),
# created on first use. Old files are never deleted.
#
# Never raises: every outcome comes back as a dict and is logged.
#
# No I/O at import time.

from __future__ import annotations

import gzip
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)

FLAG = "NEON_DRIVE_BACKUP"
FORMAT = "boss-neon-backup/1"
INTERVAL = timedelta(hours=24)
RETRY_AFTER = timedelta(hours=1)
FOLDER_NAME = "neon-backups"
STARTUP_DELAY_SECONDS = 60
MIME_TYPE = "application/gzip"

_lock = threading.Lock()
_next_check_at: Optional[datetime] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def reset_state() -> None:
    """Forget the in-memory due time (tests)."""
    global _next_check_at
    _next_check_at = None


def build_backup(grouped: dict[str, list[dict]], created_at: datetime) -> tuple[bytes, int]:
    """The gzip JSON file and the number of records in it."""
    count = sum(len(records) for records in grouped.values())
    document = {
        "format": FORMAT,
        "created_at": created_at.astimezone(timezone.utc).isoformat(),
        "counts": {table: len(records) for table, records in sorted(grouped.items())},
        "tables": {table: grouped[table] for table in sorted(grouped)},
    }
    raw = json.dumps(document, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return gzip.compress(raw, mtime=0), count


def read_backup(payload: bytes) -> dict[str, list[dict]]:
    """The records of a backup file, grouped by table (for a restore)."""
    document = json.loads(gzip.decompress(payload).decode("utf-8"))
    if document.get("format") != FORMAT:
        raise ValueError(f"not a {FORMAT} file")
    tables = document.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("backup file has no tables")
    for table, records in tables.items():
        if not isinstance(records, list) or len(records) != document.get("counts", {}).get(table):
            raise ValueError(f"backup file is inconsistent for table {table!r}")
    return tables


def file_name(created_at: datetime) -> str:
    return f"neon-backup-{created_at.astimezone(timezone.utc).strftime('%Y-%m-%d-%H%M')}Z.json.gz"


# ── Neon access (neon_backup_runs) ────────────────────────────────────


class RunLog:
    """Reads and writes neon_backup_runs through the shared pool."""

    def __init__(self, *, connection_factory=None, release_connection=None) -> None:
        if connection_factory is None:
            from core.database import get_conn
            connection_factory = get_conn
        if release_connection is None:
            from core.database import release_conn
            release_connection = release_conn
        self._get_conn = connection_factory
        self._release_conn = release_connection

    def _run(self, sql: str, params: tuple, fetch: bool):
        conn = self._get_conn()
        if conn is None:
            raise RuntimeError("postgres connection unavailable")
        try:
            try:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    row = cur.fetchone() if fetch else None
                conn.commit()
                return row
            except Exception:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                raise
        finally:
            self._release_conn(conn)

    def last_success(self) -> Optional[datetime]:
        row = self._run(
            "SELECT max(finished_at) FROM neon_backup_runs WHERE ok", (), fetch=True
        )
        value = row[0] if row else None
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value

    def record(self, *, started_at: datetime, ok: bool, record_count: int = 0,
               byte_count: int = 0, drive_file_id: str = "", error: str = "") -> None:
        self._run(
            "INSERT INTO neon_backup_runs (started_at, finished_at, ok, record_count, "
            "byte_count, drive_file_id, error) VALUES (%s, NOW(), %s, %s, %s, %s, %s)",
            (started_at, ok, record_count, byte_count, drive_file_id or None, (error or None)),
            fetch=False,
        )


# ── Drive ─────────────────────────────────────────────────────────────


def resolve_folder() -> Optional[str]:
    configured = os.environ.get("NEON_BACKUP_DRIVE_FOLDER_ID", "").strip()
    if configured:
        return configured
    import drive_adapter
    root = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "").strip() or "root"
    return drive_adapter.get_or_create_folder(FOLDER_NAME, root)


def upload(payload: bytes, name: str, folder_id: str) -> tuple[bool, str]:
    """(ok, Drive file id or error code)."""
    import drive_adapter
    result = drive_adapter.upload_file(payload, name, MIME_TYPE, folder_id)
    if result.ok:
        return True, result.file_id
    return False, result.error.error_code if result.error else "UPLOAD_FAILED"


# ── the job ───────────────────────────────────────────────────────────


def _flag_on() -> bool:
    from feature_flags import is_enabled
    return is_enabled(FLAG)


def run_if_due(
    *,
    now: Optional[datetime] = None,
    flag_on: Callable[[], bool] = _flag_on,
    run_log: Optional[RunLog] = None,
    dump: Optional[Callable[[], dict[str, list[dict]]]] = None,
    folder: Callable[[], Optional[str]] = resolve_folder,
    send: Callable[[bytes, str, str], tuple[bool, str]] = upload,
) -> dict:
    """Back up airtable_records to Drive if a day has passed. Never raises."""
    global _next_check_at
    try:
        if not flag_on():
            return {"status": "off"}
    except Exception as e:  # noqa: BLE001
        logger.error("[NeonBackup] flag read failed, skipping: %s", e)
        return {"status": "off"}

    if not _lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        now = now or _now()
        if _next_check_at is not None and now < _next_check_at:
            return {"status": "not_due", "next_check_at": _next_check_at.isoformat()}

        started = now
        try:
            log = run_log or RunLog()
            last = log.last_success()
        except Exception as e:  # noqa: BLE001
            logger.error("[NeonBackup] couldn't read the last backup time: %s", e)
            _next_check_at = now + RETRY_AFTER
            return {"status": "failed", "error": f"run log: {type(e).__name__}"}

        if last is not None and now - last < INTERVAL:
            _next_check_at = last + INTERVAL
            return {"status": "not_due", "next_check_at": _next_check_at.isoformat()}

        def fail(error: str) -> dict:
            global _next_check_at
            _next_check_at = now + RETRY_AFTER
            logger.error("[NeonBackup] backup failed: %s", error)
            try:
                log.record(started_at=started, ok=False, error=error[:500])
            except Exception as e:  # noqa: BLE001
                logger.error("[NeonBackup] couldn't record the failure: %s", e)
            return {"status": "failed", "error": error}

        try:
            if dump is None:
                from adapters.postgres_record_store import PostgresRecordStore
                grouped = PostgresRecordStore().dump()
            else:
                grouped = dump()
        except Exception as e:  # noqa: BLE001
            return fail(f"read records: {type(e).__name__}: {e}")

        payload, count = build_backup(grouped, now)
        if count == 0:
            # Nothing has moved to Neon yet: no file, check again tomorrow.
            _next_check_at = now + INTERVAL
            logger.info("[NeonBackup] airtable_records is empty — nothing to back up")
            return {"status": "empty"}

        try:
            folder_id = folder()
        except Exception as e:  # noqa: BLE001
            return fail(f"drive folder: {type(e).__name__}: {e}")
        if not folder_id:
            return fail("drive folder unavailable")

        try:
            ok, detail = send(payload, file_name(now), folder_id)
        except Exception as e:  # noqa: BLE001
            return fail(f"upload: {type(e).__name__}: {e}")
        if not ok:
            return fail(f"upload: {detail}")

        _next_check_at = now + INTERVAL
        try:
            log.record(started_at=started, ok=True, record_count=count,
                       byte_count=len(payload), drive_file_id=detail)
        except Exception as e:  # noqa: BLE001
            # The file is in Drive; without the row the next start backs up
            # again, which is harmless.
            logger.error("[NeonBackup] backup uploaded but not recorded: %s", e)
        logger.info("[NeonBackup] backed up %d records (%d bytes) to Drive", count, len(payload))
        return {"status": "ok", "records": count, "bytes": len(payload), "drive_file_id": detail}
    finally:
        _lock.release()
