# tools/airtable_gateway.py — Single Airtable Write Path
#
# ALL writes go through here: normalize → validate → audit → httpx PATCH/POST.
# Callers pass a source tag ("tma", "agent", "lead_capture") for audit trails.
#
# כלל ברזל: שכבה זו היא ה-gate היחיד לכתיבה ל-Airtable.
# אין לקרוא ל-httpx.patch/post על Airtable מחוץ לקובץ זה.

from __future__ import annotations

import logging
import os
import threading
import urllib.parse
from dataclasses import dataclass

import httpx

import schema_validator as _sv
from airtable_schema import FIELD_ALIASES

logger = logging.getLogger(__name__)

# Bounded observability for RuntimeSchemaProvider's state at the one point
# where "off" bypasses it entirely (see _log_schema_provider_validation_path
# below) — a set of already-logged state strings, not a per-call log. Cardinality
# is bounded by _SCHEMA_PROVIDER_STATES (3: off/shadow/enforce), so this never
# grows unbounded. Lock only guards the log-once check itself; never gates or
# delays the actual validation path.
_schema_provider_states_logged: set[str] = set()
_schema_provider_states_lock = threading.Lock()


def _log_schema_provider_validation_path(state: str) -> None:
    """Emits '[RuntimeSchemaProvider] validation_path state=<off|shadow|enforce>'
    at INFO once per distinct state value observed in this process — proves the
    validation path was reached and which state it saw, without one log line per
    write. Metadata only (the state string itself): no table name, no field
    names/values, no payload. Purely observational — never calls into
    RuntimeSchemaProvider/get_table_contract() itself, so state=="off" still
    means zero provider invocation, unchanged."""
    with _schema_provider_states_lock:
        if state in _schema_provider_states_logged:
            return
        _schema_provider_states_logged.add(state)
    logger.info("[RuntimeSchemaProvider] validation_path state=%s", state)


@dataclass(frozen=True)
class AirtableCreateOutcome:
    """Opt-in POST classification for callers that must preserve uncertainty."""

    status: str  # created | failed | outcome_unknown
    record: dict | None = None
    error: str = ""


# ══════════════════════════════════════════════════════════════════
# Configuration — per-table aliases and read-only fields
# ══════════════════════════════════════════════════════════════════

# FIELD_ALIASES imported from airtable_schema — single source of truth

# Formula / computed fields that Airtable will reject if we try to write them.
# Writing a formula field causes a 422 from Airtable.
READ_ONLY_FIELDS: dict[str, set[str]] = {
    "Leads": {
        # טמפרטורה / אימוג'י טמפרטורה / מד ציון / תצוגת ליד / עדיפות /
        # Suggested Followup were all deleted from the live table 15/09/2026
        # as redundant, zero-code-consumer display clutter (owner decision,
        # PIPELINE-1 Blocker #3 follow-up); kept here as no-op-safe guards,
        # same idiom as updated_at/created_at below — a write attempt against
        # a now-nonexistent field name is simply rejected early rather than
        # reaching Airtable.
        "טמפרטורה",                                        # formula: lead temperature (Hebrew) — deleted from Airtable
        "אימוג'י טמפרטורה", "מד ציון", "עדיפות",          # formula: display helpers — all deleted from Airtable
        "תצוגת ליד", "המלצת מעקב",                        # formula: computed display — deleted from Airtable
        "updated_at", "Updated At",                        # non-existent in schema — no-op safe
        "created_at", "Created At",                        # createdTime — Airtable fills automatically
        "Suggested Follwup", "Suggested Followup",         # formula (typo fixed 2026-06-15, keep both) — deleted from Airtable 15/09/2026
    },
    "Assets": {
        "Equity", "My Equity",                             # formula fields — Airtable auto-calculates
    },
    "משימות ודד ליינים": {
        "תאריך יצירה", "תאריך עדכון אחרון",               # createdTime + lastModifiedTime
    },
    "Blue View Buyers": {
        "Created At", "Last Updated",                      # createdTime + lastModifiedTime
    },
}

# Airtable multipleRecordLinks fields — value must be a list of rec IDs, never a bare string.
# Gateway coerces a bare "recXXX" string → ["recXXX"] and drops anything else (prevents 422).
LINKED_RECORD_FIELDS: dict[str, set[str]] = {
    "Leads": {"Owner"},
    "Media Files": {"Linked Lead"},
}

# Fields the agent should never write — security layer
_ALWAYS_FORBIDDEN: frozenset[str] = frozenset({"tenant", "owner_id", "user_id", "chat_id"})

# BUG-CHARGE-VAT-NONE-SENTINEL (live canary, 14/09/2026; extended 14/09/2026
# post-deploy after prod hit the same bug on a second field): the literal
# string "none" is a genuine Airtable singleSelect choice for these fields —
# VATRule.NONE = "none" (Payments/Payment Terms/Charges' "VAT Rule" field,
# choices none/add/included) and DocumentRequirement.NONE = "none"
# (Payments/Charges' "Document Requirement" field, choices
# receipt_required/invoice_required/expense_document_required/none) — both
# confirmed live against the Meta API schema (fldRiHY31yWFuYYJ5/
# fldj7Yv1IidQvTYLx for VAT Rule; fldRpYybbv4twn81N/fldfR0REoNJzbajOz for
# Document Requirement), not UI placeholders. The sentinel-"none"-drop rule
# below is otherwise correct (e.g. Leads' "status" field) but was global
# across every field/table, so it silently dropped crm_create_charge_from_term's
# required values, tripping the SPEC A1 atomic fail-closed guard and
# producing a reason-less "❌ אושר אך נכשל בביצוע" with no HTTP request ever
# attempted. airtable_schema.py has exactly two classes with a real "none"
# member (grepped: `"none"` only appears in VATRule and DocumentRequirement) —
# any future one must be added here too.
_SENTINEL_NONE_EXEMPT_FIELDS: frozenset[str] = frozenset({"VAT Rule", "Document Requirement"})

# PR2 rev.2 — Airtable Meta API field type strings for select fields.
# Same two literal values already used independently by tools/schema_governance.py.
_SELECT_FIELD_TYPES: frozenset[str] = frozenset({"singleSelect", "multipleSelects"})


# ══════════════════════════════════════════════════════════════════
# Core normalise / validate
# ══════════════════════════════════════════════════════════════════

def normalize_airtable_fields(table: str, fields: dict) -> dict:
    """Apply per-table FIELD_ALIASES → canonical Airtable field names."""
    aliases = FIELD_ALIASES.get(table, {})
    result: dict = {}
    for k, v in fields.items():
        canonical = aliases.get(k, k)
        result[canonical] = v
    return result


def validate_airtable_fields(table: str, fields: dict) -> tuple[dict, list[str]]:
    """
    Validate fields against schema_cache.json, strip read-only and forbidden fields.
    Returns (clean_fields, list_of_error_strings).
    clean_fields is safe to write; errors are warnings only (caller logs them).
    """
    errors: list[str] = []
    clean: dict = {}

    ro = READ_ONLY_FIELDS.get(table, set())

    for k, v in fields.items():
        # 1. key must be a non-empty string
        if not isinstance(k, str) or not k.strip():
            errors.append(f"invalid field key {repr(k)}")
            continue
        k = k.strip()

        # 2. forbidden security fields
        if k in _ALWAYS_FORBIDDEN:
            errors.append(f"forbidden field '{k}'")
            continue

        # 3. sentinel "none" — UI placeholder, not a valid Airtable select value
        #    (except fields where "none" is itself a real choice — see
        #    _SENTINEL_NONE_EXEMPT_FIELDS / BUG-CHARGE-VAT-NONE-SENTINEL)
        if isinstance(v, str) and v.strip() == "none" and k not in _SENTINEL_NONE_EXEMPT_FIELDS:
            errors.append(f"sentinel 'none' value for field '{k}'")
            continue

        # 4. read-only formula fields
        if k in ro:
            errors.append(f"read-only field '{k}' in {table}")
            continue

        # 5. multipleRecordLinks coercion — Airtable requires a list of rec IDs.
        #    Wrap a bare "recXXX" string; drop anything else (plain names → 422).
        lr_fields = LINKED_RECORD_FIELDS.get(table, set())
        if k in lr_fields:
            if isinstance(v, list):
                pass  # already correct format
            elif isinstance(v, str) and __import__("re").match(r"^rec\w+$", v):
                v = [v]
                errors.append(f"linked-record field '{k}' coerced string→list")
            else:
                errors.append(
                    f"linked-record field '{k}'={repr(v)} is not a rec ID or list — dropped"
                )
                continue

        clean[k] = v

    # (final) unknown-field guard — drop fields Airtable doesn't know about.
    # PR3B (rev.2): reads through RuntimeSchemaProvider.get_table_contract()
    # in shadow/enforce state instead of schema_validator directly. "off"
    # (default) preserves prior behavior exactly — the provider is never
    # even called. Do not reintroduce ad-hoc schema validation outside
    # RuntimeSchemaProvider going forward.
    from feature_flags import get_runtime_schema_provider_state
    state = get_runtime_schema_provider_state()
    _log_schema_provider_validation_path(state)

    legacy_unknown = _sv.validate_fields(table, clean)

    if state == "off":
        unknown = legacy_unknown
    else:
        provider_unknown = _provider_unknown_fields(table, clean)
        if state == "shadow":
            # BUG-SCHEMA-AUTHORITY-LEGACY-VETO (production-verified,
            # 05/09/2026): legacy schema_cache.json is refreshed on its own
            # separate cadence and can lag behind live Airtable schema
            # changes. This branch used to set `unknown = legacy_unknown`
            # unconditionally — so a stale legacy cache silently vetoed
            # fields the live/cached-live RuntimeSchemaProvider had already
            # fully verified exist (production: source=live mode=full
            # provider_unknown=[], yet the write was blocked on 5 fields
            # legacy_unknown flagged). The discrepancy WAS logged, but the
            # "(not blocking — shadow state)" wording was misleading —
            # legacy's own block still went through untouched.
            #
            # Fix: when RuntimeSchemaProvider is authoritative for this
            # table (mode="full" AND source in "live"/"cached" — a fresh
            # Meta API fetch or a still-valid last-good in-memory result),
            # legacy may no longer independently veto a field the
            # authoritative schema already confirmed exists — only fields
            # BOTH sources fail to recognize are blocked (fail closed only
            # when the authoritative schema can't establish the field
            # either). When the provider is NOT yet authoritative for this
            # table (name_only seed, or the PR3B.1 snapshot-archive tier —
            # both lower-confidence fallbacks), the existing safe fallback
            # is unchanged: legacy_unknown alone decides.
            #
            # This deliberately does NOT flip the other direction: shadow
            # still never blocks a field solely because the provider
            # rejects one that legacy allows (that stronger, riskier action
            # stays reserved for "enforce" — see
            # test_runtime_schema_provider.py's pre-existing
            # _CONTRACT_MISSING_SCORE shadow/enforce contract, which this
            # fix must not regress).
            authoritative = _provider_table_authoritative(table)
            if authoritative:
                unknown = [u for u in legacy_unknown if u in provider_unknown]
            else:
                unknown = legacy_unknown
            if set(provider_unknown) != set(legacy_unknown):
                logger.warning(
                    "[RuntimeSchemaProvider:SHADOW] discrepancy table=%s legacy_unknown=%s "
                    "provider_unknown=%s authoritative=%s (blocking only fields both "
                    "sources fail to recognize)",
                    table, legacy_unknown, provider_unknown, authoritative,
                )
        else:  # "enforce"
            unknown = provider_unknown

    for u in unknown:
        errors.append(f"unknown field '{u}' in {table} (not in schema_cache)")
        del clean[u]

    # (PR2 rev.2) select-value validation — reads through the same
    # RuntimeSchemaProvider contract, but only ever runs when
    # contract["mode"] == "full" (never during "name_only" seed fallback —
    # schema_cache.json has no choices to check against, so it must not
    # produce false positives; see core/runtime_schema_provider.py).
    # Independent flag/state from the unknown-field guard above — a table
    # can be enforce for one and shadow/off for the other.
    from feature_flags import get_select_value_validation_state
    value_state = get_select_value_validation_state()

    if value_state != "off":
        invalid = _provider_invalid_select_values(table, clean)
        for field, (value, allowed) in invalid.items():
            if value_state == "shadow":
                logger.warning(
                    "[SelectValueValidation:SHADOW] invalid value table=%s field=%s "
                    "value=%r allowed=%s (not blocking — shadow state)",
                    table, field, value, allowed,
                )
            else:  # "enforce"
                errors.append(
                    f"Airtable value validation failed: table={table} field={field} "
                    f"value={value!r} allowed={allowed}"
                )
                del clean[field]

    return clean, errors


def _provider_unknown_fields(table: str, fields: dict) -> list[str]:
    """Unknown-field list per RuntimeSchemaProvider.get_table_contract()."""
    from core.runtime_schema_provider import get_provider
    contract = get_provider().get_table_contract(table)
    known = contract["fields"].keys()
    return [k for k in fields if k not in known]


def _provider_table_authoritative(table: str) -> bool:
    """
    True when RuntimeSchemaProvider's contract for `table` is confidently
    resolved: mode="full" AND source in ("live", "cached") — tiers 1-2 of
    the provider's fallback chain (a fresh Meta API fetch, or a still-valid
    last-good in-memory result). source="snapshot"/"seed" (tiers 3-4,
    degraded fallbacks reached only when live/cached both failed) are
    deliberately excluded — those are lower-confidence than a genuinely
    live/cached-live schema and must not gain veto power over the existing
    safe (legacy-driven) fallback. See BUG-SCHEMA-AUTHORITY-LEGACY-VETO.
    """
    from core.runtime_schema_provider import get_provider
    contract = get_provider().get_table_contract(table)
    return contract["mode"] == "full" and contract["source"] in ("live", "cached")


def _provider_invalid_select_values(table: str, fields: dict) -> dict[str, tuple[object, list[str]]]:
    """
    Returns {field_name: (offending_value, allowed_choices)} for every
    singleSelect/multipleSelects field in `fields` whose value(s) aren't in
    RuntimeSchemaProvider's live choices for this table.

    Only runs when the provider's contract for this table is mode="full" —
    mode="name_only" (seed fallback) never has choices, so it's always
    skipped here rather than risk a false-positive block. A multipleSelects
    field with any invalid entry is reported (and, in enforce, dropped) as
    a whole — no partial-list filtering (PR2 rev.2 scope decision).
    """
    from core.runtime_schema_provider import get_provider
    contract = get_provider().get_table_contract(table)
    if contract["mode"] != "full":
        return {}

    invalid: dict[str, tuple[object, list[str]]] = {}
    for field, value in fields.items():
        info = contract["fields"].get(field)
        if not info or info["type"] not in _SELECT_FIELD_TYPES:
            continue
        choices = info["choices"]
        if not choices:
            continue  # select field with no configured options yet — nothing to check against

        if info["type"] == "multipleSelects":
            if not isinstance(value, list):
                continue  # not our shape to validate — leave to existing coercion/validation
            if any(v not in choices for v in value):
                invalid[field] = (value, choices)
        else:  # singleSelect
            if not isinstance(value, str):
                continue
            if value not in choices:
                invalid[field] = (value, choices)

    return invalid


# ══════════════════════════════════════════════════════════════════
# HTTP helpers
# ══════════════════════════════════════════════════════════════════

def _at_key() -> str:
    return os.environ.get("AIRTABLE_API_KEY", "")


def _at_base() -> str:
    base = os.environ.get("AIRTABLE_BASE_ID", "")
    if not base:
        raise RuntimeError("AIRTABLE_BASE_ID not set")
    return base


def _at_url(table: str) -> str:
    return f"https://api.airtable.com/v0/{_at_base()}/{urllib.parse.quote(table, safe='')}"


def _at_headers() -> dict:
    return {
        "Authorization": f"Bearer {_at_key()}",
        "Content-Type":  "application/json",
    }


def _safe_formula_param(value: str) -> str:
    """
    Escape a value for safe interpolation into an Airtable filterByFormula
    string literal. Single quotes are the field delimiter in Airtable
    formulas — backslash-escape them.

    This is the ONLY sanctioned way to interpolate user-controlled text into
    a filterByFormula string anywhere in the codebase (BUG-DH-03/04). Any
    code building filterByFormula with a raw f-string/format on unescaped
    input is a bug — route it through this function instead.
    """
    return value.replace("'", "\\'")


def escape_formula_value(value: object) -> str:
    """Escape one value for safe interpolation into an Airtable formula."""
    return _safe_formula_param(str(value))


# ══════════════════════════════════════════════════════════════════
# Audit
# ══════════════════════════════════════════════════════════════════

def _audit_log(
    source: str, table: str, op: str,
    record_id: str, keys: list[str], ok: bool,
) -> None:
    level = logging.INFO if ok else logging.WARNING
    logger.log(
        level,
        "[AUDIT:gateway] source=%s op=%s table=%s record=%s keys=%s ok=%s",
        source, op, table, record_id or "-", keys, ok,
    )


# ══════════════════════════════════════════════════════════════════
# AIRTABLE-EXIT — per-table store routing (NEON_TABLES)
# ══════════════════════════════════════════════════════════════════
#
# NEON_TABLES is a comma-separated list of table names, exactly as callers
# pass them to this gateway. A listed table is read and written in Neon
# (adapters/postgres_record_store.py, table airtable_records) instead of
# Airtable; every other table is untouched. Empty or unset (the default)
# means every table stays in Airtable, the Neon store is never imported and
# no database call is made — behaviour is exactly what it was.
#
# Reads of a listed table come only from Neon and never fall back to
# Airtable: if Neon can't be reached the read raises AirtableLookupError.
# A hand-built formula string can't run on a listed table and fails the
# same way; callers use core.query_contract queries instead.
#
# Writes to a listed table go to both stores (dual write), so Airtable stays
# a full copy while the table is on trial in Neon:
#   1. Airtable first. It gives the record its id and createdTime and works
#      out its computed fields. If Airtable fails, the write fails and Neon is
#      not touched, exactly as before the table moved.
#   2. Then the record Airtable sent back is copied into Neon as it is (same
#      id, createdTime and fields, computed values included), tried twice.
#      If Neon still fails, the record is safe in Airtable but Neon is behind
#      until scripts/airtable_neon_copy.py --apply copies the table again:
#        - a create still reports success (the record exists under a real
#          id; reporting a failure would make a caller create it twice),
#          with the error on the outcome and an ERROR log line;
#        - a patch reports False (repeating it is harmless and fixes both);
#        - a delete reports False (repeating it finishes the Neon side).
#
# NEON_ONLY_TABLES (comma-separated, empty by default) lists tables that stop
# writing to Airtable. A table there must also be in NEON_TABLES; only then
# are its writes made in Neon alone, with Neon giving new ids, and a Neon
# failure fails the write with no fallback.

_neon_store_instance = None
_neon_store_lock = threading.Lock()


def neon_tables() -> frozenset[str]:
    """Table names currently routed to Neon (empty by default)."""
    raw = os.environ.get("NEON_TABLES", "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def is_neon_table(table: str) -> bool:
    """True when this table's records live in Neon, not Airtable."""
    if not os.environ.get("NEON_TABLES", "").strip():
        return False
    return table in neon_tables()


def neon_only_tables() -> frozenset[str]:
    """Tables that write to Neon alone (empty by default)."""
    raw = os.environ.get("NEON_ONLY_TABLES", "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def is_neon_only_table(table: str) -> bool:
    """True when this table is in Neon and no longer written to Airtable."""
    return is_neon_table(table) and table in neon_only_tables()


def is_dual_write_table(table: str) -> bool:
    """True when this table is read from Neon and written to both stores."""
    return is_neon_table(table) and table not in neon_only_tables()


_MIRROR_ATTEMPTS = 2


def _mirror_to_neon(table: str, record: object, source: str, op: str) -> str:
    """Copy the record Airtable sent back into Neon. Returns "" or the error."""
    if not isinstance(record, dict) or not record.get("id"):
        error = "Airtable response has no record id"
    else:
        error = ""
        for _ in range(_MIRROR_ATTEMPTS):
            try:
                _neon_store().put_copies(table, [record])
                return ""
            except Exception as e:  # noqa: BLE001 — any failure leaves Neon behind
                error = f"{type(e).__name__}: {e}"
    record_id = record.get("id", "-") if isinstance(record, dict) else "-"
    logger.error(
        "[gateway:%s] dual write %s %s/%s: saved in Airtable, Neon copy failed: %s — "
        "Neon is behind until scripts/airtable_neon_copy.py --apply copies this table again",
        source, op, table, record_id, error,
    )
    return error


def _neon_store():
    global _neon_store_instance
    with _neon_store_lock:
        if _neon_store_instance is None:
            from adapters.postgres_record_store import PostgresRecordStore
            _neon_store_instance = PostgresRecordStore()
        return _neon_store_instance


def _neon_lookup_error(table: str, what: str, exc: Exception, status_code: int | None = None):
    return AirtableLookupError(
        f"{table} {what} (neon): {exc}", cause=exc, status_code=status_code
    )


def neon_list(
    table: str,
    query: object = "",
    *,
    max_records: int | str | None = None,
    page_size: int | None = None,
    offset: str = "",
    fields: list[str] | None = None,
    sort: list[dict[str, str]] | None = None,
) -> tuple[list[dict], str | None]:
    """List a Neon-routed table with a query; same errors as the Airtable reads."""
    from adapters.postgres_record_store import RecordStoreError

    try:
        return _neon_store().list(
            table, query, max_records=max_records, page_size=page_size,
            offset=offset, fields=fields, sort=sort,
        )
    except RecordStoreError as e:
        raise _neon_lookup_error(table, "list", e) from e


# ══════════════════════════════════════════════════════════════════
# Public write API
# ══════════════════════════════════════════════════════════════════

def _invalidate_read_cache() -> None:
    """A write is about to happen: whatever the in-process read cache holds is stale from now (a failed write invalidates too — never the other way round)."""
    try:
        from core import read_cache
        read_cache.bump()
    except Exception:                      # noqa: BLE001 — the cache must never block a write
        pass


def airtable_patch(
    table: str,
    record_id: str,
    fields: dict,
    source: str = "unknown",
    *,
    timeout: float = 10,
) -> bool:
    """
    PATCH an existing Airtable record.
    normalize → validate → audit → httpx PATCH
    Returns True on success.
    """
    _invalidate_read_cache()
    fields = normalize_airtable_fields(table, fields)
    clean, errors = validate_airtable_fields(table, fields)

    # SPEC A1 (Atomic Fail-Closed): a partial write (some fields silently
    # dropped by validate_airtable_fields) must not proceed and report
    # success — the caller/user would have no way to know data was lost.
    # dropped is computed against `fields` (post-normalize, pre-validate),
    # not the original caller payload, because normalize_airtable_fields
    # may rename keys (aliases) — comparing must stay within one namespace.
    # Coercions (e.g. a single "recXXX" string wrapped into ["recXXX"] for
    # a linked-record field) stay under the SAME key in `clean`, so they
    # are correctly NOT counted as dropped.
    dropped = set(fields.keys()) - set(clean.keys())
    if dropped:
        logger.warning(
            "[gateway:%s] PATCH %s/%s — fields dropped, write blocked: %s (all errors: %s)",
            source, table, record_id, sorted(dropped), errors,
        )
        _audit_log(source, table, "patch", record_id, [], ok=False)
        return False

    if not clean:
        logger.warning(
            "[gateway:%s] PATCH %s/%s — no valid fields after normalization",
            source, table, record_id,
        )
        _audit_log(source, table, "patch", record_id, [], ok=False)
        return False

    logger.debug(
        "[gateway:%s] PATCH %s/%s keys=%s",
        source, table, record_id, list(clean.keys()),
    )

    if is_neon_only_table(table):
        from adapters.postgres_record_store import RecordStoreError
        try:
            ok = _neon_store().patch(table, record_id, clean)
        except RecordStoreError as e:
            logger.warning("[gateway:%s] PATCH %s/%s (neon) error: %s", source, table, record_id, e)
            ok = False
        else:
            if not ok:
                logger.warning("[gateway:%s] PATCH %s/%s (neon) → not found", source, table, record_id)
        _audit_log(source, table, "patch", record_id, list(clean.keys()), ok=ok)
        return ok

    try:
        r = httpx.patch(
            f"{_at_url(table)}/{record_id}",
            headers=_at_headers(),
            json={"fields": clean},
            timeout=timeout,
        )
        ok = r.status_code == 200

        _audit_log(source, table, "patch", record_id, list(clean.keys()), ok=ok)
        if ok and is_dual_write_table(table):
            try:
                mirrored = r.json()
            except Exception:  # noqa: BLE001
                mirrored = None
            if _mirror_to_neon(table, mirrored, source, "patch"):
                return False
        if not ok:
            body = r.text[:300]
            if r.status_code == 422:
                try:
                    body = str(r.json())[:400]
                except Exception:
                    pass
            logger.warning(
                "[gateway:%s] PATCH %s/%s → %d: %s",
                source, table, record_id, r.status_code, body,
            )
        return ok
    except Exception as e:
        logger.warning("[gateway:%s] PATCH %s/%s error: %s", source, table, record_id, e)
        _audit_log(source, table, "patch", record_id, list(clean.keys()), ok=False)
        return False


def airtable_create(
    table: str,
    fields: dict,
    source: str = "unknown",
    *,
    timeout: float = 10,
    return_outcome: bool = False,
) -> dict | None | AirtableCreateOutcome:
    """
    POST a new Airtable record.
    normalize → validate → audit → httpx POST
    Returns the full Airtable record dict or None.  With return_outcome=True,
    returns an explicit created/failed/outcome_unknown classification.
    """
    _invalidate_read_cache()
    def outcome(status: str, record: dict | None = None, error: str = ""):
        return AirtableCreateOutcome(status, record, error) if return_outcome else record

    fields = normalize_airtable_fields(table, fields)
    clean, errors = validate_airtable_fields(table, fields)

    # SPEC A1 (Atomic Fail-Closed) — see identical reasoning in airtable_patch().
    dropped = set(fields.keys()) - set(clean.keys())
    if dropped:
        logger.warning(
            "[gateway:%s] POST %s — fields dropped, write blocked: %s (all errors: %s)",
            source, table, sorted(dropped), errors,
        )
        _audit_log(source, table, "create", "", [], ok=False)
        return outcome("failed")

    if not clean:
        logger.warning(
            "[gateway:%s] POST %s — no valid fields after normalization",
            source, table,
        )
        _audit_log(source, table, "create", "", [], ok=False)
        return outcome("failed")

    logger.debug("[gateway:%s] POST %s keys=%s", source, table, list(clean.keys()))

    if is_neon_only_table(table):
        from adapters.postgres_record_store import RecordStoreError
        try:
            record = _neon_store().create(table, clean)
        except RecordStoreError as e:
            logger.warning("[gateway:%s] POST %s (neon) error: %s", source, table, e)
            _audit_log(source, table, "create", "", list(clean.keys()), ok=False)
            status = "outcome_unknown" if e.outcome_unknown else "failed"
            return outcome(status, error=str(e))
        _audit_log(source, table, "create", record["id"], list(clean.keys()), ok=True)
        return outcome("created", record)

    try:
        r = httpx.post(
            _at_url(table),
            headers=_at_headers(),
            json={"fields": clean},
            timeout=timeout,
        )
        ok = r.status_code in (200, 201)
        if ok:
            response = r.json()
            rec_id = response.get("id", "?")
            _audit_log(source, table, "create", rec_id, list(clean.keys()), ok=True)
            mirror_error = ""
            if is_dual_write_table(table) and rec_id and rec_id != "?":
                mirror_error = _mirror_to_neon(table, response, source, "create")
            if return_outcome:
                if not rec_id or rec_id == "?":
                    return AirtableCreateOutcome(
                        "outcome_unknown", response,
                        "provider accepted POST without record id",
                    )
                if mirror_error:
                    return AirtableCreateOutcome(
                        "created", response, f"neon copy failed: {mirror_error}"
                    )
                return AirtableCreateOutcome("created", response)
            return response

        _audit_log(source, table, "create", "", list(clean.keys()), ok=False)
        body = r.text[:300]
        if r.status_code == 422:
            try:
                body = str(r.json())[:400]
            except Exception:
                pass
        logger.warning(
            "[gateway:%s] POST %s → %d: %s",
            source, table, r.status_code, body,
        )
        if return_outcome:
            status = "failed" if 400 <= r.status_code < 500 else "outcome_unknown"
            return AirtableCreateOutcome(
                status, error=f"provider returned HTTP {r.status_code}"
            )
        return None
    except Exception as e:
        logger.warning("[gateway:%s] POST %s error: %s", source, table, e)
        _audit_log(source, table, "create", "", [], ok=False)
        if return_outcome:
            return AirtableCreateOutcome("outcome_unknown", error=str(e))
        return None


class AirtableLookupError(Exception):
    """Raised by at_get_by_field on a network/HTTP failure — distinct from a
    clean "no matching record" result, so callers (esp.
    ActionContractRepository) can fail closed on a store outage instead of
    silently treating "can't reach Airtable" the same as "genuinely not found"."""

    def __init__(
        self,
        message: str,
        *,
        cause: Exception | None = None,
        status_code: int | None = None,
        response_text: str = "",
        response_url: str = "",
        response_reason: str = "",
    ):
        super().__init__(message)
        self.cause = cause
        self.status_code = status_code
        self.response_text = response_text
        self.response_url = response_url
        self.response_reason = response_reason


def at_get_by_field(table: str, field: str, value: str, *, timeout: float = 10) -> dict | None:
    """
    Finds a single record by an exact field match. Returns the raw Airtable
    record dict ({"id": ..., "fields": {...}}) or None if no match. Raises
    AirtableLookupError on a network/HTTP failure — the caller must not treat
    that the same as "not found" (see ActionContractRepository.get()).
    """
    if is_neon_table(table):
        from adapters.postgres_record_store import RecordStoreError
        try:
            return _neon_store().get_by_field(table, field, value)
        except RecordStoreError as e:
            raise _neon_lookup_error(table, f"{field}={value!r}", e) from e

    try:
        r = httpx.get(
            _at_url(table),
            headers=_at_headers(),
            params={
                "filterByFormula": f"{{{field}}}='{_safe_formula_param(str(value))}'",
                "maxRecords": 1,
            },
            timeout=timeout,
        )
    except Exception as e:
        raise AirtableLookupError(f"{table}/{field}={value!r}: {e}") from e

    if r.status_code != 200:
        raise AirtableLookupError(f"{table}/{field}={value!r}: HTTP {r.status_code}")

    records = r.json().get("records", [])
    return records[0] if records else None


def at_get_record(table: str, record_id: str, *, timeout: float = 10) -> dict:
    """Fetch one raw Airtable record by record ID."""
    if is_neon_table(table):
        from adapters.postgres_record_store import RecordStoreError
        try:
            record = _neon_store().get(table, record_id)
        except RecordStoreError as e:
            raise _neon_lookup_error(table, f"{record_id} get", e) from e
        if record is None:
            raise AirtableLookupError(
                f"{table}/{record_id} get (neon): not found", status_code=404
            )
        return record

    try:
        r = httpx.get(
            f"{_at_url(table)}/{record_id}",
            headers=_at_headers(),
            timeout=timeout,
        )
    except Exception as e:
        raise AirtableLookupError(f"{table}/{record_id} get error: {e}", cause=e) from e

    if r.status_code != 200:
        raise AirtableLookupError(
            f"{table}/{record_id} get: HTTP {r.status_code}",
            status_code=r.status_code,
            response_text=r.text,
            response_url=str(getattr(r, "url", "")),
            response_reason=str(getattr(r, "reason_phrase", "")),
        )
    return r.json()


def at_list_by_formula(
    table: str,
    formula: str,
    max_records: int | str | None = 100,
    *,
    fields: list[str] | None = None,
    sort: list[dict[str, str]] | None = None,
    paginate: bool = False,
    timeout: float = 10,
) -> list[dict]:
    """
    Lists records matching a caller-built filterByFormula string. The caller
    is responsible for escaping any interpolated values via
    _safe_formula_param() — this function does no escaping of its own (the
    formula may combine multiple conditions with AND()/OR(), which a single
    value-escaping helper can't safely do generically). Raises
    AirtableLookupError on a network/HTTP failure — same fail-closed contract
    as at_get_by_field(). On a NEON_TABLES table only an empty formula is
    accepted (a hand-built formula string can't run there).
    """
    if is_neon_table(table):
        # Same paging as Airtable: without paginate only the first page
        # (100 records, Airtable's default pageSize) comes back.
        records: list[dict] = []
        offset = ""
        while True:
            page, offset = neon_list(
                table, formula, max_records=max_records, page_size=100,
                offset=offset, fields=fields, sort=sort,
            )
            records.extend(page)
            if not paginate or not offset:
                return records

    params: dict[str, object] = {}
    if formula:
        params["filterByFormula"] = formula
    if max_records:
        params["maxRecords"] = max_records
    if fields:
        params["fields[]"] = fields
    if sort:
        for index, item in enumerate(sort):
            if "field" in item:
                params[f"sort[{index}][field]"] = item["field"]
            if "direction" in item:
                params[f"sort[{index}][direction]"] = item["direction"]

    records: list[dict] = []
    while True:
        try:
            r = httpx.get(
                _at_url(table),
                headers=_at_headers(),
                params=params,
                timeout=timeout,
            )
        except Exception as e:
            raise AirtableLookupError(f"{table} list error: {e}", cause=e) from e

        if r.status_code != 200:
            raise AirtableLookupError(
                f"{table} list: HTTP {r.status_code}",
                status_code=r.status_code,
                response_text=r.text,
                response_url=str(getattr(r, "url", "")),
                response_reason=str(getattr(r, "reason_phrase", "")),
            )

        payload = r.json()
        records.extend(payload.get("records", []))
        offset = payload.get("offset")
        if not paginate or not offset:
            return records
        params["offset"] = offset


def at_list_page(
    table: str,
    formula: str = "",
    *,
    page_size: int | None = None,
    offset: str = "",
    max_records: int | str | None = None,
    fields: list[str] | None = None,
    timeout: float = 10,
) -> tuple[list[dict], str | None]:
    """Fetch one Airtable records page and return its records and next offset."""
    if is_neon_table(table):
        return neon_list(
            table, formula, max_records=max_records,
            page_size=page_size if page_size is not None else 100,
            offset=offset, fields=fields,
        )

    params: dict[str, object] = {}
    if formula:
        params["filterByFormula"] = formula
    if page_size is not None:
        params["pageSize"] = page_size
    if max_records:
        params["maxRecords"] = max_records
    if fields:
        params["fields[]"] = fields
    if offset:
        params["offset"] = offset

    try:
        r = httpx.get(
            _at_url(table),
            headers=_at_headers(),
            params=params,
            timeout=timeout,
        )
    except Exception as e:
        raise AirtableLookupError(f"{table} page error: {e}", cause=e) from e

    if r.status_code != 200:
        raise AirtableLookupError(
            f"{table} page: HTTP {r.status_code}",
            status_code=r.status_code,
            response_text=r.text,
            response_url=str(getattr(r, "url", "")),
            response_reason=str(getattr(r, "reason_phrase", "")),
        )

    payload = r.json()
    records = payload.get("records")
    if not isinstance(records, list):
        raise AirtableLookupError(f"{table} records response is not a list")
    next_offset = payload.get("offset")
    if next_offset is not None and not isinstance(next_offset, str):
        raise AirtableLookupError(f"{table} pagination returned an invalid offset")
    return records, next_offset


def at_list_all_from_airtable(table: str, *, timeout: float = 20) -> list[dict]:
    """Every record of a table, read from Airtable itself even when the table
    is listed in NEON_TABLES. Read-only.

    Only the AIRTABLE-EXIT copy script (scripts/airtable_neon_copy.py) uses
    this, to copy a table to Neon and to compare the two copies. Everything
    else goes through the routed reads above. Raises AirtableLookupError on a
    network/HTTP failure, like the other reads.
    """
    records: list[dict] = []
    params: dict[str, object] = {"pageSize": 100}
    while True:
        try:
            r = httpx.get(_at_url(table), headers=_at_headers(), params=params, timeout=timeout)
        except Exception as e:
            raise AirtableLookupError(f"{table} copy read error: {e}", cause=e) from e
        if r.status_code != 200:
            raise AirtableLookupError(
                f"{table} copy read: HTTP {r.status_code}",
                status_code=r.status_code,
                response_text=r.text,
                response_url=str(getattr(r, "url", "")),
                response_reason=str(getattr(r, "reason_phrase", "")),
            )
        payload = r.json()
        page = payload.get("records")
        if not isinstance(page, list):
            raise AirtableLookupError(f"{table} records response is not a list")
        records.extend(page)
        offset = payload.get("offset")
        if not offset:
            return records
        if not isinstance(offset, str):
            raise AirtableLookupError(f"{table} pagination returned an invalid offset")
        params["offset"] = offset


def at_upsert(
    table: str,
    fields: dict,
    match_field: str,
    source: str = "unknown",
    fail_closed_on_lookup_error: bool = False,
) -> bool:
    """
    Create-or-update by match_field's value (e.g. contract_id). Intended for
    core/action_gateway.py's ExecutionLedger to persist ActionContracts.

    KNOWN LIMITATION — not safe under concurrent calls for the same
    match_field value: the lookup-then-write here is not atomic (classic
    TOCTOU), so two near-simultaneous at_upsert() calls for a brand-new
    contract_id could both see "no existing record" and both create one
    (duplicate rows), and two racing writes for an existing record could
    apply out of order (a stale status could overwrite a newer one — last
    HTTP call to land wins, not last logical call). There is no
    concurrency-safe alternative in this codebase yet for status transitions
    — a genuinely atomic coordination primitive outside Airtable is tracked
    separately as Phase 4B0.1. This function remains a plain best-effort
    upsert. Returns True on success.

    ``fail_closed_on_lookup_error`` is intentionally opt-in for compatibility
    with legacy callers. When enabled, an unavailable/error lookup returns
    False without attempting a create. Durable ActionContract callers enable
    it explicitly so an Airtable read failure can never become a duplicate
    row.
    """
    match_value = fields.get(match_field)
    if not match_value:
        logger.warning(
            "[gateway:%s] at_upsert %s — match_field '%s' missing/empty in fields",
            source, table, match_field,
        )
        return False

    try:
        existing = at_get_by_field(table, match_field, str(match_value))
    except AirtableLookupError as e:
        logger.warning("[gateway:%s] at_upsert %s lookup error: %s", source, table, e)
        if fail_closed_on_lookup_error:
            return False
        existing = None

    if existing:
        return airtable_patch(table, existing["id"], fields, source=source)
    return airtable_create(table, fields, source=source) is not None


def _delete_from_neon_too(table: str, record_id: str, source: str, *, airtable_ok: bool) -> bool:
    """Dual write: the Airtable delete is done (or the record was already
    gone there); delete the Neon copy. True when the record existed in at
    least one store and is gone from both."""
    from adapters.postgres_record_store import RecordStoreError
    try:
        found = _neon_store().delete(table, record_id)
    except RecordStoreError as e:
        logger.error(
            "[gateway:%s] dual write delete %s/%s: gone from Airtable, Neon delete failed: %s",
            source, table, record_id, e,
        )
        return False
    return airtable_ok or found


def airtable_delete(table: str, record_id: str, source: str = "unknown") -> bool:
    """DELETE an existing Airtable record. Returns True on success."""
    _invalidate_read_cache()
    if is_neon_only_table(table):
        from adapters.postgres_record_store import RecordStoreError
        try:
            ok = _neon_store().delete(table, record_id)
        except RecordStoreError as e:
            logger.warning("[gateway:%s] DELETE %s/%s (neon) error: %s", source, table, record_id, e)
            ok = False
        _audit_log(source, table, "delete", record_id, [], ok=ok)
        return ok

    try:
        r = httpx.delete(
            f"{_at_url(table)}/{record_id}",
            headers=_at_headers(),
            timeout=10,
        )
        ok = r.status_code == 200
        _audit_log(source, table, "delete", record_id, [], ok=ok)
        if not ok:
            logger.warning(
                "[gateway:%s] DELETE %s/%s → %d: %s",
                source, table, record_id, r.status_code, r.text[:200],
            )
        if is_dual_write_table(table) and (ok or r.status_code == 404):
            # 404: already gone from Airtable (e.g. a repeated delete); the
            # Neon side still has to go.
            return _delete_from_neon_too(table, record_id, source, airtable_ok=ok)
        return ok
    except Exception as e:
        logger.warning("[gateway:%s] DELETE %s/%s error: %s", source, table, record_id, e)
        _audit_log(source, table, "delete", record_id, [], ok=False)
        return False


# ══════════════════════════════════════════════════════════════════
# PR3A — Native attachment upload (Meta API ID resolution + uploadAttachment)
# ══════════════════════════════════════════════════════════════════
#
# Airtable's regular record PATCH/POST does not accept raw bytes for
# attachment fields — only {"url": ...} pointing at an already-public file.
# Uploading bytes we generated internally (no public URL) requires the
# dedicated binary upload endpoint below, which lives on a different host
# (content.airtable.com, not api.airtable.com) and needs the *field ID*,
# not the field name. Table/field name != table/field ID — always resolve
# via the Meta API rather than assuming they match.

def resolve_table_and_field_ids(table_name: str, field_name: str) -> tuple[str, str]:
    """
    Resolve Airtable's internal tableId/fieldId for (table_name, field_name)
    via the Meta API. Raises RuntimeError if either cannot be found —
    callers must fail closed, never guess an ID.
    """
    r = httpx.get(
        f"https://api.airtable.com/v0/meta/bases/{_at_base()}/tables",
        headers={"Authorization": f"Bearer {_at_key()}"},
        timeout=15,
    )
    r.raise_for_status()
    for t in r.json().get("tables", []):
        if t.get("name") == table_name:
            table_id = t["id"]
            for f in t.get("fields", []):
                if f.get("name") == field_name:
                    return table_id, f["id"]
            raise RuntimeError(
                f"field '{field_name}' not found in table '{table_name}' via Meta API"
            )
    raise RuntimeError(f"table '{table_name}' not found via Meta API")


def get_table_schema(table_name: str, *, timeout: float = 15) -> dict | None:
    """
    Fetch one table's live schema via the Meta API — same endpoint as
    resolve_table_and_field_ids(), but returns the whole table dict
    ({"id", "name", "fields": [{"id", "name", "type", ...}, ...]}) instead
    of resolving a single field ID, for callers that need to validate field
    *types*, not just existence (e.g. core/emergency_stop_preflight.py).

    Returns None if no table with this name exists in the base — a clean,
    non-error "not found" signal, distinct from a network failure. Raises
    AirtableLookupError on a network/HTTP failure — same fail-closed
    contract as at_get_by_field()/at_list_by_formula(). Read-only.
    """
    try:
        r = httpx.get(
            f"https://api.airtable.com/v0/meta/bases/{_at_base()}/tables",
            headers={"Authorization": f"Bearer {_at_key()}"},
            timeout=timeout,
        )
    except Exception as e:
        raise AirtableLookupError(f"meta schema fetch for table={table_name!r}: {e}") from e

    if r.status_code != 200:
        raise AirtableLookupError(
            f"meta schema fetch for table={table_name!r}: HTTP {r.status_code}"
        )

    for t in r.json().get("tables", []):
        if t.get("name") == table_name:
            return t
    return None


def get_base_metadata(*, timeout: float = 10) -> dict:
    """Fetch the full Airtable Meta API payload for the current base."""
    base = os.environ.get("AIRTABLE_BASE_ID", "")
    if not base:
        raise RuntimeError("AIRTABLE_BASE_ID לא מוגדר")
    try:
        r = httpx.get(
            f"https://api.airtable.com/v0/meta/bases/{base}/tables",
            headers={"Authorization": f"Bearer {_at_key()}"},
            timeout=timeout,
        )
    except Exception as e:
        raise AirtableLookupError("meta base metadata fetch failed", cause=e) from e

    if r.status_code != 200:
        raise AirtableLookupError(
            f"meta base metadata fetch: HTTP {r.status_code}",
            status_code=r.status_code,
            response_text=r.text,
            response_url=str(getattr(r, "url", "")),
            response_reason=str(getattr(r, "reason_phrase", "")),
        )
    return r.json()


def get_whoami(*, timeout: float = 10) -> dict:
    """Fetch the Airtable identity payload through the metadata boundary."""
    try:
        r = httpx.get(
            "https://api.airtable.com/v0/meta/whoami",
            headers={"Authorization": f"Bearer {_at_key()}"},
            timeout=timeout,
        )
    except Exception as e:
        raise AirtableLookupError("meta whoami fetch failed", cause=e) from e

    if r.status_code != 200:
        raise AirtableLookupError(
            f"meta whoami fetch: HTTP {r.status_code}",
            status_code=r.status_code,
            response_text=r.text,
            response_url=str(getattr(r, "url", "")),
            response_reason=str(getattr(r, "reason_phrase", "")),
        )
    return r.json()


def get_attachment_json(url: str, *, timeout: float = 15) -> object:
    """Download one already-selected Airtable attachment payload, read-only."""
    try:
        r = httpx.get(url, timeout=timeout)
    except Exception as e:
        raise AirtableLookupError("attachment download failed", cause=e) from e
    try:
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise AirtableLookupError(
            f"attachment download: HTTP {r.status_code}",
            status_code=r.status_code,
            response_text=r.text,
            response_url=str(getattr(r, "url", url)),
            response_reason=str(getattr(r, "reason_phrase", "")),
        ) from e
    return r.json()


def airtable_upload_attachment(
    record_id: str,
    field_id: str,
    filename: str,
    content_bytes: bytes,
    content_type: str,
    source: str = "unknown",
) -> dict:
    """
    Upload raw bytes as a native Airtable attachment on an existing record.
    This is a new write path inside the Gateway, not a bypass of it.
    Returns {"ok": bool, "error": str|None, "raw": dict}.
    """
    import base64

    b64 = base64.b64encode(content_bytes).decode("ascii")
    try:
        r = httpx.post(
            f"https://content.airtable.com/v0/{_at_base()}/{record_id}/{field_id}/uploadAttachment",
            headers={
                "Authorization": f"Bearer {_at_key()}",
                "Content-Type": "application/json",
            },
            json={"contentType": content_type, "filename": filename, "file": b64},
            timeout=30,
        )
        ok = r.status_code == 200
        _audit_log(source, "attachment_upload", "upload", record_id, [field_id], ok=ok)
        if ok:
            return {"ok": True, "error": None, "raw": r.json()}
        body = r.text[:300]
        logger.warning(
            "[gateway:%s] uploadAttachment %s/%s → %d: %s",
            source, record_id, field_id, r.status_code, body,
        )
        return {"ok": False, "error": f"HTTP {r.status_code}: {body}", "raw": {}}
    except Exception as e:
        logger.warning(
            "[gateway:%s] uploadAttachment %s/%s error: %s", source, record_id, field_id, e
        )
        _audit_log(source, "attachment_upload", "upload", record_id, [field_id], ok=False)
        return {"ok": False, "error": str(e), "raw": {}}


# ══════════════════════════════════════════════════════════════════
# Step 5 — Startup consistency check
# ══════════════════════════════════════════════════════════════════

def check_alias_consistency() -> list[str]:
    """
    Compare FIELD_ALIASES targets against schema_cache.json.
    Returns list of mismatch strings (empty = all OK).
    Call from app.py startup; logs CRITICAL on any mismatch.
    """
    mismatches: list[str] = []
    cache = _sv.get_known_fields  # callable: table → set[str]

    for table, aliases in FIELD_ALIASES.items():
        known = _sv.get_known_fields(table)
        if not known:
            # table not in cache — skip (cache may not be seeded yet)
            continue
        for variant, canonical in aliases.items():
            # read-only fields may not be writable but should still appear in schema
            if canonical not in known and canonical not in READ_ONLY_FIELDS.get(table, set()):
                msg = (
                    f"FIELD_ALIASES mismatch: {table}.{repr(canonical)} "
                    f"(alias for {repr(variant)}) not in schema_cache"
                )
                mismatches.append(msg)
                logger.critical("[gateway] %s", msg)

    return mismatches
