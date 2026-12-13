"""Tests for core/neon_backup.py and its scheduler wiring (AIRTABLE-EXIT stage 1).

The job is off by default (NEON_DRIVE_BACKUP). When on, it backs up Neon's
airtable_records to Drive at most once a day, and an hourly check that isn't
due must not touch Neon at all. The RunLog section uses a real local
PostgreSQL only when DATABASE_URL points at localhost and psycopg2 is
installed; it touches only rows it wrote itself.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest

from core import neon_backup as nb

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
RECORDS = {"Interaction Log": [
    {"id": "rec00000000000001", "createdTime": "2026-12-01T10:00:00.000Z", "fields": {"A": "א"}},
    {"id": "rec00000000000002", "createdTime": "2026-12-02T10:00:00.000Z", "fields": {}},
]}


class FakeLog:
    def __init__(self, last=None, fail_read=False):
        self.last = last
        self.fail_read = fail_read
        self.reads = 0
        self.rows = []

    def last_success(self):
        self.reads += 1
        if self.fail_read:
            raise RuntimeError("neon down")
        return self.last

    def record(self, **row):
        self.rows.append(row)


class FakeDrive:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def __call__(self, payload, name, folder_id):
        self.sent.append((payload, name, folder_id))
        return (True, "drive-file-1") if self.ok else (False, "UPLOAD_FAILED")


@pytest.fixture(autouse=True)
def fresh_state():
    nb.reset_state()
    yield
    nb.reset_state()


def run(log, drive=None, *, now=NOW, records=RECORDS, folder="folder-1", flag=True):
    return nb.run_if_due(
        now=now, flag_on=lambda: flag, run_log=log,
        dump=lambda: records, folder=lambda: folder, send=drive or FakeDrive(),
    )


def test_off_by_default_does_nothing(monkeypatch):
    monkeypatch.delenv("NEON_DRIVE_BACKUP", raising=False)
    import feature_flags
    feature_flags._RUNTIME.pop("NEON_DRIVE_BACKUP", None)
    log = FakeLog()
    result = nb.run_if_due(now=NOW, run_log=log, dump=lambda: RECORDS,
                           folder=lambda: "f", send=FakeDrive())
    assert result == {"status": "off"}
    assert log.reads == 0


def test_first_run_backs_up_and_records():
    log, drive = FakeLog(), FakeDrive()
    result = run(log, drive)
    assert result["status"] == "ok" and result["records"] == 2
    assert len(drive.sent) == 1
    payload, name, folder = drive.sent[0]
    assert name == "neon-backup-2026-12-13-0900Z.json.gz" and folder == "folder-1"
    assert nb.read_backup(payload) == RECORDS
    assert log.rows[0]["ok"] is True and log.rows[0]["drive_file_id"] == "drive-file-1"
    assert log.rows[0]["record_count"] == 2


def test_hourly_check_after_a_backup_does_not_touch_neon():
    log = FakeLog()
    run(log)
    reads = log.reads
    result = run(log, now=NOW + timedelta(hours=1))
    assert result["status"] == "not_due"
    assert log.reads == reads


def test_backup_from_neon_less_than_a_day_old_is_not_repeated():
    log, drive = FakeLog(last=NOW - timedelta(hours=5)), FakeDrive()
    result = run(log, drive)
    assert result["status"] == "not_due" and drive.sent == []
    # and the next hourly check stays in memory
    run(log, drive, now=NOW + timedelta(hours=1))
    assert log.reads == 1
    # once a day has passed since that backup, it runs again
    result = run(log, drive, now=NOW + timedelta(hours=19, minutes=1))
    assert result["status"] == "ok" and len(drive.sent) == 1


def test_empty_table_writes_no_file():
    log, drive = FakeLog(), FakeDrive()
    result = run(log, drive, records={})
    assert result == {"status": "empty"} and drive.sent == [] and log.rows == []
    assert run(log, drive, records={}, now=NOW + timedelta(hours=1))["status"] == "not_due"


def test_upload_failure_is_recorded_and_retried_after_an_hour():
    log = FakeLog()
    result = run(log, FakeDrive(ok=False))
    assert result["status"] == "failed"
    assert log.rows[0]["ok"] is False and "UPLOAD_FAILED" in log.rows[0]["error"]
    assert run(log, now=NOW + timedelta(minutes=30))["status"] == "not_due"
    assert run(log, now=NOW + timedelta(hours=1))["status"] == "ok"


def test_missing_folder_fails_without_uploading():
    log, drive = FakeLog(), FakeDrive()
    result = run(log, drive, folder=None)
    assert result["status"] == "failed" and drive.sent == []


def test_unreadable_run_log_fails_safely():
    log, drive = FakeLog(fail_read=True), FakeDrive()
    result = run(log, drive)
    assert result["status"] == "failed" and drive.sent == [] and log.rows == []


def test_dump_error_never_raises():
    log = FakeLog()

    def boom():
        raise RuntimeError("db")

    result = nb.run_if_due(now=NOW, flag_on=lambda: True, run_log=log, dump=boom,
                           folder=lambda: "f", send=FakeDrive())
    assert result["status"] == "failed" and log.rows[0]["ok"] is False


def test_a_second_run_while_one_is_going_is_skipped():
    assert nb._lock.acquire(blocking=False)
    try:
        assert run(FakeLog())["status"] == "busy"
    finally:
        nb._lock.release()


def test_backup_file_is_checked_on_read():
    payload, count = nb.build_backup(RECORDS, NOW)
    assert count == 2
    assert nb.build_backup(RECORDS, NOW)[0] == payload  # same input, same bytes
    import gzip
    import json
    doc = json.loads(gzip.decompress(payload))
    doc["counts"]["Interaction Log"] = 5
    with pytest.raises(ValueError):
        nb.read_backup(gzip.compress(json.dumps(doc).encode()))
    doc["format"] = "other"
    with pytest.raises(ValueError):
        nb.read_backup(gzip.compress(json.dumps(doc).encode()))


def test_folder_comes_from_env_first(monkeypatch):
    monkeypatch.setenv("NEON_BACKUP_DRIVE_FOLDER_ID", "set-folder")
    assert nb.resolve_folder() == "set-folder"


# ── scheduler wiring ──────────────────────────────────────────────────


class _NoopThread:
    started = []

    def __init__(self, *args, name=None, **kwargs):
        self.name = name

    def start(self):
        _NoopThread.started.append(self.name)


def _start(monkeypatch, flag: str | None):
    import feature_flags
    import lead_memory
    import scheduler
    import shabbat_guard

    if flag is None:
        monkeypatch.delenv("NEON_DRIVE_BACKUP", raising=False)
    else:
        monkeypatch.setenv("NEON_DRIVE_BACKUP", flag)
    feature_flags._RUNTIME.pop("NEON_DRIVE_BACKUP", None)

    def named_guard(func, *, name=None):
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)
        wrapper.__name__ = name or func.__name__
        return wrapper

    _NoopThread.started = []
    monkeypatch.setattr(scheduler.threading, "Thread", _NoopThread)
    monkeypatch.setattr(scheduler, "_automation_guard", named_guard)
    monkeypatch.setattr(shabbat_guard, "shabbat_safe", lambda job: job)
    monkeypatch.setattr(lead_memory, "job_flush_lead_memory", lambda: None)
    scheduler.schedule.clear()
    try:
        scheduler.start_scheduler()
        jobs = [j for j in scheduler.schedule.jobs if j.job_func.__name__ == "neon_backup"]
        return jobs, list(_NoopThread.started)
    finally:
        scheduler.schedule.clear()


def test_scheduler_checks_hourly(monkeypatch):
    jobs, _ = _start(monkeypatch, None)
    assert len(jobs) == 1
    assert jobs[0].interval == 60 and jobs[0].unit == "minutes"


def test_startup_check_only_when_flag_on(monkeypatch):
    _, threads = _start(monkeypatch, None)
    assert "neon-backup-startup" not in threads
    _, threads = _start(monkeypatch, "true")
    assert "neon-backup-startup" in threads


def test_scheduled_job_respects_the_flag(monkeypatch):
    import feature_flags
    import scheduler
    monkeypatch.delenv("NEON_DRIVE_BACKUP", raising=False)
    feature_flags._RUNTIME.pop("NEON_DRIVE_BACKUP", None)
    called = []
    monkeypatch.setattr(nb, "RunLog", lambda: called.append(1))
    scheduler._job_neon_backup()
    assert called == []


# ── run log against a real local PostgreSQL ──────────────────────────


def _local_pg():
    url = os.getenv("DATABASE_URL", "")
    if not url or urlparse(url).hostname not in ("localhost", "127.0.0.1"):
        return None
    try:
        import psycopg2
    except ImportError:
        return None
    return psycopg2.connect(url)


def test_run_log_on_real_postgres():
    pg = _local_pg()
    if pg is None:
        pytest.skip("needs a local DATABASE_URL and psycopg2")
    marker = datetime(1999, 1, 1, tzinfo=timezone.utc)
    try:
        with pg.cursor() as cur:
            cur.execute(Path("core/migrations/009_neon_backup_runs.sql").read_text(encoding="utf-8"))
        pg.commit()
        log = nb.RunLog(connection_factory=lambda: pg, release_connection=lambda c: None)
        before = log.last_success()
        log.record(started_at=marker, ok=False, error="test")
        assert log.last_success() == before  # a failed run isn't a backup
        log.record(started_at=marker, ok=True, record_count=2, byte_count=10, drive_file_id="x")
        last = log.last_success()
        assert last is not None and (before is None or last >= before)
    finally:
        with pg.cursor() as cur:
            cur.execute("DELETE FROM neon_backup_runs WHERE started_at = %s", (marker,))
        pg.commit()
        pg.close()
