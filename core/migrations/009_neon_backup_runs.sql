-- AIRTABLE-EXIT stage 1: a record of each daily backup of airtable_records
-- to Google Drive (core/neon_backup.py).
--
-- The server sleeps when idle on Render's free plan and /tmp is wiped on
-- every start, so the time of the last good backup has to live here. The
-- backup job reads the newest successful row to decide whether a day has
-- passed. Nothing reads or writes this table while NEON_DRIVE_BACKUP is off
-- (the default).
CREATE TABLE IF NOT EXISTS neon_backup_runs (
    id             BIGSERIAL   PRIMARY KEY,
    started_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at    TIMESTAMPTZ,
    ok             BOOLEAN     NOT NULL DEFAULT FALSE,
    record_count   INTEGER     NOT NULL DEFAULT 0 CHECK (record_count >= 0),
    byte_count     INTEGER     NOT NULL DEFAULT 0 CHECK (byte_count >= 0),
    drive_file_id  TEXT,
    error          TEXT
);

CREATE INDEX IF NOT EXISTS neon_backup_runs_ok_finished_idx
    ON neon_backup_runs (ok, finished_at DESC);
