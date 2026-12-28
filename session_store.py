# session_store.py — DB-backed Universal Session Store
# מחליף את _LRUSessionStore הקיים ב-lead_qualifier.py
# flag: תמיד פעיל — תשתית קריטית, לא אופציונלית
#
# מה זה פותר:
#   _LRUSessionStore שומר ב-RAM בלבד → Render restart = אובדן sessions
#   + אין נראות לנציג אנושי אם ליד נטש
#
# מה מוסיפים:
#   1. sync לAirtable Sessions בכל שלב (step-by-step) — C58, ראה SPEC_C58_Universal_Sessions.md
#   2. updated_at timestamp בכל עדכון
#   3. channel consistency — שמירת ערוץ המקור
#   4. drop-off tracking — באיזה שלב נטשו
#   5. restore מDB בrestart — אפס אובדן sessions
#
# C58 — Universal Sessions: כתיבה ל-Tables.SESSIONS (טבלה קיימת, tblHLfE24lTkVUhz0),
# לא ל-Tables.LEAD_SESSIONS (לא קיימה בפועל ב-Airtable — 403). State JSON מחזיק את כל
# ה-state הקיים בשדה יחיד; context_type="lead" כברירת מחדל לתאימות לאחור.

from __future__ import annotations

import contextvars
import json
import logging
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Optional

from airtable_schema import SessionsFields as SF, Tables
from core.business_draft import (
    BusinessDraft,
    BusinessDraftError,
    DraftConflictError,
    DraftIdentityMismatchError,
    DraftState,
    deserialize_business_draft,
    serialize_business_draft,
)
from tma_api import record_fields, record_id as provider_record_id, relation_payload
from core.query_contract import Query, all_of, equals

logger = logging.getLogger(__name__)

_MAX_SESSIONS = 1000

# BUG-SESSION-DUP (04/09/2026 owner decision — SESSION CANONICALIZATION):
# single-tenant today (no live multi-tenant identity threads a real
# tenant_id into session_store's public API) — this is a documented,
# intentional placeholder so the canonical key format is already
# "tenant:channel:sender" the day F08 multi-tenancy goes live, without a
# migration. Never read as evidence multi-tenancy is active.
_DEFAULT_TENANT = "boss_hq"


def _canonical_session_key(channel: str, sender: str, tenant_id: str = _DEFAULT_TENANT) -> str:
    """The deterministic composite uniqueness key for one Session row.

    Persisted verbatim into SessionsFields.SESSION_ID — a field the schema
    already defined but that no code ever wrote or read (confirmed by
    audit, 04/09/2026). Format is stable and must never change without a
    migration: "tenant:channel:sender". A WhatsApp and a Telegram identity
    that happen to share the same raw sender-id string are different
    people/conversations and must never resolve to the same key.
    """
    return f"{tenant_id}:{str(channel or 'unknown').strip()}:{_normalize_sender(sender)}"


# BUG-SESSION-DUP-RAM (04/09/2026 — PR #1203 review follow-up):
# the RAM cache (PersistentSessionStore._store) was found keyed by bare
# sender only, even after the DB layer above was made channel-scoped — a
# WhatsApp and a Telegram identity sharing the same raw sender-id string
# could overwrite each other's RAM slot, so a later mutation on one
# channel could read/patch the OTHER channel's session object (the DB
# write would then correctly target that session's own Session ID, but
# the STATE read/mutated to produce it was already cross-channel
# contaminated). Reproduced and fixed by test_bug_session_dup_ram_isolation.py.
#
# Most of this store's ~20 public methods take only `sender` — no
# `channel` — and are called from ~60 sites across app.py and
# core/lead_candidate_handler.py. Threading `channel` through every one of
# those signatures/call sites was rejected as disproportionate to the bug:
# every real call site already runs downstream of exactly one channel-aware
# choke point per request (run_agent(), or a Telegram-only entry like the
# callback-query dispatcher / cmd_decision.py's registered handlers, which
# never receives WhatsApp traffic at all) — so the channel for the current
# request is always already known there, just not threaded further in.
# `set_request_channel()` below stamps it once into a ContextVar at each of
# those ~4 real entry points (see app.py: run_agent(), _webhook_telegram_impl,
# _webhook_whatsapp_impl, webhook_meta_whatsapp) and every method in this
# store that only receives `sender` reads it back via `_ram_key()` — zero
# change to any of the ~60 call sites' signatures or call shape.
#
# ContextVar, not a plain module global: each Flask request thread reads
# only what it itself set (or a stale value from a PRIOR request on a
# reused worker thread — never another thread's CONCURRENT request), so
# there is no cross-request race. A caller that never runs downstream of
# one of the entry points above (a bare unit test calling this store
# directly, e.g.) sees channel="" and `_ram_key()` falls back to "whatsapp"
# — the same last-resort default this store's public API already used
# everywhere before this fix (_new_session()'s and get_or_create()'s own
# prior hardcoded default) — so a caller with genuinely no channel
# information sees unchanged, single-implicit-channel behavior end to end.
_current_request_channel: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_current_request_channel", default="",
)


def set_request_channel(channel: str) -> None:
    """Stamp the channel for the current request/turn — call once, as early
    as possible, at each real channel-aware entry point (see BUG-SESSION-DUP-RAM
    above). Idempotent/safe to call more than once per request (e.g. both a
    webhook handler and run_agent() call it) — later calls in the same
    request are expected to report the same channel and simply re-set it."""
    _current_request_channel.set(str(channel or "").strip())


# ══════════════════════════════════════════════════
# BUG-106 — deterministic selection among duplicate Session rows
# ══════════════════════════════════════════════════

def _select_canonical_session_record(records: list[dict]) -> dict:
    """
    Deterministically picks ONE record out of possibly-many rows matching
    the same Sender ID (the Sessions filter formula is Sender-ID-only — no
    tenant/channel/context-type scoping, confirmed against the live schema;
    see the BUG-106 Contract Chain in BUG_AUDIT_LOG.md).

    Sorted by Updated At descending — "most recently active session for
    this sender" is the only signal the schema actually provides for "which
    one is current" (Sessions has no Status field at all, per BUG-098's
    finding). Without this, `records[0]` depended entirely on whatever
    order Airtable's API happened to return for an unsorted filter query —
    never a deliberate choice, and not guaranteed stable across requests.

    `sorted(..., reverse=True)` is stable: records that tie on Updated At
    (including ALL of them, when the field is absent/empty on every row)
    keep their original relative order rather than being reshuffled — this
    is what keeps `records[0]` selection unchanged for any caller/test that
    never populated Updated At in the first place.
    """
    return sorted(
        records,
        key=lambda r: record_fields(r).get(SF.UPDATED_AT, "") or "",
        reverse=True,
    )[0]


# ══════════════════════════════════════════════════
# Session Schema
# ══════════════════════════════════════════════════

def _new_session(domain: str = "real_estate", channel: str = "whatsapp") -> dict:
    """session dict — מה ששמור ב-RAM וב-Airtable (Tables.SESSIONS, ראה C58)."""
    return {
        "context_type": "lead",    # C58: Sessions היא טבלה גנרית; "lead" = תאימות לאחור
        "domain":       domain,
        "channel":      channel,   # ← channel consistency
        "step":         0,
        "answers":      {},
        "done":         False,
        "created_at":   _now_iso(),
        "updated_at":   _now_iso(),
        "drop_off_step": None,     # ← באיזה שלב נטש (None = לא נטש)
        "record_id":    "",        # Airtable record ID (של רשומת ה-Session עצמה)
        "last_uploaded_file": None,  # ← FileUploadResult dict, ראה Stage 0.6
        "last_tool_result":   None,  # ← dict, ראה C60 (Tool Context Awareness)
        "current_lead_record_id": "",  # ← BUG-NEW-09: ה-record_id האמיתי של הליד
                                        # (לא של רשומת ה-Session) — מונע פברוק record_id בסבבים הבאים
        "active_lead_candidate": None, # ← BUG-NEW-10/Section 4B: ליד שה-owner מכתיב, TTL 30 דקות
        "last_lead_candidate_batch": None,   # ← Section 4C: batch dictation state for follow-up routing
        "pending_lead_preview":     None,   # ← C89: preview candidates awaiting confirmation (FEATURE_AUTO_CAPTURE=OFF)
        "last_prompted_contract":   None,   # ← BUG-115: last ActionContract whose approval prompt was shown, TTL 600s
        "lead_draft":               None,   # ← Phase 1 follow-up: Lead Draft Card in progress (fill/review/edit), TTL 1800s
        "commercial_completion":    None,   # S2C: serialized completion state in universal Session JSON
        "deal_enrichment_offer":    None,   # ← DIAMOND REMEDIATION D1: parked post-creation Deal
                                             #   enrichment offer/loop (set_deal_enrichment_offer()),
                                             #   deliberately separate from "commercial_completion" —
                                             #   see that method's own docstring. Previously absent
                                             #   from this default shape (and from _sync_to_db()'s and
                                             #   _load_from_db()'s whitelists below), so despite
                                             #   set_deal_enrichment_offer() calling _sync_to_db(), the
                                             #   key was silently dropped on write and never restored
                                             #   on read — the whole offer/loop was RAM-only and lost
                                             #   on restart, LRU eviction, or a second worker process.
        "lead_deal_link":           None,   # ← LEAD-DEAL-ASSOCIATION Model B (/תקדםליד guided
                                             #   flow): {"step": "awaiting_lead"|"awaiting_deal",
                                             #   "lead_id": ..., "lead_name": ...} while a guided
                                             #   /תקדםליד conversation awaits the next answer.
                                             #   Own top-level key, same pattern as
                                             #   deal_enrichment_offer above — independent of
                                             #   "commercial_completion" so it can never be misread
                                             #   by the S2C restore()/answer_human() path.
        "task_recurrence_draft":    None,   # ← Task recurrence: {"recurrence", "tenant_id", "user_id",
                                             #   "created_at", "claimed_title"} — the recurrence the USER
                                             #   asked for while the date is being asked (TTL 1800s).
                                             #   Registered in _sync_to_db()/_load_from_db() below
                                             #   (the deal_enrichment_offer RAM-only-loss lesson).
        "business_drafts":          {},    # ← BUSINESSDRAFT PHASE 2: one canonical namespace,
                                             #   {entity_type: serialize_business_draft(...)} — a
                                             #   nested dict, not a new top-level key per entity
                                             #   kind (frozen v1 cardinality: one draft per
                                             #   tenant+channel+sender+entity_type). See
                                             #   save_business_draft()/load_business_draft() below.
    }


# ══════════════════════════════════════════════════
# FileUploadResult — Stage 0.6 (SPEC_File_Context_Reference.md)
# ══════════════════════════════════════════════════

@dataclass
class FileUploadResult:
    """תוצאת העלאת קובץ גנרית — מקור Drive או Decision Inbox.
    מ-C58 ואילך: נשמר בתוך State JSON (Tables.SESSIONS) — לא עוד RAM-only.
    type="drive_file" → file_id הוא record ID בטבלת Media Files, מקושר גם
    דרך SF.LINKED_MEDIA_FILE. type="inbox_file" → file_id הוא record ID
    ב-Decision Inbox (טבלה אחרת) — לא מקושר דרך LINKED_MEDIA_FILE כדי לא
    לכתוב record ID מטבלה לא נכונה לשדה linked-record (INVALID_RECORD_ID).
    """
    type: str               # "drive_file" | "inbox_file"
    url: str = ""
    file_id: str = ""
    original_filename: str = ""
    timestamp: str = ""
    conversation_id: str = ""


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _normalize_sender(sender: object) -> str:
    """Canonical representation used for cache keys and Airtable Sender ID."""
    return str(sender).strip()


# ══════════════════════════════════════════════════
# PersistentSessionStore
# ══════════════════════════════════════════════════

class PersistentSessionStore:
    """
    Session store עם:
    - LRU ב-RAM (מהיר, 1000 sessions)
    - Airtable sync בכל שלב (עמיד לrestart)
    - Drop-off tracking
    - Channel consistency
    """

    def __init__(self, maxsize: int = _MAX_SESSIONS):
        self._store: OrderedDict[str, dict] = OrderedDict()
        self._maxsize = maxsize
        # BUG-NEW-12: get_or_create is GET-then-POST — without a lock, two
        # concurrent calls for the same sender can both miss RAM+DB and
        # both create+sync a session, producing duplicate Airtable rows.
        self._create_lock = threading.Lock()

    # ── Read ──────────────────────────────────────

    def _ram_key(self, sender: str, channel: str = "") -> str:
        """The RAM-cache slot for (sender, channel) — see BUG-SESSION-DUP-RAM.

        `channel`, if given explicitly, always wins. Otherwise falls back to
        whatever set_request_channel() stamped for the current request, and
        "whatsapp" as the last resort — the exact same three-tier
        precedence get_or_create() uses to pick the channel a brand-new
        session is created with. Using ANY OTHER fallback here (e.g. the
        bare sender, with no channel at all) would reintroduce this bug in
        a subtler form: get_or_create() would create under a
        channel-scoped key while a sibling read like get_commercial_completion()
        (which calls self.get(sender) with no channel) computed a
        DIFFERENT, unscoped key for the exact same session — a guaranteed
        RAM miss on every read, not a cross-channel collision, but silently
        wrong either way. Consistency between create and read is what
        matters here, not the literal key shape."""
        sender = _normalize_sender(sender)
        resolved = str(channel or "").strip() or _current_request_channel.get() or "whatsapp"
        return _canonical_session_key(resolved, sender)

    @staticmethod
    def _strip_ram_key(key: str, channel: str) -> str:
        """Inverse of _ram_key() for a known channel — recovers the raw
        sender from a composite RAM key for callers that only ever see the
        key (get_all_active(), LRU eviction sync). A key that doesn't carry
        this channel's prefix (e.g. `channel` unknown/absent) is returned
        unchanged rather than mangled."""
        channel = str(channel or "").strip()
        if not channel:
            return key
        prefix = f"{_DEFAULT_TENANT}:{channel}:"
        return key.removeprefix(prefix) if key.startswith(prefix) else key

    def get(self, sender: str, channel: str = "") -> Optional[dict]:
        """מחזיר session מRAM. אם לא נמצא — מנסה מDB."""
        sender = _normalize_sender(sender)
        key = self._ram_key(sender, channel)
        if key in self._store:
            self._store.move_to_end(key)
            return self._store[key]

        # נסה לטעון מAirtable (אחרי restart) — channel-scoped when known,
        # so a cold RAM cache never restores the wrong channel's row for a
        # sender-id shared cross-channel (BUG-SESSION-DUP-RAM).
        resolved_channel = str(channel or "").strip() or _current_request_channel.get()
        restored = self._load_from_db(sender, channel=resolved_channel)
        if restored:
            self._store[key] = restored
            logger.info(f"[SessionStore] Restored session for {sender} from DB")
            return restored

        return None

    def get_or_create(
        self,
        sender: str,
        domain: str = "real_estate",
        channel: str = "",
    ) -> dict:
        """מחזיר קיים או יוצר חדש.

        BUG-SESSION-DUP (04/09/2026, cross-channel isolation): a session
        found for this sender on a DIFFERENT channel is never reused —
        Telegram and WhatsApp identities that happen to share the same raw
        sender-id string are different conversations. This is the one
        place in the public API that actually receives `channel`, so it is
        the enforcement point; see _canonical_session_key()'s docstring for
        why the DB-layer lookup (_find_best_session_in_db) is the other.
        BUG-SESSION-DUP-RAM extends this same isolation to the RAM cache
        itself (see _ram_key()) — the channel-mismatch branch below is now
        a defense-in-depth safety net rather than the primary guard: with a
        channel-scoped RAM key, a different-channel session for this sender
        simply lives in a different slot and is never returned by
        self.get(sender, channel=channel) in the first place.

        `channel` used to default to the literal "whatsapp" — every one of
        this store's other public methods that lazily creates a session
        (set_commercial_completion(), set_last_tool_result(), etc.) calls
        `self.get_or_create(sender)` with no channel at all, so ANY of them
        being the first touch for a brand-new Telegram sender silently
        mislabeled that session "whatsapp" from creation. Default is now ""
        — resolved from the current request's channel (set_request_channel())
        first, "whatsapp" only as the last-resort fallback for a caller
        with no request context at all (e.g. a direct unit test) — the
        exact same precedence _ram_key() already uses, so a session's
        `channel` field and its RAM slot never disagree.
        """
        sender = _normalize_sender(sender)
        channel = str(channel or "").strip() or _current_request_channel.get() or "whatsapp"
        existing = self.get(sender, channel=channel)
        if existing and existing.get("channel") == channel:
            return existing
        if existing:
            logger.warning(
                "[SessionStore] SESSION_CROSS_CHANNEL_COLLISION sender=%s "
                "existing_channel=%s requested_channel=%s -- not reusing",
                sender, existing.get("channel"), channel,
            )
        with self._create_lock:
            # Re-check under the lock — another thread may have created
            # (and synced) the session while we were waiting for it.
            existing = self.get(sender, channel=channel)
            if existing and existing.get("channel") == channel:
                return existing
            session = _new_session(domain, channel)
            key = self._ram_key(sender, channel)
            self._store[key] = session
            self._evict_if_needed()
            self._sync_to_db(sender, session, is_new=True)
            return session

    # ── Write ─────────────────────────────────────

    def update_step(
        self,
        sender: str,
        step: int,
        field_name: str,
        answer: str,
    ) -> None:
        """
        מעדכן תשובה לשלב + updated_at + מסנכרן לDB.
        נקרא אחרי כל תשובה של הליד.
        """
        session = self.get(sender)
        if not session:
            return

        session["step"]                    = step
        session["answers"][field_name]     = answer
        session["updated_at"]              = _now_iso()
        session["drop_off_step"]           = step  # יתעדכן ל-None כשיסיים

        self._sync_to_db(sender, session)

    def mark_done(self, sender: str, score: int = 0, tier: str = "COLD") -> None:
        """מסמן session כהושלם — לא נטש."""
        session = self.get(sender)
        if not session:
            return

        session["done"]          = True
        session["drop_off_step"] = None  # הושלם — לא drop-off
        session["updated_at"]    = _now_iso()
        session["score"]         = score
        session["tier"]          = tier

        self._sync_to_db(sender, session)
        logger.info(f"[SessionStore] Session done: {sender} | tier={tier} score={score}")

    def set_last_file(
        self,
        sender: str,
        result: FileUploadResult,
        domain: str = "real_estate",
        channel: str = "",
    ) -> None:
        """
        שומר את הקובץ האחרון שהועלה — לשימוש ע"י "זה הנספח" וכד'.
        מ-C58 ואילך נכתב גם ל-Airtable (תוך State JSON, ראה FileUploadResult docstring).
        BUG-SESSION-DUP-RAM: `channel` default changed from the literal
        "whatsapp" to "" (get_or_create() below resolves it from the
        current request's channel) — see get_or_create()'s docstring;
        cmd_decision.py (Telegram-only) calls this without a channel arg.
        """
        session = self.get_or_create(sender, domain, channel)
        session["last_uploaded_file"] = asdict(result)
        session["updated_at"]         = _now_iso()
        self._sync_to_db(sender, session)

    def get_last_file(self, sender: str) -> Optional[dict]:
        """מחזיר את ה-FileUploadResult (כdict) האחרון, אם קיים."""
        session = self.get(sender)
        if not session:
            return None
        return session.get("last_uploaded_file")

    def set_last_tool_result(self, sender: str, result: dict) -> None:
        """שומר את תוצאת הכלי האחרונה — לתיקון 'עיוורון כלים' בין סבבי agent (C60).
        מבנה result: {tool, status, summary, record_id, url, input, timestamp}."""
        session = self.get_or_create(sender)
        session["last_tool_result"] = result
        session["updated_at"]       = _now_iso()
        self._sync_to_db(sender, session)

    def get_last_tool_result(self, sender: str) -> Optional[dict]:
        """מחזיר את תוצאת הכלי האחרונה, אם קיימת (C60)."""
        session = self.get(sender)
        if not session:
            return None
        return session.get("last_tool_result")

    def set_current_lead_record_id(self, sender: str, record_id: str) -> None:
        """שומר מזהה opaque של הליד על ה-Session (BUG-NEW-09)."""
        if not isinstance(record_id, str) or not record_id:
            return
        session = self.get_or_create(sender)
        session["current_lead_record_id"] = record_id
        session["updated_at"]             = _now_iso()
        self._sync_to_db(sender, session)

    def get_current_lead_record_id(self, sender: str) -> Optional[str]:
        """מחזיר את ה-record_id האמיתי של הליד הנוכחי, אם קיים (BUG-NEW-09)."""
        session = self.get(sender)
        if not session:
            return None
        return session.get("current_lead_record_id") or None

    def set_active_lead_candidate(self, sender: str, name: str, record_id: str = "") -> None:
        """שומר candidate ליד פעיל עם TTL 30 דקות (BUG-NEW-10/Section 4B)."""
        import time as _time
        session = self.get(sender)
        if session is None:
            return
        session["active_lead_candidate"] = {
            "name":      name,
            "record_id": record_id,
            "set_at":    _time.time(),
        }
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_active_lead_candidate(self, sender: str) -> Optional[dict]:
        """מחזיר candidate פעיל אם לא פג תוקפו (>1800 שניות), אחרת None.
        BUG-099c: expiry-clear כעת מסונכרן ל-DB (כמו get_pending_lead_preview
        כבר עושה) — לפני התיקון הזה, פקיעת תוקף נוקתה רק ב-RAM; אחרי restart
        ה-state הפג-תוקף היה יכול "לקום לתחייה" מה-DB כי ה-None מעולם לא נכתב."""
        import time as _time
        session = self.get(sender)
        if not session:
            return None
        cand = session.get("active_lead_candidate")
        if not cand:
            return None
        if _time.time() - cand.get("set_at", 0) > 1800:
            session["active_lead_candidate"] = None
            self._sync_to_db(sender, session)
            return None
        return cand

    def set_lead_clarification(
        self, sender: str, expected_field: str, partial_payload: dict, original_text: str,
    ) -> None:
        """שומר state של הבהרה-לפני-החלטה (BUG-099c) — קודם ליצירת candidate
        מלא, לא ActionContract. נשמר תחת אותו מפתח session כמו
        set_active_lead_candidate (אין store חדש) אבל עם צורה שונה לגמרי:
        {"state": "needs_clarification", ...} לעומת {"name", "record_id",
        "set_at"} של הבוקמארק הישן (נכתב אחרי כתיבה מוצלחת, לא נקרא היום
        בשום מקום חי — ראה BUG-106 Contract Chain). כל consumer קיים/עתידי
        של active_lead_candidate חייב לבדוק "state" במפורש לפני שהוא מניח
        משהו על הצורה. "set_at" משותף לשתי הצורות בכוונה — כך ש-TTL קיים
        (1800 שניות, get_active_lead_candidate) חל זהה על שתיהן בלי שינוי שם."""
        import time as _time
        session = self.get_or_create(sender)
        session["active_lead_candidate"] = {
            "state":           "needs_clarification",
            "expected_field":  expected_field,
            "partial_payload": partial_payload,
            "original_text":   original_text,
            "set_at":          _time.time(),
        }
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def clear_active_lead_candidate(self, sender: str) -> None:
        """מנקה active_lead_candidate במפורש (ביטול / פקודה חדשה / ActionContract
        נוצר בהצלחה) — בניגוד ל-get_active_lead_candidate() שמנקה רק אגב
        בדיקת-פקיעה. לא קיימת היום בשום מקום אחר; BUG-099c הראשון שצריך ניקוי
        יזום, לא רק תלוי-TTL."""
        session = self.get(sender)
        if not session:
            return
        session["active_lead_candidate"] = None
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def set_pending_lead_preview(
        self, sender: str, candidates: list[dict], raw_text: str,
        channel: str, domain: str,
    ) -> None:
        """שומר preview של batch (Tier 2) עם TTL 30 דקות — BUG-058 resolver.
        channel/domain נשמרים כאן כי ב-app.py section 2.55 (נקודת ה-resolve)
        ה-Router עוד לא רץ — אין resolved_route_domain זמין שם. נשמרים בזמן
        הכתיבה (_handle_clean_batch כבר מקבל את שניהם), לא מבוקשים מחדש."""
        import time as _time
        session = self.get_or_create(sender)
        session["pending_lead_preview"] = {
            "candidates": candidates,
            "raw_text":   raw_text,
            "channel":    channel,
            "domain":     domain,
            "set_at":     _time.time(),
        }
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_pending_lead_preview(self, sender: str) -> Optional[dict]:
        """מחזיר pending_lead_preview אם לא פג תוקפו (>1800 שניות), אחרת None.
        בניגוד ל-get_active_lead_candidate(): קורא ל-_sync_to_db() גם אחרי ניקוי
        expired state — preview עם לידים לא-נכתבים לא אמור להישאר רפאים ב-DB."""
        import time as _time
        session = self.get(sender)
        if not session:
            return None
        preview = session.get("pending_lead_preview")
        if not preview:
            return None
        if _time.time() - preview.get("set_at", 0) > 1800:
            session["pending_lead_preview"] = None
            self._sync_to_db(sender, session)
            return None
        return preview

    def clear_pending_lead_preview(self, sender: str) -> None:
        """מנקה pending_lead_preview אחרי אישור/ביטול/מימוש."""
        session = self.get(sender)
        if not session:
            return
        session["pending_lead_preview"] = None
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def set_lead_draft(self, sender: str, draft: dict) -> None:
        """שומר Lead Draft Card (Phase 1 follow-up) — כרטיס ליד בתהליך מילוי/
        עריכה שטרם נכתב ל-Airtable. TTL 1800 שניות, אותו דפוס בדיוק כמו
        active_lead_candidate/pending_lead_preview. `draft` הוא dict מלא
        (כולל set_at אם כבר קיים — נדרס כאן תמיד ל"עכשיו" כדי שכל עדכון
        (מילוי שדה/עריכה) ירענן את ה-TTL, לא רק היצירה הראשונית)."""
        import time as _time
        session = self.get_or_create(sender)
        draft = dict(draft)
        draft["set_at"] = _time.time()
        session["lead_draft"] = draft
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_lead_draft(self, sender: str) -> Optional[dict]:
        """מחזיר lead_draft אם לא פג תוקפו (>1800 שניות), אחרת None ומנקה."""
        import time as _time
        session = self.get(sender)
        if not session:
            return None
        draft = session.get("lead_draft")
        if not draft:
            return None
        if _time.time() - draft.get("set_at", 0) > 1800:
            session["lead_draft"] = None
            self._sync_to_db(sender, session)
            return None
        return draft

    def clear_lead_draft(self, sender: str) -> None:
        """מנקה lead_draft אחרי שמירה/ביטול."""
        session = self.get(sender)
        if not session:
            return
        session["lead_draft"] = None
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def set_commercial_completion(self, sender: str, state: dict, channel: str = "") -> None:
        """Persist S2C completion state in the canonical universal Session.

        `channel`, if given, is forwarded verbatim to get_or_create() so this
        write lands in the correct channel-scoped slot (see _ram_key()'s own
        docstring, BUG-SESSION-DUP-RAM) — required by the DIAMOND PATH nested-
        entity resume path, which persists into a parent session from inside
        a Telegram approval-callback request even when that parent completion
        started on a different channel (e.g. WhatsApp). Defaults to "" (the
        pre-existing contextvar-based behavior) for every other caller.
        """
        session = self.get_or_create(sender, channel=channel)
        session["commercial_completion"] = dict(state)
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_commercial_completion(self, sender: str, channel: str = "") -> Optional[dict]:
        """Return persisted S2C state, if a completion awaits an answer.

        See set_commercial_completion()'s docstring for why `channel` exists."""
        session = self.get(sender, channel=channel)
        if not session:
            return None
        state = session.get("commercial_completion")
        return dict(state) if isinstance(state, dict) and state else None

    def clear_commercial_completion(self, sender: str, channel: str = "") -> None:
        """Clear S2C state after terminal queue/block handling.

        See set_commercial_completion()'s docstring for why `channel` exists."""
        session = self.get(sender, channel=channel)
        if not session:
            return
        session["commercial_completion"] = None
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def set_task_recurrence_draft(self, sender: str, state: dict, channel: str = "") -> None:
        """Task recurrence (core/task_writer.py §4): persist the recurrence the
        USER asked for while the Golden Writer asks for the missing start date,
        so a date-only answer can carry it. Written only by
        core/action_gateway._save_task_recurrence_draft — never from a
        model-supplied value. Same slot pattern as set_commercial_completion."""
        session = self.get_or_create(sender, channel=channel)
        session["task_recurrence_draft"] = dict(state)
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_task_recurrence_draft(self, sender: str, channel: str = "") -> Optional[dict]:
        session = self.get(sender, channel=channel)
        if not session:
            return None
        state = session.get("task_recurrence_draft")
        return dict(state) if isinstance(state, dict) and state else None

    def set_last_prompted_contract(self, sender: str, contract_id: str, kind: str = "action_gateway") -> None:
        """BUG-115: רושם את ה-ActionContract שהצגתו-לאישור הוצגה הרגע למשתמש
        הזה, כדי שמילת אישור בודדת ("כן"/"מאשר") הבאה תיפתר מולו ישירות
        במקום ליפול ל-disambiguation גנרי לפי ספירת contracts חיים
        (route_confirmation_word()) — גם כשיש contracts ישנים ולא-קשורים
        עדיין pending. sender: אותו מפתח כמו canonical_user_id
        (route_confirmation_word() מקבל את זה, לא chat_id — נשמר עקבי בכוונה).
        TTL של 600 שניות (לא 1800 כמו pending_lead_preview) — תואם בדיוק את
        חלון "פג תוקף בעוד 10 דקות" שכבר מוצג למשתמש על ה-prompt עצמו
        (_PENDING_APPROVAL_TTL, app.py) — בוקמארק לא אמור לשרוד יותר ממה
        שנאמר למשתמש."""
        import time as _time
        session = self.get_or_create(sender)
        session["last_prompted_contract"] = {
            "contract_id": contract_id,
            "kind":        kind,
            "set_at":      _time.time(),
        }
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_last_prompted_contract(self, sender: str) -> Optional[dict]:
        """מחזיר את הבוקמארק אם לא פג תוקפו (>600 שניות), אחרת None — אותו
        דפוס ניקוי-אגב-קריאה כמו get_pending_lead_preview()."""
        import time as _time
        session = self.get(sender)
        if not session:
            return None
        bookmark = session.get("last_prompted_contract")
        if not bookmark:
            return None
        if _time.time() - bookmark.get("set_at", 0) > 600:
            session["last_prompted_contract"] = None
            self._sync_to_db(sender, session)
            return None
        return bookmark

    def clear_last_prompted_contract(self, sender: str) -> None:
        """מנקה last_prompted_contract במפורש — אחרי אישור/כשל-עמיד, או כש-
        route_confirmation_word() מגלה שהבוקמארק כבר לא מצביע על contract
        חי (נצרך/בוטל/הוחלף בדרך אחרת). לא נקרא מכל נתיב סיום אפשרי אחר
        (reject()/route_cancellation_word()/mark_context_interrupted()'s
        supersede/כפתור Telegram) — במכוון, ראה BUG-115 audit §5a: הבדיקה
        `status == "pending"` ב-get_last_prompted_contract()'s consumer כבר
        עושה בוקמארק-לא-חי לחלוטין אינרטי (לעולם לא גורם להתנהגות שגויה),
        כך שניקוי יזום בכל נתיב סיום נוסף הוא ניקיון בלבד, לא נדרש לנכונות
        — הוחלט להשאיר scope צר ולא לגעת בארבע פונקציות נוספות עבור זה."""
        session = self.get(sender)
        if not session:
            return
        session["last_prompted_contract"] = None
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def delete(self, sender: str, channel: str = "") -> None:
        """מוחק session (איפוס)."""
        sender = _normalize_sender(sender)
        key = self._ram_key(sender, channel)
        session = self._store.pop(key, None)
        if session and session.get("record_id"):
            self._delete_from_db(session["record_id"], session)

    # ── Airtable Sync (C58 — Tables.SESSIONS) ─────

    def _sync_to_db(self, sender: str, session: dict, is_new: bool = False) -> bool:
        """כותב/מעדכן session ב-Airtable Sessions (State JSON + linked fields, ראה C58)."""
        sender = _normalize_sender(sender)
        try:
            from tools.airtable_tools import airtable_add, airtable_update  # type: ignore

            state = {
                "domain":             session.get("domain", ""),
                "step":               session.get("step", 0),
                "answers":            session.get("answers", {}),
                "done":               session.get("done", False),
                "drop_off_step":      session.get("drop_off_step"),
                "score":              session.get("score", 0),
                "tier":               session.get("tier", ""),
                "last_uploaded_file": session.get("last_uploaded_file"),
                "last_tool_result":   session.get("last_tool_result"),
                "current_lead_record_id": session.get("current_lead_record_id", ""),
                "active_lead_candidate":  session.get("active_lead_candidate"),
                "last_lead_candidate_batch": session.get("last_lead_candidate_batch"),
                "pending_lead_preview":     session.get("pending_lead_preview"),
                "last_prompted_contract":   session.get("last_prompted_contract"),
                "lead_draft":               session.get("lead_draft"),
                "commercial_completion":    session.get("commercial_completion"),
                # DIAMOND REMEDIATION D1: was missing here — see _new_session()'s
                # comment on this same key for the full RAM-only-loss history.
                "deal_enrichment_offer":    session.get("deal_enrichment_offer"),
                "lead_deal_link":           session.get("lead_deal_link"),
                "task_recurrence_draft":    session.get("task_recurrence_draft"),
                "business_drafts":          session.get("business_drafts", {}),
            }
            session_channel = session.get("channel", "")
            fields = {
                SF.SENDER_ID:    sender,
                SF.CONTEXT_TYPE: session.get("context_type", "lead"),
                SF.CHANNEL:      session_channel,
                SF.STATE_JSON:   json.dumps(state, ensure_ascii=False),
                SF.UPDATED_AT:   session.get("updated_at", _now_iso()),
                SF.CREATED_AT:   session.get("created_at", _now_iso()),
                # BUG-SESSION-DUP: SessionsFields.SESSION_ID was defined in
                # the schema but never written by any code (confirmed by
                # audit, 04/09/2026) — every create/update now stamps the
                # deterministic tenant:channel:sender key onto the row, so a
                # legacy row (written before this change) is recognizable by
                # this field's absence, and heals to canonical the next time
                # anything writes to it.
                SF.SESSION_ID:   _canonical_session_key(session_channel, sender),
            }

            # קישורים אופציונליים — רק אם קיימים ב-session:
            _linked_lead = session.get("lead_record_id") or session.get("current_lead_record_id")
            if _linked_lead:
                fields[SF.LINKED_LEAD] = relation_payload(_linked_lead)
            if session.get("decision_record_id"):
                fields[SF.LINKED_DECISION] = relation_payload(session["decision_record_id"])
            last_file = session.get("last_uploaded_file") or {}
            # רק drive_file → Media Files record; inbox_file → Decision Inbox record
            # (טבלה אחרת — קישור דרך LINKED_MEDIA_FILE היה גורם ל-INVALID_RECORD_ID).
            if last_file.get("type") == "drive_file" and last_file.get("file_id"):
                fields[SF.LINKED_MEDIA_FILE] = relation_payload(last_file["file_id"])

            if session.get("record_id"):
                result = airtable_update(Tables.SESSIONS, session["record_id"], fields)
                return bool(result.get("ok"))

            # BUG-NEW-12: record_id ריק ≠ "session חדש" — _load_from_db אולי פספס.
            # בדיקה חיה לפני כל POST. אם נמצאה רשומה → תמיד PATCH, אפס POST.
            # BUG-SESSION-DUP: channel-scoped — a same-sender row on another
            # channel must never be found/reused/patched here (see
            # _canonical_session_key()).
            existing_id, found_count, reason = self._find_best_session_in_db(
                sender, channel=session_channel,
            )
            if existing_id:
                session["record_id"] = existing_id
                result = airtable_update(Tables.SESSIONS, existing_id, fields)
                logger.info(
                    "[SessionStore] lookup sender=%s found_count=%d selected=%s action=patch_existing",
                    sender, found_count, existing_id,
                )
                return bool(result.get("ok"))

            # A lookup failure is not proof that a record does not exist.
            # POST is allowed only after a successful zero-record lookup.
            if found_count != 0 or reason != "no_records":
                logger.error(
                    "[SessionStore] lookup sender=%s found_count=%d selected=None action=abort_create reason=%s",
                    sender, found_count, reason,
                )
                return False

            result = airtable_add(Tables.SESSIONS, fields)
            if result.get("ok"):
                session["record_id"] = result.get("external_id", "")
                logger.info(
                    "[SessionStore] sync sender=%s found_count=0 action=create_new new_id=%s",
                    sender, session["record_id"],
                )
                return True
            return False

        except ImportError:
            return False  # dev — אין Airtable
        except Exception as e:
            logger.error(f"[SessionStore] sync error for {sender}: {e}")
            return False

    @staticmethod
    def _validated_records(sender: str, raw_records: object) -> Optional[list[dict]]:
        """Validate a structured lookup without silently dropping rows."""
        if not isinstance(raw_records, list):
            logger.error(
                "SESSION_LOOKUP_CONTRACT_MISMATCH sender=%s raw_count=unknown parsed_count=0",
                sender,
            )
            return None

        parsed = [
            record for record in raw_records
            if isinstance(record, dict)
            and isinstance(provider_record_id(record), str)
            and isinstance(record_fields(record), dict)
        ]
        if len(parsed) != len(raw_records):
            logger.error(
                "SESSION_LOOKUP_CONTRACT_MISMATCH sender=%s raw_count=%d parsed_count=%d",
                sender, len(raw_records), len(parsed),
            )
            return None
        return parsed

    @staticmethod
    def _lookup_formula(sender: str, channel: str = "") -> Query:
        """BUG-SESSION-DUP: channel-scoped when known — a same-sender row on
        another channel must never match. Falls back to the original
        Sender-ID-only formula when `channel` isn't supplied, exactly
        preserving lookup behavior for legacy callers/records that predate
        this fix (see _canonical_session_key()'s docstring)."""
        # AIRTABLE-EXIT stage 5: a Query, not a formula string, so the same
        # lookup also runs on Neon (NEON_TABLES); for Airtable it renders to
        # exactly the formula this returned before (values escaped there).
        if channel:
            return all_of(equals(SF.SENDER_ID, sender), equals(SF.CHANNEL, str(channel)))
        return equals(SF.SENDER_ID, sender)

    @staticmethod
    def _log_duplicate_detected(sender: str, records: list[dict]) -> None:
        """BUG-SESSION-DUP: a distinct, greppable signal for "more than one
        row matched" — separate from the plain info/warning logs below so
        an operator or future alerting job can find every occurrence
        (`SESSION_DUPLICATE_DETECTED`) without parsing free text, and can
        tell a same-channel legacy cluster apart from a genuine
        cross-channel collision (`cross_channel=True`), which is the more
        serious case _canonical_session_key() exists to prevent going
        forward. This only logs — it does not delete or modify anything;
        the one-time cleanup of a specific sender's stale rows is a
        separate, explicit, human-confirmed operation."""
        channels = {record_fields(r).get(SF.CHANNEL, "") for r in records}
        logger.warning(
            "[SessionStore] SESSION_DUPLICATE_DETECTED sender=%s count=%d "
            "cross_channel=%s channels=%s",
            sender, len(records), len(channels) > 1, sorted(channels),
        )

    def _find_best_session_in_db(
        self, sender: str, channel: str = "",
    ) -> tuple[Optional[str], int, str]:
        """Select an existing Session from the structured Airtable response."""
        sender = _normalize_sender(sender)
        try:
            from tools.airtable_tools import airtable_get_records  # type: ignore

            raw_records = airtable_get_records(
                Tables.SESSIONS, self._lookup_formula(sender, channel)
            )
            records = self._validated_records(sender, raw_records)
            if records is None:
                raw_count = len(raw_records) if isinstance(raw_records, list) else -1
                return None, raw_count, "contract_mismatch"
            if not records:
                logger.info(
                    "[SessionStore] lookup sender=%s found_count=0 selected=None action=create_new reason=no_records",
                    sender,
                )
                return None, 0, "no_records"
            if len(records) > 1:
                self._log_duplicate_detected(sender, records)

            selected = provider_record_id(_select_canonical_session_record(records), required=True)
            return selected, len(records), "patch_existing"
        except Exception as exc:
            logger.warning("[SessionStore] live dedup check failed for %s: %s", sender, exc)
            return None, -1, f"error: {exc}"

    def _find_record_id_in_db(self, sender: str) -> Optional[str]:
        """Legacy wrapper — מחזיר record_id בלבד (ראה _find_best_session_in_db)."""
        record_id, _, _ = self._find_best_session_in_db(sender)
        return record_id

    def _load_from_db(self, sender: str, channel: str = "") -> Optional[dict]:
        """Restore one Session from the structured Airtable response.

        BUG-SESSION-DUP-RAM: channel-scoped when known, same as
        _find_best_session_in_db() — without this, a cold RAM cache (first
        touch, or after a restart) restoring via get() would fall back to
        _select_canonical_session_record()'s Sender-ID-only "most recently
        updated wins" rule, which can select the WRONG channel's row for a
        sender-id shared cross-channel. `channel=""` (unknown) preserves the
        original Sender-ID-only lookup for legacy/unscoped callers."""
        sender = _normalize_sender(sender)
        try:
            from tools.airtable_tools import airtable_get_records  # type: ignore

            raw_records = airtable_get_records(
                Tables.SESSIONS, self._lookup_formula(sender, channel)
            )
            records = self._validated_records(sender, raw_records)
            if records is None or not records:
                return None

            record = _select_canonical_session_record(records)
            record_id = provider_record_id(record, required=True)
            if len(records) > 1:
                self._log_duplicate_detected(sender, records)
                logger.warning(
                    "[SessionStore] load sender=%s found_count=%d -- using canonical (most recently updated): %s",
                    sender, len(records), record_id,
                )

            fields = record_fields(record)
            state_raw = fields.get(SF.STATE_JSON, {})
            if isinstance(state_raw, str):
                try:
                    state = json.loads(state_raw)
                except json.JSONDecodeError:
                    state = {}
            else:
                state = state_raw if isinstance(state_raw, dict) else {}

            session = _new_session(
                domain=state.get("domain") or "real_estate",
                channel=str(fields.get(SF.CHANNEL) or "whatsapp").strip(),
            )
            session["context_type"] = str(
                fields.get(SF.CONTEXT_TYPE) or "lead"
            ).strip()
            for key, default in (
                ("step", 0),
                ("answers", {}),
                ("done", False),
                ("drop_off_step", None),
                ("score", 0),
                ("tier", ""),
                ("last_uploaded_file", None),
                ("last_tool_result", None),
                ("current_lead_record_id", ""),
                ("active_lead_candidate", None),
                ("last_lead_candidate_batch", None),
                ("pending_lead_preview", None),
                ("last_prompted_contract", None),
                ("lead_draft", None),
                ("commercial_completion", None),
                # DIAMOND REMEDIATION D1: was missing here — see _new_session()'s
                # comment on this same key for the full RAM-only-loss history.
                ("deal_enrichment_offer", None),
                ("lead_deal_link", None),
                ("task_recurrence_draft", None),
                ("business_drafts", {}),
            ):
                session[key] = state.get(key, default)
            session["record_id"] = record_id
            return session
        except Exception as exc:
            logger.warning("[SessionStore] load from DB failed for %s: %s", sender, exc)
            return None

    def _delete_from_db(self, record_id: str, session: Optional[dict] = None) -> None:
        """מסמן session כ-done+deleted ב-State JSON (אין שדות done/deleted נפרדים ב-Sessions)."""
        try:
            from tools.airtable_tools import airtable_update  # type: ignore
            session = session or {}
            state = {
                "domain":             session.get("domain", ""),
                "step":               session.get("step", 0),
                "answers":            session.get("answers", {}),
                "done":               True,
                "deleted":            True,
                "drop_off_step":      session.get("drop_off_step"),
                "score":              session.get("score", 0),
                "tier":               session.get("tier", ""),
                "last_uploaded_file": session.get("last_uploaded_file"),
                "last_tool_result":   session.get("last_tool_result"),
            }
            result = airtable_update(Tables.SESSIONS, record_id, {SF.STATE_JSON: json.dumps(state, ensure_ascii=False)})
            if not result.get("ok"):
                logger.warning("[SessionStore] _delete_from_db not ok for record_id=%s: %s", record_id, result.get("user_message", result))
        except Exception:
            pass

    # ── Utils ─────────────────────────────────────

    def _evict_if_needed(self) -> None:
        while len(self._store) > self._maxsize:
            evicted_key, evicted = self._store.popitem(last=False)
            # אם לא הסתיים — סמן כdrop-off לפני פינוי
            if not evicted.get("done"):
                evicted["drop_off_step"] = evicted.get("step", 0)
                # BUG-SESSION-DUP-RAM: evicted_key may be the composite RAM
                # key (tenant:channel:sender) — _sync_to_db() writes its
                # `sender` argument verbatim into SF.SENDER_ID, so it must
                # be given the raw sender back, not the composite key.
                evicted_sender = self._strip_ram_key(evicted_key, evicted.get("channel", ""))
                self._sync_to_db(evicted_sender, evicted)

    def get_all_active(self) -> list[tuple[str, dict]]:
        """כל הsessions הפעילים ב-RAM. Returns the raw sender (not the
        internal composite RAM key) for each — see _strip_ram_key()."""
        return [
            (self._strip_ram_key(k, v.get("channel", "")), v)
            for k, v in self._store.items()
            if not v.get("done")
        ]

    def set_deal_enrichment_offer(self, sender: str, state: dict, channel: str = "") -> None:
        """Persist a post-creation Deal enrichment offer/loop
        (BUG-DIAMOND-OPTIONAL-ENRICHMENT-GATES-CREATION) in its own
        top-level key — deliberately separate from "commercial_completion"
        (a real CompletionSession's serialized frames), so this never
        risks being misread by the S2C restore()/answer_human() path that
        key feeds, and vice versa. Same channel-scoped slot mechanics as
        set_commercial_completion() — see its docstring."""
        session = self.get_or_create(sender, channel=channel)
        session["deal_enrichment_offer"] = dict(state)
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_deal_enrichment_offer(self, sender: str, channel: str = "") -> Optional[dict]:
        """Return a parked Deal enrichment offer/loop, if one awaits an answer."""
        session = self.get(sender, channel=channel)
        if not session:
            return None
        state = session.get("deal_enrichment_offer")
        return dict(state) if isinstance(state, dict) and state else None

    def clear_deal_enrichment_offer(self, sender: str, channel: str = "") -> None:
        """Clear a Deal enrichment offer/loop after it ends (declined,
        completed, or abandoned) — never touches "commercial_completion"."""
        session = self.get(sender, channel=channel)
        if not session:
            return
        session["deal_enrichment_offer"] = None
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def set_last_commercial_create(self, sender: str, entity: str, record_id: str, channel: str = "") -> None:
        """Phase 4C — stamp "the record we just created" for `entity`
        (deal/payment_term/payment) in this chat's session, so a follow-up
        deterministic UPDATE referencing "שיצרנו עכשיו"/"האחרון" can resolve
        it without a name search or Agent involvement. Own top-level key
        (`last_commercial_create`), keyed by entity, deliberately separate
        from `deal_enrichment_offer`/`commercial_completion` — same
        separation reasoning as set_deal_enrichment_offer()'s own docstring.
        Never raises — a failure to persist only means a later "שיצרנו עכשיו"
        reference falls to CLARIFY instead of resolving, never that the
        CREATE write itself is affected (this always runs strictly after
        the create already succeeded)."""
        try:
            session = self.get_or_create(sender, channel=channel)
            markers = session.get("last_commercial_create")
            if not isinstance(markers, dict):
                markers = {}
            markers[entity] = {"record_id": record_id, "created_at": _now_iso()}
            session["last_commercial_create"] = markers
            session["updated_at"] = _now_iso()
            self._sync_to_db(sender, session)
        except Exception:
            logger.warning(
                "[SessionStore] failed to stamp last_commercial_create entity=%s record=%s",
                entity, record_id, exc_info=True,
            )

    def get_last_commercial_create(self, sender: str, entity: str, channel: str = "") -> Optional[dict]:
        """Return {"record_id": ..., "age_seconds": ...} for the most
        recently created `entity` record in this chat's session, or None.
        `age_seconds` is computed here (not stored) so a stale marker from a
        much earlier session is never mistaken for "just now" purely because
        it's still the most recent entry on record."""
        session = self.get(sender, channel=channel)
        if not session:
            return None
        markers = session.get("last_commercial_create")
        if not isinstance(markers, dict):
            return None
        marker = markers.get(entity)
        if not isinstance(marker, dict) or not marker.get("record_id"):
            return None
        age_seconds = None
        created_at = marker.get("created_at")
        if isinstance(created_at, str) and created_at:
            try:
                created_dt = datetime.fromisoformat(created_at)
                age_seconds = (datetime.now(tz=timezone.utc) - created_dt).total_seconds()
            except ValueError:
                age_seconds = None
        return {"record_id": marker["record_id"], "age_seconds": age_seconds}

    def set_lead_deal_link(self, sender: str, state: dict, channel: str = "") -> None:
        """Persist /תקדםליד's guided-flow state (LEAD-DEAL-ASSOCIATION Model
        B) — {"step": "awaiting_lead"|"awaiting_deal", ...}. Own top-level
        key, same pattern as set_deal_enrichment_offer() above — never
        confused with "commercial_completion"'s S2C frames. TTL-checked on
        read (1800s, same as lead_draft/pending_lead_preview) so an
        abandoned guided flow doesn't linger forever."""
        import time as _time
        session = self.get_or_create(sender, channel=channel)
        state = dict(state)
        state["set_at"] = _time.time()
        session["lead_deal_link"] = state
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def get_lead_deal_link(self, sender: str, channel: str = "") -> Optional[dict]:
        """Return the pending /תקדםליד guided-flow state if one awaits an
        answer and hasn't expired (>1800s), else None (and clears an
        expired one, same pattern as get_lead_draft())."""
        import time as _time
        session = self.get(sender, channel=channel)
        if not session:
            return None
        state = session.get("lead_deal_link")
        if not state:
            return None
        if _time.time() - state.get("set_at", 0) > 1800:
            session["lead_deal_link"] = None
            self._sync_to_db(sender, session)
            return None
        return dict(state)

    def clear_lead_deal_link(self, sender: str, channel: str = "") -> None:
        """Clear /תקדםליד's guided-flow state after it ends (completed,
        cancelled, or superseded by a fresh command)."""
        session = self.get(sender, channel=channel)
        if not session:
            return
        session["lead_deal_link"] = None
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    # ── BusinessDraft persistence (BUSINESSDRAFT PHASE 2) ──────────
    #
    # One canonical namespace ("business_drafts": {entity_type: serialized})
    # inside the same universal Session row — no new Airtable table, no new
    # session key per entity kind. Frozen v1 cardinality (owner decision,
    # docs/architecture/BUSINESSDRAFT_UX_CONTRACT_FREEZE_20260922.md): one
    # draft per tenant+channel+sender+entity_type. `channel`/`sender` scoping
    # is already enforced by which session row this reads/writes (same
    # mechanism every other set_X/get_X method above relies on); tenant_id/
    # actor_user_id/source_channel are re-checked against the stored draft's
    # own binding on every load (see load_business_draft) so a draft is
    # never resolvable by draft_id/entity_type alone.

    def _business_draft_raw(self, sender: str, entity_type: str, channel: str = "") -> Optional[dict]:
        session = self.get(sender, channel=channel)
        if not session:
            return None
        drafts = session.get("business_drafts")
        raw = drafts.get(entity_type) if isinstance(drafts, dict) else None
        return raw if isinstance(raw, dict) else None

    def _write_business_draft_slot(self, sender: str, entity_type: str, data: dict, channel: str = "") -> None:
        session = self.get_or_create(sender, channel=channel)
        drafts = dict(session.get("business_drafts") or {})
        drafts[entity_type] = data
        session["business_drafts"] = drafts
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def save_business_draft(
        self, sender: str, draft: BusinessDraft, *, expected_version: int, channel: str = "",
        contracts=None,
    ) -> BusinessDraft:
        """Compare-and-swap save. `expected_version` is the `idempotency_key`
        the caller loaded before mutating — required requirement 6's
        "load N -> mutate -> save only if stored version still N -> N+1".
        The persistence layer, not the in-memory draft object, is
        authoritative for the stored version: it always stamps
        `expected_version + 1` onto what gets written, regardless of
        whatever `draft.idempotency_key` happens to carry in (Phase 1's own
        mutation methods bump it inconsistently — field edits do, plain
        lifecycle transitions like begin_edit()/cancel() don't; decoupling
        here keeps CAS correctness independent of that Phase-1 detail
        without touching core/business_draft.py).

        Raises DraftConflictError on a stale `expected_version` and
        DraftIdentityMismatchError if `draft`'s own tenant/actor/channel
        binding doesn't match an existing stored row for this slot.
        """
        sender = _normalize_sender(sender)
        entity_type = draft.entity_type
        existing_raw = self._business_draft_raw(sender, entity_type, channel)
        existing_version = int(existing_raw["idempotency_key"]) if existing_raw else 0
        if existing_version != expected_version:
            raise DraftConflictError(
                f"business draft conflict: entity_type={entity_type!r} "
                f"expected_version={expected_version} actual_version={existing_version}"
            )
        if existing_raw is not None and (
            existing_raw.get("tenant_id") != draft.tenant_id
            or existing_raw.get("actor_user_id") != draft.actor_user_id
            or existing_raw.get("source_channel") != draft.source_channel
        ):
            raise DraftIdentityMismatchError(f"business draft binding mismatch: entity_type={entity_type!r}")

        data = serialize_business_draft(draft)
        data["idempotency_key"] = existing_version + 1
        self._write_business_draft_slot(sender, entity_type, data, channel)
        # `contracts`: an entity family outside commercial ENTITY_CONTRACTS (e.g. FCC) passes
        # its own live registry; None keeps the commercial default.
        return deserialize_business_draft(data, contracts=contracts)

    def create_business_draft(self, sender: str, draft: BusinessDraft, *, channel: str = "", contracts=None) -> BusinessDraft:
        """First save for a fresh draft (from `core.business_draft.create_draft()`).

        A second CREATE for the same entity_type silently replaces the first
        — matching this store's existing lead_draft/pending_lead_preview
        precedent (frozen v1: "one slot per draft kind", not last-write-wins
        being a bug). The one guard: never replace a CONFIRMED draft, which
        may still be mid-handoff to an ActionContract (Phase 3) — that one
        case returns DRAFT_CONFLICT instead of silently discarding it.
        """
        entity_type = draft.entity_type
        existing_raw = self._business_draft_raw(sender, entity_type, channel)
        if existing_raw is not None and existing_raw.get("lifecycle_state") == DraftState.CONFIRMED.value:
            raise DraftConflictError(
                f"a CONFIRMED {entity_type} draft is still pending execution -- cannot start a new one"
            )
        expected_version = int(existing_raw["idempotency_key"]) if existing_raw else 0
        return self.save_business_draft(
            sender, draft, expected_version=expected_version, channel=channel, contracts=contracts,
        )

    def load_business_draft(
        self, sender: str, entity_type: str, *,
        tenant_id: str, actor_user_id: str, source_channel: str, channel: str = "", contracts=None,
    ) -> Optional[BusinessDraft]:
        """Returns None only when no draft exists for this slot (or the
        stored payload is corrupt -- fails closed, logged). Raises
        DraftIdentityMismatchError -- never returns None -- when a draft
        exists but its binding doesn't match the caller's identity, per
        requirement 4: "No draft access by draft_id alone."

        Lazy TTL cleanup: an expired-but-still-mutable draft is flipped to
        EXPIRED and persisted here, then returned in that state (not None)
        so the caller can render "your draft expired" rather than seeing
        this look identical to "never existed". Terminal drafts (CONFIRMED/
        CANCELLED/FAILED/already EXPIRED) are returned unchanged regardless
        of TTL -- expiry never resurrects or reprocesses a terminal draft.
        """
        sender = _normalize_sender(sender)
        raw = self._business_draft_raw(sender, entity_type, channel)
        if raw is None:
            return None
        try:
            draft = deserialize_business_draft(raw, contracts=contracts)
        except BusinessDraftError as exc:
            logger.error(
                "[SessionStore] malformed business draft sender=%s entity_type=%s: %s", sender, entity_type, exc,
            )
            return None

        if (
            draft.tenant_id != tenant_id
            or draft.actor_user_id != actor_user_id
            or draft.source_channel != source_channel
        ):
            raise DraftIdentityMismatchError(f"business draft binding mismatch: entity_type={entity_type!r}")

        _TERMINAL = (DraftState.CONFIRMED, DraftState.CANCELLED, DraftState.FAILED, DraftState.EXPIRED)
        if draft.lifecycle_state not in _TERMINAL and draft.is_expired():
            expired = draft.expire()
            self._write_business_draft_slot(sender, entity_type, serialize_business_draft(expired), channel)
            return expired
        return draft

    def delete_business_draft(self, sender: str, entity_type: str, *, channel: str = "") -> None:
        sender = _normalize_sender(sender)
        session = self.get(sender, channel=channel)
        if not session:
            return
        drafts = dict(session.get("business_drafts") or {})
        if entity_type not in drafts:
            return
        drafts.pop(entity_type, None)
        session["business_drafts"] = drafts
        session["updated_at"] = _now_iso()
        self._sync_to_db(sender, session)

    def list_business_drafts_for_session(self, sender: str, *, channel: str = "") -> dict[str, BusinessDraft]:
        """Every draft (any entity_type, any lifecycle state) in this one
        session row -- no cross-session/cross-sender listing exists or is
        intended (see the module docstring above)."""
        sender = _normalize_sender(sender)
        session = self.get(sender, channel=channel)
        drafts = session.get("business_drafts") if session else None
        if not isinstance(drafts, dict):
            return {}
        result: dict[str, BusinessDraft] = {}
        for entity_type, raw in drafts.items():
            if not isinstance(raw, dict):
                continue
            try:
                result[entity_type] = deserialize_business_draft(raw)
            except BusinessDraftError as exc:
                logger.error(
                    "[SessionStore] malformed business draft in list sender=%s entity_type=%s: %s",
                    sender, entity_type, exc,
                )
        return result


# ── Singleton ─────────────────────────────────────
lead_sessions = PersistentSessionStore()


# ══════════════════════════════════════════════════
# Self-tests
# ══════════════════════════════════════════════════

def _run_tests() -> bool:
    import sys, types
    passed = failed = 0

    def chk(desc, cond):
        nonlocal passed, failed
        if cond: print(f"✅ {desc}"); passed += 1
        else:    print(f"❌ {desc}"); failed += 1

    # mock tools.airtable_tools — must match the real import path
    # (`from tools.airtable_tools import ...`), not the bare module name.
    tools_pkg = types.ModuleType("tools")
    at = types.ModuleType("tools.airtable_tools")
    saves = []
    at.airtable_add    = lambda t, f: (saves.append(f), {"ok": True, "external_id": "rec001"})[1]
    at.airtable_update = lambda t, r, f: (saves.append(f), {"ok": True, "external_id": r})[1]
    at.airtable_get    = lambda t, formula: "אין רשומות"
    at.airtable_get_records = lambda t, formula: []
    tools_pkg.airtable_tools = at
    sys.modules["tools"] = tools_pkg
    sys.modules["tools.airtable_tools"] = at

    store = PersistentSessionStore(maxsize=5)

    # BUG-SESSION-DUP-RAM: simulate what app.py's real entry points do
    # (set_request_channel() at the top of each request/turn) — every
    # sender exercised below except the explicit telegram/email probes is a
    # whatsapp one, matching how the rest of this suite always has been.
    set_request_channel("whatsapp")

    # ── get_or_create ─────────────────────────────
    s1 = store.get_or_create("w:001", "real_estate", "whatsapp")
    chk("session created",           isinstance(s1, dict))
    chk("channel saved",             s1["channel"] == "whatsapp")
    chk("domain saved",              s1["domain"] == "real_estate")
    chk("step = 0",                  s1["step"] == 0)
    chk("airtable_add called",       len(saves) >= 1)

    # ── same session on 2nd call ──────────────────
    s1b = store.get_or_create("w:001", "real_estate", "whatsapp")
    chk("same session returned",     s1b is s1)

    # ── update_step ───────────────────────────────
    saves.clear()
    store.update_step("w:001", step=1, field_name="domain", answer="נדל\"ן")
    chk("answer saved",              s1["answers"].get("domain") == "נדל\"ן")
    chk("step updated to 1",         s1["step"] == 1)
    chk("updated_at refreshed",      s1["updated_at"] >= s1["created_at"])
    chk("drop_off_step = 1",         s1["drop_off_step"] == 1)
    chk("airtable sync called",      len(saves) >= 1)

    # ── mark_done ─────────────────────────────────
    store.mark_done("w:001", score=75, tier="HOT")
    chk("done = True",               s1["done"] is True)
    chk("drop_off_step = None",      s1["drop_off_step"] is None)
    chk("score saved",               s1.get("score") == 75)
    chk("tier saved",                s1.get("tier") == "HOT")

    # ── channel consistency ───────────────────────
    s2 = store.get_or_create("t:111", "import", "telegram")
    chk("telegram channel",          s2["channel"] == "telegram")
    s3 = store.get_or_create("e:abc@test.com", "general", "email")
    chk("email channel",             s3["channel"] == "email")

    # ── delete ────────────────────────────────────
    store.get_or_create("w:del", "real_estate", "whatsapp")
    store.delete("w:del", channel="whatsapp")
    chk("deleted from store",        store.get("w:del", channel="whatsapp") is None)

    # ── LRU eviction ─────────────────────────────
    store2 = PersistentSessionStore(maxsize=3)
    for i in range(4):
        store2.get_or_create(f"w:{i}", "real_estate", "whatsapp")
    chk("newest still there",
        store2._ram_key("w:3", "whatsapp") in store2._store)

    # ── get_all_active ────────────────────────────
    active = store.get_all_active()
    chk("active list excludes done", all(not v.get("done") for _, v in active))

    # ── C58: context_type default ─────────────────
    chk("context_type defaults to 'lead'", s1["context_type"] == "lead")

    # ── C58: _sync_to_db State JSON structure (no info loss) ──
    saves.clear()
    store.mark_done("w:001", score=80, tier="HOT")
    last_fields = saves[-1]
    chk("sync: Context Type field present",  last_fields.get(SF.CONTEXT_TYPE) == "lead")
    synced_state = json.loads(last_fields[SF.STATE_JSON])
    chk("sync: State JSON carries score",            synced_state.get("score") == 80)
    chk("sync: State JSON carries last_uploaded_file key", "last_uploaded_file" in synced_state)

    # ── C58: drive_file vs inbox_file → LINKED_MEDIA_FILE gating ──
    saves.clear()
    store.set_last_file(
        "w:001",
        FileUploadResult(type="drive_file", url="https://x/y", file_id="recMEDIA1",
                          original_filename="a.pdf", timestamp=_now_iso()),
    )
    chk("drive_file: LINKED_MEDIA_FILE set", saves[-1].get(SF.LINKED_MEDIA_FILE) == ["recMEDIA1"])

    saves.clear()
    store.set_last_file(
        "w:001",
        FileUploadResult(type="inbox_file", url="", file_id="recINBOX1",
                          original_filename="b.pdf", timestamp=_now_iso()),
    )
    chk("inbox_file: LINKED_MEDIA_FILE NOT set", SF.LINKED_MEDIA_FILE not in saves[-1])

    # ── C58: _load_from_db round-trip (realistic airtable_get format) ──
    fabricated_state = {
        "domain": "real_estate", "step": 3,
        "answers": {"city": "ירושלים", "budget": {"min": 1, "max": 2}},
        "done": False, "drop_off_step": 3, "score": 55, "tier": "WARM",
        "last_uploaded_file": {"type": "drive_file", "file_id": "recMEDIA9"},
    }
    fabricated_raw = (
        f"📊 Sessions — 1 רשומות:\n"
        f"• [recRESTORE1] {SF.SENDER_ID}: w:restore | {SF.CONTEXT_TYPE}: lead | "
        f"{SF.CHANNEL}: telegram | {SF.STATE_JSON}: {json.dumps(fabricated_state, ensure_ascii=False)} | "
        f"{SF.UPDATED_AT}: 2026-01-01T00:00:00+00:00 | {SF.CREATED_AT}: 2026-01-01T00:00:00+00:00\n"
    )
    at.airtable_get = lambda t, formula: fabricated_raw
    at.airtable_get_records = lambda t, formula: [{
        "id": "recRESTORE1",
        "fields": {
            SF.SENDER_ID: "w:restore",
            SF.CONTEXT_TYPE: "lead",
            SF.CHANNEL: "telegram",
            SF.STATE_JSON: json.dumps(fabricated_state, ensure_ascii=False),
        },
    }]
    restored = store.get("w:restore")
    chk("restore: session found",            restored is not None)
    chk("restore: record_id parsed",          restored.get("record_id") == "recRESTORE1")
    chk("restore: channel parsed",            restored.get("channel") == "telegram")
    chk("restore: context_type parsed",       restored.get("context_type") == "lead")
    chk("restore: nested answers preserved",  restored.get("answers", {}).get("budget") == {"min": 1, "max": 2})
    chk("restore: score/tier preserved",      restored.get("score") == 55 and restored.get("tier") == "WARM")
    chk("restore: last_uploaded_file preserved", restored.get("last_uploaded_file", {}).get("file_id") == "recMEDIA9")
    at.airtable_get = lambda t, formula: "אין רשומות"
    at.airtable_get_records = lambda t, formula: []

    # ── lead_draft: set → persist → reload → same value ──
    saves.clear()
    store.set_lead_draft("w:001", {"city": "תל אביב", "budget": 500000})
    chk("lead_draft saved in RAM",
        store.get("w:001").get("lead_draft", {}).get("city") == "תל אביב")
    chk("sync includes lead_draft",
        json.loads(saves[-1][SF.STATE_JSON]).get("lead_draft", {}).get("budget") == 500000)

    draft_state = json.loads(saves[-1][SF.STATE_JSON])
    at.airtable_get_records = lambda t, formula: [{
        "id": "recDRAFT1",
        "fields": {
            SF.SENDER_ID: "w:draft-restore",
            SF.CONTEXT_TYPE: "lead",
            SF.CHANNEL: "whatsapp",
            SF.STATE_JSON: json.dumps(draft_state, ensure_ascii=False),
        },
    }]
    restored_draft = store.get("w:draft-restore")
    chk("lead_draft: restored after reload",
        restored_draft is not None
        and restored_draft.get("lead_draft", {}).get("city") == "תל אביב"
        and restored_draft.get("lead_draft", {}).get("budget") == 500000)

    # ── lead_draft: legacy record with field absent stays safe (None, no KeyError) ──
    at.airtable_get_records = lambda t, formula: [{
        "id": "recLEGACY1",
        "fields": {
            SF.SENDER_ID: "w:legacy",
            SF.CONTEXT_TYPE: "lead",
            SF.CHANNEL: "whatsapp",
            SF.STATE_JSON: json.dumps(
                {"domain": "real_estate", "step": 1, "answers": {}, "done": False},
                ensure_ascii=False,
            ),
        },
    }]
    restored_legacy = store.get("w:legacy")
    chk("lead_draft: legacy record (field absent) restores as None",
        restored_legacy is not None and restored_legacy.get("lead_draft") is None)
    chk("get_lead_draft: legacy session with no draft → None, no crash",
        store.get_lead_draft("w:legacy") is None)

    at.airtable_get = lambda t, formula: "אין רשומות"
    at.airtable_get_records = lambda t, formula: []

    # ── C60: set_last_tool_result / get_last_tool_result ──
    saves.clear()
    store.set_last_tool_result("w:001", {
        "tool": "save_to_decision_inbox", "status": "success",
        "summary": "נשמר ב-Decision Inbox", "record_id": "rec123",
        "url": "", "input": "forward מעורך דין", "timestamp": _now_iso(),
    })
    chk("last_tool_result saved in RAM",
        store.get("w:001").get("last_tool_result", {}).get("tool") == "save_to_decision_inbox")
    chk("get_last_tool_result returns it",
        store.get_last_tool_result("w:001").get("record_id") == "rec123")
    chk("sync includes last_tool_result",
        json.loads(saves[-1][SF.STATE_JSON]).get("last_tool_result", {}).get("status") == "success")

    chk("get_last_tool_result: no session → None",
        store.get_last_tool_result("w:never-existed") is None)

    # ── BUG-NEW-09: current_lead_record_id persistence ──
    saves.clear()
    at.airtable_get = lambda t, formula: "אין רשומות"
    store.set_current_lead_record_id("w:001", "recLEAD123")
    chk("current_lead_record_id saved in RAM",
        store.get("w:001").get("current_lead_record_id") == "recLEAD123")
    chk("get_current_lead_record_id returns it",
        store.get_current_lead_record_id("w:001") == "recLEAD123")
    chk("sync includes current_lead_record_id",
        json.loads(saves[-1][SF.STATE_JSON]).get("current_lead_record_id") == "recLEAD123")
    store.set_current_lead_record_id("w:001", "provider-lead-opaque")
    chk("opaque provider id accepted",
        store.get_current_lead_record_id("w:001") == "provider-lead-opaque")

    # ── BUG-NEW-12: N existing Sessions rows for same sender → exactly one PATCH, zero POST ──
    store3 = PersistentSessionStore(maxsize=5)
    add_calls = []
    update_calls = []
    at.airtable_add    = lambda t, f: (add_calls.append(f), {"ok": True, "external_id": "recNEW999"})[1]
    at.airtable_update = lambda t, r, f: (update_calls.append((r, f)), {"ok": True, "external_id": r})[1]

    # 14 duplicate records for same sender — common production failure mode
    dup14_raw = (
        "📊 Sessions — 14 רשומות:\n"
        + "".join(f"• [recDUP{i}] Sender ID: w:dup | ...\n" for i in range(1, 15))
    )
    at.airtable_get = lambda t, formula: dup14_raw
    at.airtable_get_records = lambda t, formula: [
        {"id": f"recDUP{i}", "fields": {SF.SENDER_ID: "w:dup"}}
        for i in range(1, 15)
    ]

    session_dup = _new_session("real_estate", "whatsapp")  # record_id == "" (parse miss)
    store3._store["w:dup"] = session_dup
    store3._sync_to_db("w:dup", session_dup)
    chk("dedup: 14 records → PATCH on first (most recent), no POST",
        len(update_calls) == 1 and update_calls[0][0] == "recDUP1")
    chk("dedup: zero POST even with 14 existing records",
        len(add_calls) == 0)
    chk("dedup: session record_id healed to first found",
        session_dup.get("record_id") == "recDUP1")

    # _find_best_session_in_db must count all 14 and report correctly
    best_id, found_count, reason = store3._find_best_session_in_db("w:dup")
    chk("_find_best: found_count=14", found_count == 14)
    chk("_find_best: selected=recDUP1", best_id == "recDUP1")
    chk("_find_best: action=patch_existing", reason == "patch_existing")

    # no records → create_new
    at.airtable_get = lambda t, formula: "אין רשומות"
    at.airtable_get_records = lambda t, formula: []
    best_id2, found_count2, reason2 = store3._find_best_session_in_db("w:ghost")
    chk("_find_best: no records → found_count=0", found_count2 == 0)
    chk("_find_best: no records → action=create_new", reason2 == "no_records")

    at.airtable_get = lambda t, formula: "אין רשומות"

    print(f"\n{'='*40}")
    print(f"SessionStore Tests: {passed} passed, {failed} failed")
    return failed == 0


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING)
    ok = _run_tests()
    exit(0 if ok else 1)
