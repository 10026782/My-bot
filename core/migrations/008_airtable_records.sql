-- AIRTABLE-EXIT stage 1: one generic table that can hold the records of any
-- Airtable table once that table is listed in NEON_TABLES.
--
-- Nothing reads or writes here while NEON_TABLES is empty (the default):
-- tools/airtable_gateway.py only imports adapters/postgres_record_store.py
-- for a table that is listed. Creating the table and functions changes no
-- behaviour.
--
-- Shape matches what the Airtable REST API returns, so code above the
-- gateway reads the same {"id", "createdTime", "fields"} dict:
--   record_id    — the Airtable id (rec + 14 chars). Copied records keep
--                  their id; new ones get one in the same format, so linked
--                  record fields stay valid across both stores.
--   table_name   — the table name exactly as callers pass it to the gateway.
--   fields       — the "fields" object, empty values left out the way
--                  Airtable leaves them out.
--   created_time — Airtable's createdTime (CREATED_TIME() in formulas).
CREATE TABLE IF NOT EXISTS airtable_records (
    table_name   TEXT        NOT NULL CHECK (btrim(table_name) <> ''),
    record_id    TEXT        PRIMARY KEY CHECK (record_id ~ '^rec[A-Za-z0-9]{14}$'),
    fields       JSONB       NOT NULL DEFAULT '{}'::jsonb
                             CHECK (jsonb_typeof(fields) = 'object'),
    created_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- The primary key is the record id alone: an id is unique across the whole
-- base in Airtable, so a copied id can never land in two tables here either.
-- Every lookup still filters on table_name too (a record asked for under the
-- wrong table is "not found", as in Airtable).

CREATE INDEX IF NOT EXISTS airtable_records_table_created_idx
    ON airtable_records (table_name, created_time, record_id);

-- ── Formula helpers ─────────────────────────────────────────────────
-- adapters/postgres_record_query.py translates the provider-neutral queries
-- (core/query_contract.py) into SQL over these helpers. They copy how an
-- Airtable formula sees a field value:
--   airtable_text(v) — the value as text: missing/null -> '', arrays joined
--                      with ', ' (lookups, linked records, multi-selects).
--   airtable_num(v)  — the value as a number, NULL when it isn't one.
--   airtable_ts(v)   — the value as a timestamp in UTC, NULL when it isn't a
--                      date; a bare date (YYYY-MM-DD) is midnight UTC.

CREATE OR REPLACE FUNCTION airtable_scalar_text(v jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN v IS NULL OR jsonb_typeof(v) = 'null' THEN ''
        WHEN jsonb_typeof(v) = 'string' THEN v #>> '{}'
        WHEN jsonb_typeof(v) = 'object' THEN
            coalesce(v ->> 'name', v ->> 'email', v ->> 'id', v::text)
        ELSE v #>> '{}'
    END
$$;

CREATE OR REPLACE FUNCTION airtable_text(v jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN v IS NULL OR jsonb_typeof(v) = 'null' THEN ''
        WHEN jsonb_typeof(v) = 'array' THEN coalesce(
            (SELECT string_agg(airtable_scalar_text(e), ', ' ORDER BY o)
               FROM jsonb_array_elements(v) WITH ORDINALITY AS t(e, o)),
            '')
        ELSE airtable_scalar_text(v)
    END
$$;

CREATE OR REPLACE FUNCTION airtable_num(v jsonb) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    IF v IS NULL OR jsonb_typeof(v) = 'null' THEN
        RETURN NULL;
    ELSIF jsonb_typeof(v) = 'number' THEN
        RETURN (v #>> '{}')::numeric;
    ELSIF jsonb_typeof(v) = 'string' AND btrim(v #>> '{}') ~ '^-?[0-9]+(\.[0-9]+)?$' THEN
        RETURN btrim(v #>> '{}')::numeric;
    END IF;
    RETURN NULL;
END
$$;

CREATE OR REPLACE FUNCTION airtable_ts(v jsonb) RETURNS timestamptz
LANGUAGE plpgsql STABLE AS $$
DECLARE
    s text;
BEGIN
    IF v IS NULL OR jsonb_typeof(v) <> 'string' THEN
        RETURN NULL;
    END IF;
    s := btrim(v #>> '{}');
    IF s ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
        RETURN (s || 'T00:00:00Z')::timestamptz;
    ELSIF s ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}' THEN
        -- A datetime without an offset is read as UTC, like Airtable's API.
        IF s ~ '(Z|[+-][0-9]{2}(:?[0-9]{2})?)$' THEN
            RETURN s::timestamptz;
        END IF;
        RETURN (s || 'Z')::timestamptz;
    END IF;
    RETURN NULL;
EXCEPTION WHEN others THEN
    RETURN NULL;
END
$$;
