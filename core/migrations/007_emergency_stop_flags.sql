-- Durable emergency-stop flags in PostgreSQL (Neon), replacing the Airtable
-- "Emergency Stop Flags" table once EMERGENCY_STOP_STORE=postgres is set.
--
-- Table only: no seed rows on purpose. Hard-coding enabled=false here could
-- silently lift a stop that is active in Airtable. The first read by
-- adapters/postgres_emergency_stop_store.py copies the current Airtable
-- values in once (only while this table is empty); until then reads come
-- back "invalid" and every EMERGENCY_STOP_* evaluation fails closed.
CREATE TABLE IF NOT EXISTS emergency_stop_flags (
    flag_name    TEXT PRIMARY KEY CHECK (btrim(flag_name) <> ''),
    enabled      BOOLEAN NOT NULL,
    operation_id TEXT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   TEXT,
    source       TEXT,
    reason       TEXT
);
