# core/emergency_stop_bootstrap.py — PATCH 3B Step 5
#
# The one explicit startup-path function app.run_startup_sequence() calls
# to construct the durable store (AirtableEmergencyStopStore by default,
# PostgresEmergencyStopStore when EMERGENCY_STOP_STORE=postgres), wrap it in an
# EmergencyStopManager, inject it into feature_flags via
# configure_emergency_stop_manager(), and perform one synchronous
# hydration attempt so the manager's cache is warm (or its failure mode is
# known) before the caller starts the scheduler.
#
# No I/O at import time — the adapter/manager/feature_flags imports are all
# deferred inside bootstrap_emergency_stop(); importing this module does
# nothing but define the function and the result dataclass.
#
# Production EMERGENCY_STOP_* reads and writes use this manager after startup:
# feature_flags.is_enabled() delegates reads here, while tma_api and
# cost_monitor use the durable write API. Normal feature flags remain on their
# legacy in-memory/env path.
#
# ══════════════════════════════════════════════════════════════════
# Exception policy — documented outcome vs. unexpected failure
# ══════════════════════════════════════════════════════════════════
# Two DOCUMENTED, EXPECTED outcomes are reported as data, never as a raised
# exception, because the adapter (Step 2/2.5) and the manager (Step 1) are
# both already internally defensive about them:
#   - Airtable unavailable (network/HTTP/timeout)  -> ManagerStatus.store_status="unavailable"
#   - durable schema/data invalid                  -> ManagerStatus.store_status="invalid"
# Both leave the manager configured and fail-closed on affected flags —
# this function returns a result describing that, and the caller
# (app.run_startup_sequence()) proceeds to start the scheduler regardless.
#
# Everything else — a bug in construction (e.g. AirtableEmergencyStopStore
# or EmergencyStopManager raising ValueError on malformed
# known_flag_names, which should never happen with the defaults used
# here), an import failure, configure_emergency_stop_manager() itself
# raising (e.g. EmergencyStopManagerConflict from a genuine race), or
# ManagerStatus.store_status coming back as anything other than the three
# documented values (Step 5.1 hardening — see _require_valid_store_status
# below) — is UNEXPECTED, not a documented operational state, and is
# deliberately NOT caught anywhere in this module. It propagates straight
# out of bootstrap_emergency_stop() to the caller, which does not catch it
# either — an unexpected bootstrap bug must be exposed loudly and prevent
# the scheduler from starting, not be silently treated as "just another
# degraded state."

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

_VALID_STORE_STATUSES = frozenset({"ok", "unavailable", "invalid"})

# ══════════════════════════════════════════════════════════════════
# Store selection (Airtable -> Neon move, phase 1)
# ══════════════════════════════════════════════════════════════════
# EMERGENCY_STOP_STORE picks where the durable flags live:
#   unset / "airtable"  -> AirtableEmergencyStopStore (default, unchanged)
#   "postgres"          -> PostgresEmergencyStopStore (Neon), which seeds
#                          itself once from Airtable while its table is empty
# Any other value logs an error and keeps Airtable, the store that is
# known to work, rather than crashing startup over a typo.
#
# EMERGENCY_STOP_CACHE_SECONDS overrides how long a successful read is
# trusted before the manager reads the store again (clamped to 1..3600).
# Defaults differ per store:
#   Airtable: 7s, unchanged.
#   Postgres: 900s. The scheduler evaluates EMERGENCY_STOP_AUTOMATION every
#   2 minutes, and UptimeRobot keeps the free Render instance up 24/7. A 7s
#   cache would read Neon every 2 minutes, so its compute (which sleeps
#   only after 5 idle minutes) would never sleep: ~720 h/month x 0.25 CU =
#   ~180 CU-hours, past the Free plan's 100, and Neon would suspend the
#   compute mid-month, failing every stop flag closed. At 900s Neon is read
#   about every 15-17 minutes, awake ~5 of them: ~50 CU-hours/month, leaving
#   room for the bot's real database use.
#   This does NOT delay stops made through the bot: set_emergency_stop() /
#   clear_emergency_stop() (mini-app, cost watchdog) write in this same
#   single process and EmergencyStopManager.write() drops the cache, so the
#   next evaluation re-reads at once. The env force-stop still always wins.
#   What waits up to the cache time is a change typed straight into the
#   database, or one made by the old instance during a deploy overlap.
STORE_ENV = "EMERGENCY_STOP_STORE"
CACHE_SECONDS_ENV = "EMERGENCY_STOP_CACHE_SECONDS"
STORE_AIRTABLE = "airtable"
STORE_POSTGRES = "postgres"
DEFAULT_CACHE_SECONDS = {STORE_AIRTABLE: 7.0, STORE_POSTGRES: 900.0}
_MIN_CACHE_SECONDS = 1.0
_MAX_CACHE_SECONDS = 3600.0


def selected_store_kind() -> str:
    """Which durable store EMERGENCY_STOP_STORE asks for (default airtable)."""
    raw = (os.getenv(STORE_ENV) or "").strip().lower()
    if raw in ("", STORE_AIRTABLE):
        return STORE_AIRTABLE
    if raw == STORE_POSTGRES:
        return STORE_POSTGRES
    logger.error(
        "[EmergencyStop] %s=%r is not 'airtable' or 'postgres' — keeping the Airtable store",
        STORE_ENV, raw,
    )
    return STORE_AIRTABLE


def cache_seconds_for(store_kind: str) -> float:
    """TTL for EmergencyStopManager: env override if valid, else per-store default."""
    default = DEFAULT_CACHE_SECONDS[store_kind]
    raw = (os.getenv(CACHE_SECONDS_ENV) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.error(
            "[EmergencyStop] %s=%r is not a number — using %ss", CACHE_SECONDS_ENV, raw, default,
        )
        return default
    if value != value:  # NaN
        return default
    return min(max(value, _MIN_CACHE_SECONDS), _MAX_CACHE_SECONDS)


def _build_store(store_kind: str):
    """Construct the durable store. Imports are deferred (no I/O at import)."""
    if store_kind == STORE_POSTGRES:
        from adapters.postgres_emergency_stop_store import PostgresEmergencyStopStore

        def _airtable_seed_source():
            from adapters.airtable_emergency_stop_store import AirtableEmergencyStopStore
            return AirtableEmergencyStopStore()

        return PostgresEmergencyStopStore(seed_source_factory=_airtable_seed_source)

    from adapters.airtable_emergency_stop_store import AirtableEmergencyStopStore
    return AirtableEmergencyStopStore()


def _require_valid_store_status(store_status: object) -> None:
    """
    Step 5.1 hardening: ManagerStatus.store_status is contractually one of
    "ok"/"unavailable"/"invalid" (core.emergency_stop's own StoreStatus
    Literal) — anything else, INCLUDING None, means that contract broke
    somewhere below this function (a real bug, not an operational state we
    know how to handle). Raises RuntimeError rather than logging and
    treating it as just another degraded case — an unknown status must
    stop startup, not be quietly downgraded to "probably fine."
    """
    if store_status not in _VALID_STORE_STATUSES:
        raise RuntimeError(
            f"internal contract violation: store_status={store_status!r} is not one of "
            f"{sorted(_VALID_STORE_STATUSES)} — EmergencyStopManager.status() is contractually "
            "supposed to never produce this; treating it as a startup failure rather than "
            "silently continuing."
        )


@dataclass(frozen=True)
class EmergencyStopBootstrapResult:
    """What bootstrap_emergency_stop() actually did, for the caller (app.py
    startup logging) and for health_monitor.py to report accurately.

    configured:    True once a manager is (or already was) injected via
                   configure_emergency_stop_manager(). Always True when
                   this function returns normally — an unexpected failure
                   during construction/configuration propagates instead of
                   producing a configured=False result (see module
                   docstring's exception policy).
    store_status:  "ok" / "unavailable" / "invalid" — the two failure
                   values are documented, expected operational states, not
                   exceptions.
    flags_loaded:  count of flags actually hydrated into the cache — only
                   nonzero when store_status == "ok".
    """
    configured: bool
    store_status: Optional[str]
    flags_loaded: int
    error: str = ""
    store_kind: str = ""


def bootstrap_emergency_stop() -> EmergencyStopBootstrapResult:
    """
    Idempotent. Calling this more than once in the same process (e.g. a
    defensive double-call, mirroring the existing "scheduler thread already
    running -> skip" guard in app.py) detects an already-configured manager
    via feature_flags.get_emergency_stop_status() and returns its current
    status without constructing a second store/manager or re-triggering a
    fresh hydration attempt.

    Raises on an unexpected construction/configuration failure — see the
    module docstring's exception policy. Never raises for Airtable being
    unavailable or the durable schema/data being invalid; both come back as
    a normal EmergencyStopBootstrapResult.
    """
    import feature_flags

    existing = feature_flags.get_emergency_stop_status()
    if existing.configured:
        logger.info(
            "[EmergencyStop] bootstrap: manager already configured — skipping (idempotent)"
        )
        status = existing.manager_status
        if status is None:
            # configured=True with no manager_status is itself a contract
            # violation (feature_flags.get_emergency_stop_status() always
            # calls manager.status() when configured) — not a state we
            # know how to report as "just degraded."
            raise RuntimeError(
                "internal contract violation: get_emergency_stop_status() reported "
                "configured=True but manager_status is None"
            )
        _require_valid_store_status(status.store_status)
        return EmergencyStopBootstrapResult(
            configured=True,
            store_status=status.store_status,
            flags_loaded=(len(status.flags) if status.store_status == "ok" else 0),
            error=status.error,
        )

    from core.emergency_stop import EmergencyStopManager

    store_kind = selected_store_kind()
    ttl_seconds = cache_seconds_for(store_kind)
    store = _build_store(store_kind)
    manager = EmergencyStopManager(
        store=store,
        force_stop_provider=feature_flags._env_force_stop_provider,
        ttl_seconds=ttl_seconds,
    )
    logger.info(
        "[EmergencyStop] bootstrap: store=%s cache_seconds=%s", store_kind, ttl_seconds,
    )
    feature_flags.configure_emergency_stop_manager(manager)

    status = manager.status()  # forces the first hydration attempt, synchronously
    _require_valid_store_status(status.store_status)

    if status.store_status == "ok":
        logger.info(
            "[EmergencyStop] bootstrap hydration OK — source=durable, %d flags loaded",
            len(status.flags),
        )
    elif status.store_status == "unavailable":
        logger.error(
            "[EmergencyStop] bootstrap hydration UNAVAILABLE (%s) — manager stays configured; "
            "evaluations fail closed per stale-cache/unknown policy",
            status.error,
        )
    else:  # status.store_status == "invalid" — the only remaining case _require_valid_store_status allows
        logger.error(
            "[EmergencyStop] bootstrap hydration INVALID (%s) — schema/data problem, "
            "durable state not trusted, evaluations fail closed",
            status.error,
        )

    return EmergencyStopBootstrapResult(
        configured=True,
        store_status=status.store_status,
        flags_loaded=(len(status.flags) if status.store_status == "ok" else 0),
        error=status.error,
        store_kind=store_kind,
    )
