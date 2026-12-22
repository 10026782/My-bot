# core/lead_event_writer.py — BUG-104 TMA Lead Event Bridge
#
# Best-effort Lead Events writer for TMA-originated Lead mutations
# (status/outcome/field patches). Deliberately does NOT reuse
# capture_lead_event() — that function is gated by LEAD_CAPTURE and runs
# inbound-message inference (junk filtering, event_type-from-message-text)
# meant for free-text chat, neither of which applies to a structured TMA
# field change. Must only be called after the Leads write it documents has
# already succeeded — never before, never on failure.

from __future__ import annotations

import logging

from domain_utils import normalize_business_domain

logger = logging.getLogger(__name__)

_FALLBACK_DOMAIN = "general"


def _normalize_domain(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return _FALLBACK_DOMAIN
    return normalize_business_domain(raw) or _FALLBACK_DOMAIN


def _resolve_domain(lead_id: str, lead_domain: str | None) -> str:
    """
    lead_domain, if given, is normalized and used directly (no extra read).
    Otherwise, read the Lead record's own `domain` field once, after the
    caller's Leads write has already succeeded.
    """
    if lead_domain is not None:
        return _normalize_domain(lead_domain)

    try:
        from airtable_schema import LeadFields
        from tools.airtable_read_adapter import get_record_fields

        fields = get_record_fields("Leads", lead_id)
        raw = fields.get(LeadFields.DOMAIN)
        return _normalize_domain(raw)
    except Exception as e:
        logger.warning(
            "[LeadEventWriter] domain lookup failed for lead=%s: %s", lead_id, e,
        )
    return _FALLBACK_DOMAIN


def _serialize_applied_fields(applied_fields: dict) -> str:
    """
    Deterministic text representation — sorted keys, repr'd values. Never
    claims an old->new transition: we were not given the prior value, so we
    only state what was applied, not what changed from.
    """
    if not applied_fields:
        return ""
    parts = [f"{key}={applied_fields[key]!r}" for key in sorted(applied_fields.keys())]
    return ", ".join(parts)


def write_tma_lead_event(
    lead_id: str,
    action: str,
    applied_fields: dict,
    lead_domain: str | None = None,
) -> bool:
    """
    Best-effort Lead Event for a TMA-originated Lead mutation.

    Preconditions (enforced by every call site, not by this function):
      - the Leads write this event documents has already succeeded.

    Contract:
      - never raises — any failure is logged and this returns False.
      - a False return must never turn an already-successful Lead write
        into a reported failure for the HTTP caller.
      - not gated by LEAD_CAPTURE or any feature flag.
      - performs at most one extra Airtable read (Leads domain lookup,
        only when lead_domain is not supplied) and exactly one Airtable
        write attempt — no internal retry.
    """
    try:
        from airtable_schema import LeadEventFields, LeadEventType, Tables
        from tma_api import record_id, relation_payload
        from tools.airtable_gateway import airtable_create

        domain = _resolve_domain(lead_id, lead_domain)
        applied_repr = _serialize_applied_fields(applied_fields or {})
        summary = f"TMA {action}"
        message = f"{action}: {applied_repr}" if applied_repr else action

        fields = {
            LeadEventFields.NAME:       f"tma:{action}:{lead_id}",
            LeadEventFields.LEAD_LINK:  relation_payload(lead_id),
            LeadEventFields.EVENT_TYPE: LeadEventType.OTHER,
            LeadEventFields.DOMAIN:     domain,
            LeadEventFields.MESSAGE:    message[:5000],
            LeadEventFields.SUMMARY:    summary[:200],
            LeadEventFields.CHANNEL:    "tma",
        }

        rec = airtable_create(Tables.LEAD_EVENTS, fields, source="tma_lead_event")
        if not rec:
            logger.warning(
                "[LeadEventWriter] create failed: lead=%s action=%s", lead_id, action,
            )
            return False

        logger.info(
            "[LeadEventWriter] created event: lead=%s event_id=%s action=%s domain=%s",
            lead_id, record_id(rec) or "", action, domain,
        )
        return True

    except Exception as e:
        logger.error(
            "[LeadEventWriter] write_tma_lead_event error for lead=%s action=%s: %s",
            lead_id, action, e,
        )
        return False


# ── AIRTABLE-EXIT stage 4: the "Create Task on Business Outcome Change" ──
# Airtable automation, in code. The automation (wfldKagGSXAzZpTju) creates a
# Task linked to the lead, titled with the lead's Name, when a lead STARTS to
# match Business Outcome = needs_followup or meeting_scheduled. A Task created
# by Airtable never reaches Neon once Tasks moves there, so the same rule runs
# here, behind LEAD_OUTCOME_TASK (default off). Turn the flag on and the
# Airtable automation off together, or each outcome change makes two tasks.

LEAD_OUTCOME_TASK_FLAG = "LEAD_OUTCOME_TASK"
LEAD_OUTCOME_TASK_OUTCOMES = frozenset({"needs_followup", "meeting_scheduled"})


def _outcome_key(value) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def lead_outcome_task_wanted(applied_fields: dict) -> bool:
    """True when the flag is on and this Leads patch sets a trigger outcome."""
    try:
        from airtable_schema import LeadFields
        from feature_flags import is_enabled

        if not is_enabled(LEAD_OUTCOME_TASK_FLAG):
            return False
        return _outcome_key((applied_fields or {}).get(LeadFields.OUTCOME)) in LEAD_OUTCOME_TASK_OUTCOMES
    except Exception as e:
        logger.error("[LeadOutcomeTask] flag check failed: %s", e)
        return False


def read_lead_before_patch(lead_id: str) -> dict | None:
    """The lead's fields before the patch, or None when they can't be read."""
    try:
        from tools.airtable_read_adapter import get_record_fields

        return dict(get_record_fields("Leads", lead_id) or {})
    except Exception as e:
        logger.error("[LeadOutcomeTask] could not read lead=%s before the patch: %s", lead_id, e)
        return None


def create_lead_outcome_task(lead_id: str, before: dict | None, applied_fields: dict) -> str | None:
    """Create the follow-up Task once the Leads patch has succeeded.

    Like the Airtable automation, only when the lead starts to match: the
    outcome before the patch was not a trigger outcome and the patched one is.
    When the lead could not be read before the patch, no task is created
    (an ERROR is logged): a missing task can be added by hand, a duplicate
    every time the outcome is saved again cannot be told apart.

    Fields: title = the lead's Name (else its id), the Leads link, status
    "ממתין", and the lead's Domain and Owner when it has them.
    Never raises; returns the new Task id or None.
    """
    try:
        from airtable_schema import LeadFields, Tables, TaskFields
        from core.task_writer import prepare_task_create
        from tma_api import _TASK_DOMAIN_OPTIONS, _normalize_task_domain, record_id, relation_payload, relation_refs
        from tools.airtable_gateway import airtable_create

        new_outcome = _outcome_key((applied_fields or {}).get(LeadFields.OUTCOME))
        if new_outcome not in LEAD_OUTCOME_TASK_OUTCOMES:
            return None
        if before is None:
            logger.error(
                "[LeadOutcomeTask] lead=%s outcome=%s: previous outcome unknown, no task created",
                lead_id, new_outcome,
            )
            return None
        if _outcome_key(before.get(LeadFields.OUTCOME)) in LEAD_OUTCOME_TASK_OUTCOMES:
            return None

        name = before.get(LeadFields.NAME)
        title = name.strip() if isinstance(name, str) and name.strip() else lead_id
        fields = {
            TaskFields.NAME: title,
            TaskFields.STATUS: "ממתין",
            TaskFields.LEAD_LINK: relation_payload(lead_id),
        }
        domain = _normalize_task_domain(before.get(LeadFields.DOMAIN) or "") if isinstance(before.get(LeadFields.DOMAIN), str) else ""
        if domain in _TASK_DOMAIN_OPTIONS:                    # an exact Tasks.Domain option only (typecast is off)
            fields[TaskFields.DOMAIN] = domain
        owner = relation_refs(before.get(LeadFields.OWNER, []))
        if owner:
            fields[TaskFields.OWNER] = relation_payload(owner)

        rec = airtable_create(Tables.TASKS, prepare_task_create(fields), source="lead_outcome_task")
        if not rec:
            logger.error("[LeadOutcomeTask] task create failed: lead=%s outcome=%s", lead_id, new_outcome)
            return None
        task_id = record_id(rec) or ""
        logger.info("[LeadOutcomeTask] created task=%s for lead=%s outcome=%s", task_id, lead_id, new_outcome)
        return task_id or None
    except Exception as e:
        logger.error("[LeadOutcomeTask] error for lead=%s: %s", lead_id, e)
        return None
