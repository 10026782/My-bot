# app.py — The Boss Bot v3.0
# Architecture: Identity → Router → Context → Agent
#
# כל בקשה עוברת:
#   resolve_identity → route_request → build_context → run_agent

import os
import re
import time
import uuid
import hmac
import hashlib
import logging
import threading
import unicodedata
from flask import Flask, request, Response, abort, jsonify

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

from startup_validator import validate_startup, format_startup_message
validate_startup()

# Step 5 — gateway alias consistency check (WARN only, does not block startup)
try:
    from tools.airtable_gateway import check_alias_consistency as _gw_check
    _gw_mismatches = _gw_check()
    if _gw_mismatches:
        import os as _os
        _owner = _os.environ.get("ELIYAHU_CHAT_ID", "")
        _token = _os.environ.get("TELEGRAM_TOKEN", "")
        if _owner and _token:
            import httpx as _httpx
            _httpx.post(
                f"https://api.telegram.org/bot{_token}/sendMessage",
                json={"chat_id": _owner, "text": "⚠️ Gateway alias mismatch:\n" + "\n".join(_gw_mismatches)},
                timeout=5,
            )
except Exception as _gw_e:
    logging.warning("gateway startup check failed: %s", _gw_e)

import anthropic
import telebot
from twilio.request_validator import RequestValidator
from twilio.twiml.messaging_response import MessagingResponse

from memory_store    import memory
from identity        import resolve_identity, Role
from context         import build_context
from tool_registry   import enforce, get as get_tool_meta, ToolDenied
from scheduler       import start_scheduler
from tools           import dispatch_tool
from tools.airtable_security import enforce_leads_write_gate, LeadsDirectWriteBlocked
from guards          import idempotency, rate_limiter, validate_tool_output
from config          import get_domain as _channel_domain
from core.router     import (
    route_request, RouteDecision, Handler, deterministic_create_task_title,
    parse_deterministic_create_task, parse_deterministic_create_deal,
    parse_deterministic_commercial_completion,
    parse_deterministic_charge_context,
)
from core.router.deterministic_denial import check_deterministic_denial
from core import create_execution_context, create_operation
from core.turn_coordinator_runtime import resolve_agent_capability
from core.anti_hallucination import (
    verify_execution, sanitize_agent_response,
    _SINGLE_SPEAKER_FALLBACK, _has_write_tool_evidence,
    _NO_TOOL_EVIDENCE_FALLBACK,
)
from core.turn_evidence import TurnEvidenceSummary, observe_shadow_finalizer
from core.claim_authorization_shadow import observe_claim_authorization_shadow
from health_monitor import get_health_status
from feature_flags import is_enabled as _flag_enabled, get_evidence_finalizer_state
from core.episodic_entry import EpisodicEntry, EpisodicEntryValidationError
from core.episodic_memory_repository import EpisodicMemoryError, EpisodicMemoryRepository
import cost_monitor
import llm_fallback
try:
    from ad_attribution import inject_source_to_incoming_lead as _inject_utm
except ImportError:
    _inject_utm = None

logger = logging.getLogger(__name__)

# ─── קבועים ────────────────────────────────────────
MAX_TOOL_TURNS = 3

# כלים שתוצאתם נשמרת בזיכרון לרציפות בין תורות
_MEMORABLE_TOOLS = frozenset({
    "airtable_add", "airtable_update",
    "calendar_create_event", "gmail_send_draft",
})
AGENT_TIMEOUT  = 25

# ─── PA-01 — Phantom Approval Prompt structural enforcement ─────────
# docs/architecture/turn-coordinator/PA-01_PLANNING_GATE.md (approved commit
# 81676ad). State-only: never read for text-detection purposes — these two
# constants are the only user-facing text the mechanism ever introduces, and
# _pa01_structured_terminal_outcome() only ever reads structured
# tool_results_log keys, never final_reply.
_PA01_PHANTOM_APPROVAL_FALLBACK = (
    "לא הצלחתי להכין את הפעולה לאישור, ולכן לא נוצרה כרגע פעולה שממתינה. "
    "אפשר לשלוח שוב את הבקשה."
)
_PA01_CAPABILITY_UNAVAILABLE_FALLBACK = (
    "לא ניתן לבצע את הפעולה הזו דרך החשבון הנוכחי. "
    "לביצוע, יש לפנות למנהל מורשה."
)


def _pa01_structured_terminal_outcome(
    tool_results_log: list, expected_tool: str | None,
) -> tuple | None:
    """
    Scoped lookup (PA-01_PLANNING_GATE.md §4.2f) — only a tool_results_log
    entry whose own tool identity matches expected_tool counts as a
    terminal outcome for this intent. A denial/preflight-block/queue-error
    for a different tool the agent also touched this turn is invisible
    here. Returns (outcome_kind, gate_authored_message) or None.
    """
    if expected_tool is None:
        return None
    for r in tool_results_log:
        outcome = r.get("terminal_outcome")
        if not outcome:
            continue
        # Queue/BUG-122 sentinels carry canonical identity in action_tool,
        # while "tool" is the fixed structural sentinel name.
        entry_tool = (
            r.get("action_tool")
            if r.get("tool") in (
                "__approval_queued__",
                "__approval_deferred_batch__",
                "__approval_blocked_pending__",
            )
            else r.get("tool")
        )
        if entry_tool == expected_tool:
            return outcome, r.get("content", "")
    return None


def _pa01_contract_created_for_expected_tool(
    tool_results_log: list, expected_tool: str | None,
) -> bool:
    """
    Row 2's own predicate, exact (PA-01_PLANNING_GATE.md §8, canonical-tool-
    wiring/created_this_turn follow-up): a __approval_queued__ sentinel only
    counts as "a contract was created for this intent this turn" when ALL
    five hold — a real sentinel, ok=True, no terminal_outcome, created_this_
    turn=True, and its action_tool matches expected_tool. A non-None
    contract_id alone is NOT sufficient: ActionGateway.propose_action() also
    returns a real, non-None contract_id for a rejected/duplicate/pre-
    existing contract it merely found (never created this turn) — see
    _queue_approval_detailed_impl()'s own docstring. Scans the full log
    (never stops at the first entry) — a matching sentinel anywhere in a
    multi-tool-call turn is found regardless of position.
    """
    if expected_tool is None:
        return False
    return any(
        r.get("tool") == "__approval_queued__"
        and r.get("ok") is True
        and r.get("terminal_outcome") is None
        and r.get("created_this_turn") is True
        and r.get("contract_id")
        and r.get("action_tool") == expected_tool
        for r in tool_results_log
    )

# ─── Pending Approvals (router-level) ──────────────────────────
# Saves messages routed to Handler.APPROVAL until the user confirms.
# key: chat_id (telegram user_id / whatsapp number)
# BUG-070 fix: value is now a dict of {approval_id: entry}, not a single
# entry — a chat_id can have multiple pending approvals queued at once.
# Each entry carries its own "display_index" (1, 2, 3...) so users can
# reply with a bare number ("1", "2") to disambiguate, matching the UX
# promise made elsewhere in the bot (e.g. daily_collector.py).
_pending_approvals: dict[str, dict[str, dict]] = {}
# LL-13: guards _pending_approvals against TOCTOU double-execution — two
# near-simultaneous requests for the same chat_id (duplicate webhook delivery,
# fast double "כן") must not both observe-then-act on the same pending entry.
_pending_approvals_lock = threading.Lock()
_CONFIRM_WORDS = frozenset({
    "כן", "אשר", "מאשר", "מאשרת", "✅", "yes", "y", "ok", "אוקי", "בצע", "קדימה",
})
_CANCEL_WORDS  = frozenset({"לא", "בטל", "דוחה", "❌", "no", "n", "ביטול", "עצור", "cancel"})

# Staging finding #4 (23/07/2026): natural-language "what's waiting for
# approval" questions (e.g. "לאשר את הפעולות שממתינות לאישור", "מה ממתין
# לאישור") don't match _CONFIRM_WORDS' exact-word grammar, so they used to
# fall straight through to the general agent — which has no ActionContracts
# tool and guessed at an ordinary Airtable table (observed: airtable_get
# table="Tasks") instead of ever finding the real pending contracts.
# Deliberately narrow/conservative (requires both a "pending" word and either
# an "approval" word or an interrogative nearby) so it only intercepts
# genuine pending-approval queries, not an unrelated free-text message that
# happens to contain one of the words alone.
#
# "ממתי\w*" (not "ממתינ\w*") — deliberate, mirrors PR #399/BUG-113's fix for
# the same class of bug: "ממתין" ends in final-form nun (ן, U+05DF), a
# different Unicode character from the regular nun (נ, U+05E0) inside
# "ממתינה"/"ממתינות" — a literal prefix ending in the regular nun never
# matches the bare "ממתין" form at all, regardless of a trailing \w*.
_PENDING_QUERY_RE = re.compile(
    r"(?:ממתי\w*|מחכ\w*).{0,20}(?:לאישור|אישור|לאשר)"
    r"|(?:לאישור|אישור|לאשר).{0,20}(?:ממתי\w*|מחכ\w*)"
    r"|(?:מה|אילו|איזה|רשימת).{0,15}(?:ממתי\w*|מחכ\w*)"
)

# D-018: כוונת סטטוס מחזור-חיים מעוגנת. הביטוי מוציא שימושים עסקיים
# כלליים במילה "מצב" ולוכד רק שאלה על פעולת המשתמש או על ביצועה. הוא
# נבדק לפני עבודת Router/Agent וצורך את ה-snapshot התחום היחיד של הטורן.
_EXECUTION_STATUS_QUERY_RE = re.compile(
    r"^\s*(?:מה\s+)?(?:המצב|מצב)\s+(?:של\s+)?(?:הפעולה|הביצוע)(?:\s+שלי)?(?:\s*\?)?\s*$"
    r"|^\s*(?:מה\s+קרה\s+עם|איפה\s+עומדת)\s+הפעולה(?:\s+שלי)?(?:\s*\?)?\s*$",
    re.IGNORECASE,
)

# שאלות וחיוויים חד-משמעיים על ביטול הפעולה האחרונה. המסלול צר בכוונה:
# הוא אינו תופס טקסט עסקי כללי שמכיל את המילה "בוטלה".
_CANCELLED_STATUS_QUESTION_RE = re.compile(
    r"^\s*(?:האם\s+)?הפעולה(?:\s+כבר)?\s+בוטלה\s*\?\s*$"
    r"|^\s*זה\s+כבר\s+בוטל\s*\?\s*$",
)
_CANCELLED_STATUS_ASSERTION_RE = re.compile(
    r"^\s*הפעולה\s+כבר\s+בוטלה\s*$"
    r"|^\s*זה\s+כבר\s+בוטל\s*$",
)

_STATUS_ROUTE_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_STATUS_ROUTE_REPLY_PREFIX_RE = re.compile(
    r"^(?:[>»]|↪\ufe0f?|↩\ufe0f?|תגובה(?: ל| על)?|reply(?: to)?)[\s:：-]*",
    re.IGNORECASE,
)
_STATUS_ROUTE_KNOWN_TEXT_RE = re.compile(
    r"^(?:מה\s+מצב\s+הפעולה|מה\s+קרה\s+עם\s+הפעולה|איפה\s+עומדת\s+הפעולה|"
    r"הפעולה(?:\s+כבר)?\s+בוטלה|האם\s+הפעולה\s+בוטלה|זה\s+כבר\s+בוטל)"
)


def _normalize_status_route_text(raw_text: str) -> str:
    """Normalize transport wrappers before deterministic status matching.

    This is intentionally limited to routing metadata: Unicode compatibility
    normalization, invisible formatting controls, whitespace, and common
    Telegram reply/sender prefixes. The original user text remains unchanged
    for memory, auditing, and Agent fallback paths.
    """
    text = unicodedata.normalize("NFKC", str(raw_text or ""))
    text = _STATUS_ROUTE_ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [" ".join(line.split()) for line in text.split("\n") if line.strip()]
    if not lines:
        return ""

    candidates = []
    for line in lines:
        candidate = _STATUS_ROUTE_REPLY_PREFIX_RE.sub("", line).strip()
        # A quoted sender label can be injected by adapters as "Sender: text".
        if ":" in candidate or "：" in candidate:
            _, possible_text = re.split(r"[:：]", candidate, maxsplit=1)
            if _STATUS_ROUTE_KNOWN_TEXT_RE.match(possible_text.strip()):
                candidate = possible_text.strip()
        candidates.append(candidate)

    # A reply wrapper may contain the quoted message followed by the actual
    # user message. Prefer the last line only when it is status-shaped.
    for candidate in reversed(candidates):
        if _STATUS_ROUTE_KNOWN_TEXT_RE.match(candidate):
            return candidate
    return " ".join(candidates).strip()

# PR2 בכוונה צר יותר מהדקדוק הישן, הרפוי, של שאילתות-סטטוס. הביטויים
# האלה מעוגנים לשאלת lifecycle-אישור; אסור להם להפוך טקסט עסקי רגיל
# שמכיל את אותן מילים לפקודת gateway.
_PR2_PENDING_EXISTENCE_RE = re.compile(
    r"^\s*(?=.*\b(?:יש|קיימ\w*)\b)(?=.*(?:ממתי\w*|מחכ\w*)\b).{1,80}\?\s*$"
)
_PR2_CREATED_QUERY_RE = re.compile(r"^\s*יצרת\?\s*$", re.IGNORECASE)

# ─── קליינטים ──────────────────────────────────────
ANTHROPIC_API_KEY  = os.environ.get("ANTHROPIC_API_KEY", "")
TELEGRAM_TOKEN     = os.environ.get("TELEGRAM_TOKEN", "")
RENDER_APP_URL     = os.environ.get("RENDER_APP_URL", "https://my-bot-jqz2.onrender.com")
WEBHOOK_SECRET     = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")

if not WEBHOOK_SECRET:
    logging.getLogger(__name__).warning(
        "[Security] TELEGRAM_WEBHOOK_SECRET not set -- webhook URL is the only "
        "protection. Set this env var to enable header-based secret validation."
    )

# Router-level (free-text "מאשר") pending approvals expire after this many
# seconds — matches the "פג תוקף בעוד 10 דקות" ("expires in 10 minutes")
# wording shown on the Telegram inline approval button (_queue_approval()).
#
# BUG-112: this constant alone did NOT protect the Telegram callback path.
# event_bus.py's PendingActionsStore has its OWN, separate, longer TTL
# (PENDING_TTL_MINUTES = 30 minutes) — a general cleanup horizon for the
# whole store, unrelated to what any specific approval message advertises.
# bus.pop(action_id) inside _handle_approval_callback_impl() only enforced
# THAT 30-minute window, so a button press between minute 10 and minute 30
# still executed the tool even though the user was told it would have
# expired by minute 10. _handle_approval_callback_impl() now enforces this
# SAME _PENDING_APPROVAL_TTL value independently, right after popping the
# bus item — see the "BUG-112" comment there.
_PENDING_APPROVAL_TTL = 600

# BUG-122: observational-only staleness threshold for live ActionContracts
# (core.action_gateway's ExecutionLedger — a "pending" contract has no TTL
# of its own; it stays live until explicitly approved/rejected/superseded).
# Used ONLY to log stale_contracts_count for visibility into queue
# pollution — never to auto-expire/auto-reject a contract. Mirrors C84's
# TMA Approvals TTL (24h — asynchronous review, not a push-notification
# button checked within minutes), the closest existing precedent for "how
# old is too old for a pending item nobody has acted on."
_LIVE_CONTRACT_STALE_SECONDS = 24 * 60 * 60

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=AGENT_TIMEOUT)
telebot.apihelper.ENABLE_MIDDLEWARE = True  # נדרש לפני TeleBot() — אחרת middleware_handler לא נרשם
bot    = telebot.TeleBot(TELEGRAM_TOKEN, threaded=False)  # webhook mode — handlers ירוצו סינכרונית, לפני שה-response חוזר


@bot.middleware_handler(update_types=['message'])
def log_all_exceptions(bot_instance, update):
    pass


class _TelebotExceptionHandler(telebot.ExceptionHandler):
    """telebot._handle_exception() calls self.exception_handler.handle(exception)
    — it requires an OBJECT with a .handle() method, not a bare function. A
    plain function here (the previous bug) makes that lookup itself raise
    AttributeError: 'function' object has no attribute 'handle', which then
    propagates in place of whatever the real original exception was —
    masking every command-handler error with the same useless message
    (see BUG_AUDIT_LOG.md's entry for this bug, found 20/07/2026)."""

    def handle(self, exception):
        logger.error(f"[Telebot] unhandled: {exception}", exc_info=True)
        return False  # not "handled" -> telebot re-raises the ORIGINAL exception,
        # so app.py's own try/except around process_new_updates() (the
        # /command dispatch path, report_error(context="command_dispatch"))
        # still sees and reports the real error.


bot.exception_handler = _TelebotExceptionHandler()

app = Flask(__name__)

# Phase 4B0.1A/B — Verify atomic claims health.
# Migrations run before this module is imported by the worker: from gunicorn's
# on_starting hook (core/database_migrations.py — works on every Render plan),
# and, while it is still wired on a paid plan, also from the Render Pre-Deploy
# Command `python -m core.predeploy` (migrations + Emergency Stop preflight).
# This checks health only.
try:
    from feature_flags import is_enabled
    if is_enabled("FEATURE_ATOMIC_CLAIMS"):
        from core.atomic_claims_health import log_health_on_startup
        log_health_on_startup()
except ImportError:
    pass
except Exception as e:
    logging.error(f"Atomic claims health check failed: {e}")
    raise


def _empty_twiml() -> Response:
    return Response(str(MessagingResponse()), mimetype="application/xml")


def _gateway_whatsapp_reply(
    sender: str,
    body: str,
    domain: str,
    source_ref: str,
    source_module: str = "app.webhook_whatsapp",
) -> str | None:
    """
    מעביר את תשובת ה-WhatsApp ללקוח דרך C52 Customer Output Gateway לפני TwiML reply.
    Gateway קובע APPROVED/ESCALATED (Financial Gate) על הגוף בפועל; השליחה הסינכרונית
    עדיין נעשית ע"י Twilio מתוך ה-TwiML response (whatsapp_adapter הוא honest stub —
    ראה C38/C52). מחזיר את הגוף לשליחה, או None אם EMERGENCY_STOP (אין תשובה כלל).
    BUG-SB-01: source_module="action_gateway" מועבר כשהגוף הגיע מ-ActionGateway —
    מונע Single Speaker false-block על GatewayReply לגיטימי.
    """
    from core.output_gateway import send_outbound, OutboundEnvelope, AudienceClass, OutputChannel
    result = send_outbound(OutboundEnvelope(
        channel=OutputChannel.TWILIO_WHATSAPP,
        recipient=sender,
        body=body,
        audience=AudienceClass.CUSTOMER,
        source_module=source_module,
        source_ref=source_ref,
        domain=domain,
        meta={"source_type": "llm_response"},
    ))
    if result.status == "EMERGENCY_STOP":
        return None
    if result.status == "ESCALATED":
        return "אני מעביר את זה לבדיקה ידנית, ויחזרו אליך עם תשובה מדויקת."
    return body


def _is_junk_inbound_text(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    meaningful = [ch for ch in stripped if ch.isalnum()]
    if not meaningful:
        return True
    if len(meaningful) < 2:
        return True
    return False


def _sanitize_id(raw_id) -> str:
    """BUG-072: log a short, non-reversible fingerprint instead of a raw
    phone number / Telegram chat/user id. Same input always yields the same
    fingerprint, so repeated log lines for the same identity can still be
    correlated for debugging without exposing the identifier itself."""
    if not raw_id:
        return "?"
    return hashlib.sha256(str(raw_id).encode()).hexdigest()[:8]


def _public_request_url() -> str:
    # Prefer configured public URL to avoid trusting attacker-supplied X-Forwarded-Host.
    base = os.environ.get("RENDER_APP_URL", "").rstrip("/")
    if base:
        return f"{base}{request.full_path}".rstrip("?")
    proto = request.headers.get("X-Forwarded-Proto")
    if proto:
        return request.url.replace("http://", f"{proto}://", 1)
    return request.url


def _validate_twilio_signature() -> bool:
    token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    signature = request.headers.get("X-Twilio-Signature", "")
    if not token or not signature:
        logger.warning("[WhatsApp] missing Twilio auth token or signature")
        return False

    return RequestValidator(token).validate(
        _public_request_url(),
        request.form.to_dict(flat=True),
        signature,
    )

def _validate_meta_signature() -> bool:
    """X-Hub-Signature-256 מול META_APP_SECRET (HMAC-SHA256)."""
    app_secret = os.environ.get("META_APP_SECRET", "")
    sig_header = request.headers.get("X-Hub-Signature-256", "")
    if not app_secret or not sig_header:
        logger.warning("[Meta WhatsApp] חסר app secret או חתימה")
        return False
    if not sig_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        app_secret.encode("utf-8"),
        request.get_data(),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig_header)


def _normalize_meta_payload(payload: dict) -> dict | None:
    """
    מחזיר dict עם: text, from, to, msg_id, media (optional).
    מחזיר None אם אין הודעה נכנסת (למשל קריאת status/read/delivery).

    BUG-071 FIX: Extracts media metadata (image/video/audio/document).
    Media handling is async — download URLs fetched on demand via Meta API.
    """
    try:
        entry = payload["entry"][0]["changes"][0]["value"]
        messages = entry.get("messages")
        if not messages:
            return None
        msg = messages[0]

        result = {
            "text":   msg.get("text", {}).get("body", ""),
            "from":   msg.get("from", "unknown"),
            "to":     entry.get("metadata", {}).get("display_phone_number", "unknown"),
            "msg_id": msg.get("id", ""),
            "media":  None,  # populated if media present
            "media_error": None,
        }

        # Extract media metadata (type + media_id for URL fetch)
        msg_type = msg.get("type", "text")
        if msg_type in ("image", "video", "audio", "document"):
            try:
                from meta_whatsapp_media_adapter import extract_meta_whatsapp_media
                media = extract_meta_whatsapp_media(msg)
                if media:
                    result["media"] = media
                else:
                    result["media_error"] = {
                        "error_code": "MEDIA_METADATA_INVALID",
                        "retryable": False,
                    }
            except Exception as e:
                result["media_error"] = {
                    "error_code": type(e).__name__,
                    "retryable": True,
                }
                logger.warning("[Meta WhatsApp] media extraction failed error_type=%s", type(e).__name__)

        return result
    except (KeyError, IndexError, TypeError):
        return None


def _log_whatsapp_media_status(provider: str, media_id: str, status) -> None:
    """Log processing state without turning provider ACK into success evidence."""
    logger.info(
        "[%s WhatsApp] media processing status=%s success_evidence=%s "
        "error_code=%s retryable=%s media_id_present=%s",
        provider,
        status.status,
        status.success_evidence,
        status.error_code or "none",
        status.retryable,
        bool(media_id),
    )


from tma_api import tma_api as _tma_blueprint
app.register_blueprint(_tma_blueprint)


# PR-0C Phase 3: send_followup.confirmed / send_recovery.confirmed subscribers
# removed — followup_engine.py/core/lead_recovery.py now queue tool_name=
# "send_followup"/"send_recovery" payloads, so this same logic runs via
# tools/approval_actions.py (through ActionGateway.approve() when
# FEATURE_ACTION_GATEWAY is on) from the tool_name branch below, not from a
# .confirmed event anymore.



@bot.message_handler(commands=["status"])
def cmd_status(msg):
    """Owner בלבד — מצב env vars."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role not in ("owner", "admin"):
        return
    text = format_startup_message()
    try:
        bot.send_message(msg.chat.id, text, parse_mode="Markdown")
    except telebot.apihelper.ApiTelegramException as e:
        # BUG-121: the message body includes raw env-var names (e.g.
        # GOOGLE_CLIENT_ID) — Telegram's legacy Markdown parser can choke on
        # their underscores ("Can't parse entities") and raise here. Retry
        # once as plain text so /status still gets through instead of
        # silently failing (previously masked entirely by BUG-120).
        logger.warning(f"[Command] /status Markdown send failed, retrying as plain text: {e}")
        bot.send_message(msg.chat.id, text)


@bot.message_handler(commands=["schema"])
def cmd_schema(msg):
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role != "owner":
        bot.send_message(msg.chat.id, "פקודה זו זמינה לבעלים בלבד.")
        return
    try:
        from schema_intelligence import handle_schema_command
        args = msg.text.replace("/schema", "", 1).replace(f"@{bot.get_me().username}", "").strip()
        reply = handle_schema_command(args)
        bot.send_message(msg.chat.id, reply, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"cmd_schema error: {e}")
        bot.send_message(msg.chat.id, f"שגיאה בטעינת סכמה: {e}")

@bot.message_handler(commands=["boss_doctor"])
def cmd_boss_doctor(msg):
    """Owner בלבד — Phase 1 read-only diagnostic aggregator (boss doctor)."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role != "owner":
        bot.send_message(msg.chat.id, "פקודה זו זמינה לבעלים בלבד.")
        return
    try:
        from boss_doctor import run_doctor, format_report
        text = format_report(run_doctor())
        bot.send_message(msg.chat.id, text)
    except Exception as e:
        logger.error(f"cmd_boss_doctor error: {e}")
        bot.send_message(msg.chat.id, "שגיאה בהרצת boss doctor.")


@bot.message_handler(commands=["memory_shadow"])
def cmd_memory_shadow(msg):
    """Owner בלבד — Phase 2B read-only shadow comparison: legacy memory
    assembly paths vs. the new retrieval contract. No mutation, no prompt
    impact — see core/memory_retrieval_shadow.py."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role != "owner":
        bot.send_message(msg.chat.id, "פקודה זו זמינה לבעלים בלבד.")
        return
    try:
        from core.memory_retrieval_shadow import (
            build_shadow_request,
            compare_with_live_paths,
            format_shadow_comparison,
        )
        request = build_shadow_request(identity)
        if request is None:
            bot.send_message(msg.chat.id, "NOT_ENOUGH_CONTEXT — לא ניתן לבנות בקשת השוואה מזהות מוכחת.")
            return
        comparison = compare_with_live_paths(request, memory_key=identity.memory_key)
        bot.send_message(msg.chat.id, format_shadow_comparison(comparison))
    except Exception as e:
        logger.error(f"cmd_memory_shadow error: {e}")
        bot.send_message(msg.chat.id, "שגיאה בהרצת memory shadow.")


@bot.message_handler(commands=["usage"])
def cmd_usage(msg):
    """Owner בלבד — read-only AI/STT usage & cost report for today (usage_events)."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role != "owner":
        bot.send_message(msg.chat.id, "פקודה זו זמינה לבעלים בלבד.")
        return
    try:
        from core.usage_telemetry import get_daily_usage, format_usage_window
        text = format_usage_window(get_daily_usage())
        bot.send_message(msg.chat.id, text)
    except Exception as e:
        logger.error(f"cmd_usage error: {e}")
        bot.send_message(msg.chat.id, "שגיאה בהרצת usage.")


@bot.message_handler(commands=["done"])
def cmd_done(msg):
    """/done [n] — מסמן Quest מספר n כ-Done + כותב Coins_Log אוטומטית."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role not in ("owner", "admin"):
        return
    try:
        from tma_api import _at_list, _at_patch, _at_post, record_fields, record_id, relation_payload
        from datetime import date, timedelta
        from airtable_schema import Tables, QuestsFields, CoinsLogFields, QuestStatus

        args = msg.text.split(maxsplit=1)[1].strip() if len(msg.text.split()) > 1 else ""
        if not args.isdigit():
            bot.send_message(msg.chat.id, "שימוש: /done [מספר]  —  לדוגמה: /done 2")
            return

        quest_num = int(args)
        today     = date.today()
        week_str  = (today - timedelta(days=today.weekday())).isoformat()

        all_quests  = _at_list(Tables.QUESTS, "", max_records=200)
        week_quests = [
            r for r in all_quests
            if (record_fields(r).get(QuestsFields.WEEK_START, "") or "")[:10] == week_str
        ] or [
            r for r in all_quests
            if record_fields(r).get(QuestsFields.STATUS, "") != QuestStatus.SKIPPED
        ]

        if quest_num < 1 or quest_num > len(week_quests):
            bot.send_message(msg.chat.id, f"מספר לא תקין. יש {len(week_quests)} Quests השבוע.")
            return

        quest      = week_quests[quest_num - 1]
        qf         = record_fields(quest)
        old_status = qf.get(QuestsFields.STATUS, "")
        name       = qf.get(QuestsFields.NAME, "?")

        if old_status == QuestStatus.DONE:
            bot.send_message(msg.chat.id, f"✅ {name} כבר מסומן כהושלם.")
            return

        _at_patch(Tables.QUESTS, record_id(quest, required=True), {
            QuestsFields.STATUS:  QuestStatus.DONE,
            QuestsFields.DONE_BY: identity.display_name or identity.user_id,
        })

        coins = int(qf.get(QuestsFields.COINS, 0) or 0)
        if coins > 0:
            _at_post(Tables.COINS_LOG, {
                CoinsLogFields.ACTION:        name,
                CoinsLogFields.COINS:         coins,
                CoinsLogFields.DATE:          today.isoformat(),
                CoinsLogFields.QUEST:         relation_payload(record_id(quest, required=True)),
                CoinsLogFields.NOTE:          "Quest completed via /done",
            })

        bot.send_message(
            msg.chat.id,
            f"✅ *{name}* — הושלם\\!\n\\+{coins}🪙",
            parse_mode="MarkdownV2",
        )
        logger.info(f"[Game] /done {quest_num} → {name} +{coins}🪙 by {identity.display_name}")
    except Exception as e:
        logger.error(f"cmd_done error: {e}")
        bot.send_message(msg.chat.id, f"❌ שגיאה: {e}")


@bot.message_handler(commands=["convert"])
def cmd_convert(msg):
    """/convert [שם/טלפון] — הופך ליד לאיש קשר ב-CRM (owner בלבד, דורש LEAD_AUTO_CONVERT)."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role not in ("owner", "admin"):
        return
    try:
        from lead_conversion import convert_lead_to_contact
        query = msg.text.split(maxsplit=1)[1].strip() if len(msg.text.split()) > 1 else ""
        if not query:
            bot.send_message(msg.chat.id, "שימוש: /convert [שם או טלפון של ליד]")
            return

        ok, reply = convert_lead_to_contact(query, identity=identity)
        bot.send_message(msg.chat.id, reply, parse_mode="Markdown")
        logger.info(f"[LeadConvert] /convert '{query}' → {'OK' if ok else 'skip'} by {identity.display_name}")
    except Exception as e:
        logger.error(f"cmd_convert error: {e}")
        bot.send_message(msg.chat.id, f"❌ שגיאה: {e}")


@bot.message_handler(commands=["dealfromlead"])
def cmd_deal_from_lead(msg):
    """/dealfromlead [שם/טלפון] — פותח עסקה (crm_create_deal) מליד קיים, עם
    Origin Lead מקושר (owner בלבד, דורש LEAD_TO_DEAL).

    Resolve the Lead, then enter the same CommercialCompletionRouter as
    Direct→Deal. Resolution is read-only; completion state is persisted in
    the existing universal Session store.
    """
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role not in ("owner", "admin"):
        return
    try:
        from lead_conversion import resolve_lead_for_deal
        query = msg.text.split(maxsplit=1)[1].strip() if len(msg.text.split()) > 1 else ""
        if not query:
            bot.send_message(msg.chat.id, "שימוש: /dealfromlead [שם או טלפון של ליד]")
            return

        name, domain, lead_id, err = resolve_lead_for_deal(query)
        if err:
            bot.send_message(msg.chat.id, err, parse_mode="Markdown")
            return

        from commercial_completion_routing import (
            CommercialCompletionRouter, serialize_completion_session,
        )
        from session_store import lead_sessions
        router = CommercialCompletionRouter(queue=lambda tool, payload, continuation_hint=None: _queue_approval_detailed(
            tool, payload, str(msg.chat.id), "telegram", msg.text,
            trusted_source="deterministic_commercial_completion",
            continuation_hint=continuation_hint,
        ))
        result = router.start(
            "deal",
            current_values={
                "name": name, "domain": domain, "origin_lead": lead_id,
                "owner": getattr(identity, "user_id", ""),
            },
            source_context={"domain": domain},
            identity={"owner": getattr(identity, "user_id", "")},
        )
        if result.outcome == "CLARIFY":
            lead_sessions.set_commercial_completion(
                str(msg.chat.id), serialize_completion_session(result.session)
            )
            reply = result.prompt or "נא להשלים את הפרט הבא."
        elif result.outcome == "BLOCK":
            reply = result.reason or "לא ניתן להשלים את הפעולה בצורה בטוחה כרגע."
        else:
            lead_sessions.clear_commercial_completion(str(msg.chat.id))
            reply = _finalize_deterministic_queue_outcome(
                result.queue_outcome or {}, str(msg.chat.id), None,
                "DeterministicCommercialCompletion", "לא הצלחתי להעביר את הפעולה לאישור.",
            )
        if reply:
            _send_with_keyboard_fallback(
                msg.chat.id, reply, parse_mode="Markdown",
                reply_markup=_completion_keyboard(result) if result.outcome == "CLARIFY" else None,
            )
        logger.info(
            f"[LeadToDeal] /dealfromlead '{query}' → lead={lead_id} deal_name={name} "
            f"domain={domain} by {identity.display_name}"
        )
    except Exception as e:
        logger.error(f"cmd_deal_from_lead error: {e}")
        bot.send_message(msg.chat.id, f"❌ שגיאה: {e}")


@bot.message_handler(commands=["תקדםליד"])
def cmd_promote_lead(msg):
    """/תקדםליד — מקשר ליד קיים לעסקה קיימת (crm_link_lead_to_deal),
    LEAD-DEAL-ASSOCIATION Model B. owner בלבד, דורש LEAD_DEAL_LINK. שונה
    מ-/dealfromlead: אף פעם לא יוצר עסקה חדשה, אף פעם לא נוגע ב-Origin Lead.

    בלי ארגומנטים: מתחיל flow מודרך (איזה ליד? → לאיזו עסקה?), שנמשך
    בהודעות טקסט רגילות הבאות (ראה _handle_lead_deal_link_reply()).
    עם ארגומנט בצורת "קדם את X לעסקת Y": resolve חד-פעמי לשני הצדדים.
    """
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role not in ("owner", "admin"):
        return
    if not _flag_enabled("LEAD_DEAL_LINK"):
        bot.send_message(
            msg.chat.id,
            "⚠️ קידום ליד לעסקה כבוי. הפעל עם משתנה הסביבה LEAD_DEAL_LINK=true.",
        )
        return
    try:
        chat_id = str(msg.chat.id)
        arg_text = msg.text.split(maxsplit=1)[1].strip() if len(msg.text.split()) > 1 else ""
        from lead_deal_link import parse_direct_link_text

        if arg_text:
            direct = parse_direct_link_text(arg_text)
            if direct is None:
                bot.send_message(
                    msg.chat.id,
                    "שימוש: /תקדםליד קדם את <שם ליד> לעסקת <שם עסקה>\n"
                    "או /תקדםליד בלי ארגומנטים כדי להתחיל תהליך מודרך.",
                )
                return
            lead_query, deal_query = direct
            reply = _resolve_and_queue_lead_deal_link(
                lead_query, deal_query, chat_id, "telegram", msg.text, identity,
            )
        else:
            from session_store import lead_sessions
            lead_sessions.set_lead_deal_link(chat_id, {"step": "awaiting_lead"}, channel="telegram")
            reply = "❓ איזה ליד?"

        _send_with_keyboard_fallback(msg.chat.id, reply, parse_mode="Markdown")
        logger.info(f"[LeadDealLink] /תקדםליד by {identity.display_name}")
    except Exception as e:
        logger.error(f"cmd_promote_lead error: {e}")
        bot.send_message(msg.chat.id, f"❌ שגיאה: {e}")


@bot.message_handler(commands=["quest"])
def cmd_quest(msg):
    """/quest — Quest Log השבוע."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role not in ("owner", "admin"):
        return
    try:
        from tma_api import _at_list, record_fields
        from datetime import date, timedelta
        from airtable_schema import Tables, QuestsFields, QuestStatus
        today  = date.today()
        monday = today - timedelta(days=today.weekday())
        week_str = monday.isoformat()

        all_q = _at_list(Tables.QUESTS, "", max_records=200)
        quests = [r for r in all_q if (record_fields(r).get(QuestsFields.WEEK_START, "") or "")[:10] == week_str]
        if not quests:
            quests = [r for r in all_q if record_fields(r).get(QuestsFields.STATUS, "") in {QuestStatus.TODO, QuestStatus.IN_PROGRESS}]
        if not quests:
            bot.send_message(msg.chat.id, "🎮 אין Quests השבוע.")
            return

        icons = {QuestStatus.DONE: "✅", QuestStatus.IN_PROGRESS: "🔄", QuestStatus.TODO: "⬜", QuestStatus.SKIPPED: "⏭️"}
        lines = [f"🎮 *Quest Log — {week_str}*\n"]
        total_possible = 0
        total_earned   = 0
        for r in quests:
            f       = record_fields(r)
            status  = f.get(QuestsFields.STATUS, "")
            coins   = int(f.get(QuestsFields.COINS, 0) or 0)
            impact  = " ⚡" if f.get(QuestsFields.IMPACT) else ""
            total_possible += coins
            if status == QuestStatus.DONE:
                total_earned += coins
            lines.append(f"{icons.get(status, '❓')} {f.get(QuestsFields.NAME, '?')} — {coins}🪙{impact}")

        lines.append(f"\n💰 {total_earned}/{total_possible}🪙 הושלם")
        bot.send_message(msg.chat.id, "\n".join(lines), parse_mode="Markdown")
    except Exception as e:
        logger.error(f"cmd_quest error: {e}")
        bot.send_message(msg.chat.id, f"❌ שגיאה: {e}")


@bot.message_handler(commands=["coins"])
def cmd_coins(msg):
    """/coins — סה״כ מטבעות + World progress."""
    identity = resolve_identity("telegram", str(msg.from_user.id))
    if not identity or identity.role not in ("owner", "admin"):
        return
    try:
        from tma_api import _at_list, record_fields
        from airtable_schema import Tables, CoinsLogFields, WorldsFields, WorldStatus
        from core.query_contract import equals

        log_recs    = _at_list(Tables.COINS_LOG, "", max_records=500)
        total_coins = sum(int(record_fields(r).get(CoinsLogFields.COINS, 0) or 0) for r in log_recs)

        worlds = _at_list(Tables.WORLDS, equals(WorldsFields.STATUS, WorldStatus.ACTIVE), max_records=1)
        world_section = ""
        if worlds:
            wf     = record_fields(worlds[0])
            target = int(wf.get(WorldsFields.TOTAL_COINS_TARGET, 0) or 0)
            earned = int(wf.get(WorldsFields.COINS_EARNED, 0) or 0)
            pct    = round(100 * earned / target, 1) if target > 0 else 0.0
            filled = int(pct / 10)
            bar    = "█" * filled + "░" * (10 - filled)
            world_section = (
                f"\n\n🌍 *{wf.get(WorldsFields.NAME, 'World')}*\n"
                f"`{bar}` {pct}%\n"
                f"{earned}/{target}🪙 | פרס: {wf.get(WorldsFields.PRIZE, '?')}"
            )

        bot.send_message(msg.chat.id, f"🪙 *סה״כ מטבעות: {total_coins}*{world_section}", parse_mode="Markdown")
    except Exception as e:
        logger.error(f"cmd_coins error: {e}")
        bot.send_message(msg.chat.id, f"❌ שגיאה: {e}")


# ── C20: /update command ─────────────────────────────────────────
try:
    from cmd_update import register_update_command
    result = register_update_command(bot, resolve_identity)
    logger.info("[C20] /update command registered")
    logger.info(f"[app] register_update_command returned: {result}")
except Exception as _e:
    logger.warning(f"[C20] /update registration failed: {_e}")

# ── Decision Hub (Stage 0): /decision command ────────────────────
try:
    from cmd_decision import register_decision_command
    result = register_decision_command(bot, resolve_identity)
    logger.info("[DecisionHub] /decision command registered")
    logger.info(f"[app] register_decision_command returned: {result}")
except Exception as _e:
    logger.warning(f"[DecisionHub] /decision registration failed: {_e}")

# ── F23: BOSS Marketing Bridge — /marketing_brief, /marketing_handoff ────
try:
    from cmd_marketing import register_marketing_command
    result = register_marketing_command(bot, resolve_identity)
    logger.info("[F23] /marketing_brief, /marketing_handoff registered")
    logger.info(f"[app] register_marketing_command returned: {result}")
except Exception as _e:
    logger.warning(f"[F23] /marketing_brief registration failed: {_e}")

# ── C22: weekly summary callbacks ────────────────────────────────
try:
    from weekly_summary import register_weekly_callbacks
    register_weekly_callbacks(bot)
    logger.info("[C22] weekly summary callbacks registered")
except Exception as _e:
    logger.warning(f"[C22] weekly summary registration failed: {_e}")

_scheduler = None  # set inside run_startup_sequence(); globals().get("_scheduler") used by /health


def run_startup_sequence() -> None:
    """
    The explicit runtime startup entrypoint for this service — called once
    by gunicorn.conf.py's post_worker_init hook in production (Start
    Command stays `gunicorn app:app`; gunicorn auto-loads
    ./gunicorn.conf.py with no other change needed) and by
    `if __name__ == "__main__":` below for local/dev `python3 app.py` runs.

    Deliberately NOT invoked as a side effect of merely importing this
    module — `import app` (a test, a tool, or gunicorn loading the module
    to grab the WSGI `app` object) must never reach Airtable or start the
    scheduler on its own. Everything above this function definition (Flask
    routes, Telegram command handlers, tool/registry wiring) is plain
    Python object/decorator registration — no network I/O — and stays at
    module level exactly as before; only the two things that actually do
    I/O or spawn a background thread (the Emergency Stop bootstrap and the
    scheduler) live here now.

    Order is load-bearing (PATCH 3B Step 5): bootstrap_emergency_stop()
    (construct store + manager, configure, hydrate) always runs to
    completion — successfully or with a documented degraded outcome
    (Airtable unavailable / durable schema-data invalid, both reported via
    the returned result, never raised) — before start_scheduler() runs.
    An UNEXPECTED bootstrap failure (a construction/import/configure bug —
    not one of the two documented outcomes above) is deliberately NOT
    caught here or inside bootstrap_emergency_stop() itself: it propagates
    out of this function, so a real programming/configuration bug is
    exposed loudly and the scheduler is never started. See
    core/emergency_stop_bootstrap.py's module docstring for the exact
    documented-vs-unexpected distinction.

    Production EMERGENCY_STOP_* callers use the configured manager: reads go
    through feature_flags.is_enabled(), and writes use the durable APIs. Other
    feature flags keep their existing path.
    """
    from core.emergency_stop_bootstrap import bootstrap_emergency_stop
    result = bootstrap_emergency_stop()
    logger.info(
        "[EmergencyStop] bootstrap: configured=%s store=%s store_status=%s flags_loaded=%d",
        result.configured, getattr(result, "store_kind", "") or "?", result.store_status,
        result.flags_loaded,
    )

    # BUG-149: wire the ActionResolutionEvent projection once at real
    # startup, not at import time — same "never a side effect of merely
    # importing this module" rule as everything else in this function.
    # Local import, matching every other core.action_gateway reference in
    # this file (module-level import here would risk the exact circular-
    # import this file has consistently avoided).
    from core.action_gateway import action_gateway as _startup_gw
    from core.action_resolution_projection import project_resolution_event_to_memory
    _startup_gw.set_resolution_sink(project_resolution_event_to_memory)

    global _scheduler
    _scheduler_thread = next(
        (t for t in threading.enumerate() if t.name == "scheduler" and t.is_alive()),
        None,
    )
    if _scheduler_thread:
        logger.info("[Scheduler] Already running — skipping init")
        _scheduler = _scheduler_thread
    else:
        try:
            _scheduler = start_scheduler()
            logger.info("Scheduler OK")
        except Exception as e:
            logger.error(f"Scheduler failed: {e}")


if os.environ.get("SETUP_WEBHOOK") == "1":
    try:
        bot.remove_webhook()
        kwargs = {"url": f"{RENDER_APP_URL}/telegram"}
        if WEBHOOK_SECRET:
            kwargs["secret_token"] = WEBHOOK_SECRET
        bot.set_webhook(**kwargs)
        logger.info(f"Telegram Webhook set (secret={'yes' if WEBHOOK_SECRET else 'no'})")
    except Exception as e:
        logger.error(f"Webhook failed: {e}")


# ══════════════════════════════════════════════════
# Integration Layer — CORE_02.6
# ══════════════════════════════════════════════════

def clarify_response(route: RouteDecision) -> str:
    logger.info(f"[CLARIFY] intent={route.intent} conf={route.confidence:.2f}")
    return route.response_override or "לא הצלחתי להבין — תוכל לנסח אחרת?"


def _add_pending_approval(chat_id: str, entry: dict) -> str:
    """
    BUG-070: מוסיף approval חדש לרשימת הממתינים של chat_id בלי לדרוס
    approvals קיימים. מחזיר approval_id ייחודי. חייב להיקרא תחת
    _pending_approvals_lock (עקבי עם LL-13).
    """
    approval_id = uuid.uuid4().hex[:8]
    bucket = _pending_approvals.setdefault(chat_id, {})
    entry["display_index"] = len(bucket) + 1
    bucket[approval_id] = entry
    logger.info(
        "[PendingApprovalLock] event=acquire lock_acquire_reason=approval_required "
        "pending_count=%d stuck_lock_age_seconds=0 user=%s",
        len(bucket), _sanitize_id(chat_id),
    )
    return approval_id


def _resolve_pending_reply(chat_id: str, user_text: str) -> tuple[str, dict] | None:
    """
    BUG-070: מפענח תשובת משתמש מול רשימת ה-approvals הממתינים של chat_id.
    - אם הטקסט מכיל מספר -> מחפש entry עם display_index תואם.
    - אם אין מספר וקיים ממתין יחיד -> מחזיר אותו (backward compatible
      עם ההתנהגות הקודמת, פשוט "כן"/"לא" בלי מספר).
    - אם אין מספר ויש כמה ממתינים -> מחזיר None (לא מנחשים).
    חייב להיקרא תחת _pending_approvals_lock.
    מחזיר (approval_id, entry) או None; לא מסיר מהמפה (caller אחראי לזה).
    """
    bucket = _pending_approvals.get(chat_id)
    if not bucket:
        return None

    match = re.search(r"\d+", user_text)
    if match:
        target_index = int(match.group())
        for approval_id, entry in bucket.items():
            if entry.get("display_index") == target_index:
                return approval_id, entry
        return None  # מספר לא תואם אף approval ממתין

    if len(bucket) == 1:
        approval_id, entry = next(iter(bucket.items()))
        return approval_id, entry

    return None  # כמה ממתינים, אין מספר -> דורשים הבהרה, לא מנחשים


def _pop_pending_approval(
    chat_id: str, approval_id: str, *, release_reason: str = "explicit_cleanup",
) -> dict | None:
    """מסיר approval ספציפי בלי לגעת בשאר הממתינים לאותו chat_id."""
    bucket = _pending_approvals.get(chat_id)
    if not bucket:
        return None
    entry = bucket.pop(approval_id, None)
    if not bucket:
        _pending_approvals.pop(chat_id, None)
    if entry is not None:
        age = max(0, int(time.time() - entry.get("created_at", time.time())))
        logger.info(
            "[PendingApprovalLock] event=release lock_release_reason=%s "
            "stuck_lock_age_seconds=%d pending_count=%d user=%s",
            release_reason, age, len(bucket), _sanitize_id(chat_id),
        )
    return entry


def _release_expired_pending_approvals(chat_id: str, *, now: float | None = None) -> int:
    """משחרר נעילות pending שפגו תחת הנעילה שכבר מוחזקת בידי הקורא."""
    current = time.time() if now is None else now
    bucket = _pending_approvals.get(chat_id, {})
    expired = [
        approval_id for approval_id, entry in bucket.items()
        if current - entry.get("created_at", 0) > _PENDING_APPROVAL_TTL
    ]
    for approval_id in expired:
        _pop_pending_approval(chat_id, approval_id, release_reason="expired")
    return len(expired)


def _pending_clarification_message(chat_id: str) -> str:
    """כשיש כמה approvals ממתינים ואין מספר בתשובה — מציג רשימה וממתין להבהרה."""
    bucket = _pending_approvals.get(chat_id, {})
    lines = ["⏳ יש כמה פעולות ממתינות לאישור. ענה במספר:"]
    for entry in sorted(bucket.values(), key=lambda e: e["display_index"]):
        preview = entry["text"][:80] + ("…" if len(entry["text"]) > 80 else "")
        lines.append(f"{entry['display_index']}. `{preview}`")
    return "\n".join(lines)


# SPEC Preview Content Fix (Site #4) — wording-only clarification that the
# preview text above is the user's raw request, not the actual action that
# will run; the real tool call is only decided when the Agent re-runs at
# confirm-time (see run_agent's recursive _skip_approval=True call). Does
# NOT change the "run again" architecture itself — that's a deliberate
# cost/latency + context-freshness trade-off, documented separately.
CONFIRMATION_SUFFIX = (
    "\n\nℹ️ הפרטים המדויקים ייקבעו כשאכין את הפעולה בפועל, "
    "ותוכל לבדוק ולאשר לפני שהיא מתבצעת."
)


def approval_response(route: RouteDecision, original_text: str, chat_id: str,
                       channel: str, domain: str) -> str:
    """Saves original action and asks owner to confirm with כן/לא."""
    logger.info(f"[APPROVAL] intent={route.intent} domain={route.domain} | saved for {_sanitize_id(chat_id)}")
    with _pending_approvals_lock:
        approval_id = _add_pending_approval(chat_id, {
            "text":       original_text,
            "channel":    channel,
            "domain":     domain,
            "created_at": time.time(),
        })
        pending_count = len(_pending_approvals.get(chat_id, {}))
    preview = original_text[:120] + ("…" if len(original_text) > 120 else "")
    if pending_count > 1:
        # BUG-070: כשיש כבר ממתין אחר, מציינים את המספר לתשובה חד-משמעית.
        display_index = _pending_approvals[chat_id][approval_id]["display_index"]
        return (
            f"⏳ *אישור נדרש* (#{display_index})\n\n"
            f"פעולה: `{preview}`\n\n"
            f"ענה *כן {display_index}* לביצוע או *לא {display_index}* לביטול."
            f"{CONFIRMATION_SUFFIX}"
        )
    return (
        f"⏳ *אישור נדרש*\n\n"
        f"פעולה: `{preview}`\n\n"
        f"ענה *כן* לביצוע או *לא* לביטול."
        f"{CONFIRMATION_SUFFIX}"
    )


def _finalize_deterministic_queue_outcome(
    outcome: dict, chat_id: str, out_meta: dict | None, log_prefix: str,
    fallback_message: str,
) -> str:
    """Turn a _queue_approval_detailed() outcome into the ONE public reply
    for a deterministic (non-Agent) queue-then-approve turn.

    Single-Speaker structural guard (BUG-CRM-BYPASS-DEAL-DUPLICATE-REPLY,
    02/09/2026): _queue_approval_detailed_impl() already sent the owner an
    interactive "⏳ בקשת אישור..." message (tracked for edit-in-place on
    approve/reject, via its inline-keyboard callback_data) BEFORE this
    function is ever called. When the requester chat IS the owner chat
    (the normal case for this single-owner bot), returning
    outcome["message"] too would be a SECOND, untracked message — left
    behind frozen forever once the first is edited on approve/reject. This
    guard was originally written once, only for _queue_deterministic_
    create_task() — then had to be independently rediscovered and
    re-added for _queue_deterministic_create_deal() after a live
    production incident, because that function's own docstring promising
    to "mirror _queue_deterministic_create_task() exactly" was not enough
    to prevent the gap. This function is now the ONE place the guard
    lives; every _queue_deterministic_*() caller must route its outcome
    through it — tools/audit_turn_coordinator_bypass.py's
    DETERMINISTIC_QUEUE_DUPLICATE_REPLY_SUPPRESSION guard enforces that
    structurally, not just by convention.

    When the requester is genuinely NOT the owner (a different chat), the
    reply is never suppressed — that requester still needs their own
    confirmation that the request was queued, since only the owner sees
    the interactive approval prompt.
    """
    contract_queued = bool(
        outcome.get("created_this_turn") and outcome.get("contract_id")
    )
    if out_meta is not None and contract_queued:
        out_meta["source_module"] = outcome.get("source_module") or "action_gateway"
        out_meta["reply_owner"] = outcome.get("reply_owner") or "gateway"
        out_meta["final_response_count"] = outcome.get("final_response_count", 1)
    logger.info(
        "[%s] בעלות_coordinator=True agent_calls=0 action_tool=%s "
        "created_this_turn=%s reply_owner=%s",
        log_prefix, outcome.get("action_tool"), outcome.get("created_this_turn"),
        outcome.get("reply_owner") if contract_queued else None,
    )
    owner_chat_id = (
        os.environ.get("OWNER_TELEGRAM_ID", "") or
        os.environ.get("ELIYAHU_CHAT_ID", "") or
        os.environ.get("DIGEST_CHAT_ID", "")
    )
    if outcome.get("owner_notified") and str(owner_chat_id) == str(chat_id):
        logger.info(
            "[%s] duplicate_reply_suppressed=true "
            "reason=owner_notification_already_sent",
            log_prefix,
        )
        return ""
    return outcome.get("message") or fallback_message


def _queue_deterministic_create_task(
    title: str, chat_id: str, channel: str, user_text: str,
    identity, out_meta: dict | None = None, task_parse=None,
) -> str:
    """מתזמן בקשת יצירת משימה מלאה בלי להפעיל את הסוכן."""
    try:
        enforce("airtable_add", identity)
    except ToolDenied as exc:
        logger.warning(
            "[DeterministicCreateTask] נדחה לפני queue role=%s reason=%s",
            getattr(identity, "role", "unknown"), type(exc).__name__,
        )
        return str(exc)

    from airtable_schema import TaskFields
    from core.turn_coordinator_runtime import queue_task_request
    fingerprint_payload = {"table": "Tasks", "fields": {"title": title}}
    task_fields = {}
    due_time_note = None
    if task_parse is not None:
        fingerprint_payload = task_parse.business_identity()
        if task_parse.due_date:
            task_fields[TaskFields.DUE_DATE] = task_parse.due_date
        if task_parse.recurrence:
            task_fields[TaskFields.RECURRENCE] = task_parse.recurrence
        if task_parse.due_time:
            # BUG-156: שדה תאריך היעד בטבלת Tasks הוא מסוג Airtable "date" —
            # אין שדה חי ששומר ערך שעה, אז due_time מנותח ומאומת אך לעולם
            # לא נכתב. מדווח כאן במפורש במקום לאשר בשקט payload שמבטיח יותר
            # ממה שהכתיבה בפועל שומרת.
            due_time_note = (
                f"⚠️ שים לב: השעה שצוינה ({task_parse.due_time}) לא תישמר "
                f"ברשומה — רק התאריך יישמר."
            )

    def _queue_task(tool, payload):
        return _queue_approval_detailed(
            tool, payload, chat_id, channel, user_text,
            fingerprint_payload=fingerprint_payload,
            # BUG-153: מזהה את ה-proposal הזה כמקורו במסלול הראוטר הדטרמיניסטי
            # ל-create_task, עבור טקסט נכנס של ה-turn הנוכחי בלבד (agent_calls=0,
            # לעולם לא יוזמה עצמאית של ה-Agent tool_use loop) — ראה
            # docs/architecture/action-gateway/
            # BUG-153_CREATE_TASK_EXPLICIT_RECONFIRMATION_POLICY_20260804.md.
            # מאפשר ל-propose_action() להבחין בין בקשת משתמש חדשה ומפורשת
            # לבין replay אוטונומי כש-fingerprint עסקי תואם contract שכבר נדחה.
            trusted_source="deterministic_create_task",
            extra_note=due_time_note,
        )

    outcome = queue_task_request(
        intent="create_task", scope=getattr(identity, "memory_key", ""), title=title,
        fields=task_fields,
        queue=_queue_task,
        identity=identity,
    )
    return _finalize_deterministic_queue_outcome(
        outcome, chat_id, out_meta, "DeterministicCreateTask",
        "לא הצלחתי להכניס את המשימה לאישור.",
    )


def _queue_deterministic_create_deal(
    name: str, domain: str, chat_id: str, channel: str, user_text: str,
    identity, out_meta: dict | None = None, origin_lead_id: str = "",
    counterparty_contact_id: str = "", counterparty_organization_id: str = "",
) -> str:
    """מתזמן בקשת יצירת עסקה מלאה בלי להפעיל את הסוכן.

    BUG-CRM-BYPASS follow-up: mirrors _queue_deterministic_create_task()
    exactly (see that function's docstring for the full Turn Coordinator
    rationale) — the difference is that Deal creation already has a
    dedicated canonical tool (crm_create_deal, unlike Tasks which only has
    generic airtable_add), so this proposes directly against it with no
    intermediate table/fields translation and no entity-resolution step
    (this is CREATE only, never UPDATE-by-reference, so
    core/turn_coordinator_runtime.py's resolver-wrapping queue_task_request()
    is not needed here).

    origin_lead_id (LEAD-TO-DEAL-ORIGIN-LINK, 02/09/2026): optional,
    default "" — preserves the exact prior payload/behavior for the
    free-text trigger ("צור עסקה בשם X בתחום Y"), which never has a Lead
    reference. Set by /dealfromlead's caller (see lead_conversion.py's
    resolve_lead_for_deal()) when the Deal originates from an existing
    Lead record. THIS is the single function that builds the deterministic
    crm_create_deal payload — a future Lead-linked trigger must call this
    function with origin_lead_id set, never build its own tool_inputs dict
    and propose crm_create_deal to the approval queue directly.
    tools/audit_turn_coordinator_bypass.py's
    CRM_CREATE_DEAL_SINGLE_PAYLOAD_BUILDER guard enforces there is exactly
    one such call site in this file.

    counterparty_contact_id / counterparty_organization_id (BUSINESSDRAFT
    PHASE 3, 22/09/2026): optional, default "" — the free-text trigger this
    function serves never extracts a counterparty, so this preserves exact
    prior behavior when neither is supplied. Added because
    ENTITY_CONTRACTS["deal"] (and, as of Phase 3, the BusinessDraft seam
    every crm_create_deal proposal now passes through) requires one of the
    two — a caller that has already resolved a counterparty (there is none
    today; this is a currently-unused extension point, matching
    origin_lead_id's own precedent above) can supply it here instead of
    building a second payload dict.

    BUG-CRM-BYPASS-OWNER-PRESENCE (live production regression, 01/09/2026):
    owner_id was originally left out of the payload entirely, on the
    assumption that tools/dispatcher.py's "crm_create_deal" case would
    resolve a missing owner_id to the caller's own identity via
    _resolve_authenticated_crm_owner()/core/owner_resolution.py. That
    resolution code never got a chance to run: action_validator.py's
    presence gate (_REQUIRED_PARAMS["crm_create_deal"] = ["name", "domain",
    "owner_id"]) runs BEFORE the dispatcher's per-tool logic and blocks any
    call missing the literal key, independent of whether the dispatcher
    could have filled it in. Every real canary ("צור עסקה בשם X בתחום Y")
    proposed and got approved correctly (proving the deterministic route
    itself works — agent_calls=0, correct canonical tool) but then failed
    at execution with "מי הבעלים? (מזהה record)". Passing the caller's own
    identity.user_id here satisfies the presence gate AND is exactly the
    self-reference value _resolve_authenticated_crm_owner() already
    resolves to a real Profile record ID — never a fabricated or guessed
    record id, never bypassing that resolution/validation logic.
    """
    try:
        enforce("crm_create_deal", identity)
    except ToolDenied as exc:
        logger.warning(
            "[DeterministicCreateDeal] נדחה לפני queue role=%s reason=%s",
            getattr(identity, "role", "unknown"), type(exc).__name__,
        )
        return str(exc)

    owner_self_reference = str(getattr(identity, "user_id", "") or "")

    # BUG-CRM-BYPASS-FINGERPRINT-PARITY: no custom fingerprint_payload here
    # (unlike _queue_deterministic_create_task() above) — propose_action()
    # then computes business_action_fingerprint from this same tool_inputs
    # dict, the exact one tools/dispatcher.py's _validate_execution_proof()
    # recomputes from at execution time. A second, hand-maintained
    # "identity" representation is exactly what broke this twice in
    # production (see core/router/router.py's DeterministicDealParse
    # comment for the full history) — there is nothing here worth diverging
    # from the real payload for, so don't create the divergence at all.
    deal_inputs = {"name": name, "domain": domain, "owner_id": owner_self_reference}
    if origin_lead_id:
        deal_inputs["origin_lead_id"] = origin_lead_id
    if counterparty_contact_id:
        deal_inputs["counterparty_contact_id"] = counterparty_contact_id
    if counterparty_organization_id:
        deal_inputs["counterparty_organization_id"] = counterparty_organization_id

    outcome = _queue_approval_detailed(
        "crm_create_deal",
        deal_inputs,
        chat_id, channel, user_text,
        # BUG-153-style marker (see _queue_deterministic_create_task): identifies
        # this proposal as originating from the deterministic router path for
        # the current turn's inbound text only — never an autonomous Agent
        # tool_use replay.
        trusted_source="deterministic_create_deal",
    )
    return _finalize_deterministic_queue_outcome(
        outcome, chat_id, out_meta, "DeterministicCreateDeal",
        "לא הצלחתי להכניס את העסקה לאישור.",
    )


def _queue_deterministic_link_lead_to_deal(
    lead_id: str, deal_id: str, chat_id: str, channel: str, user_text: str,
    identity, out_meta: dict | None = None,
) -> str:
    """LEAD-DEAL-ASSOCIATION Model B — the ONE function that proposes
    crm_link_lead_to_deal. Mirrors _queue_deterministic_create_deal() above
    exactly (enforce() pre-check, then _queue_approval_detailed() with no
    custom fingerprint_payload, then _finalize_deterministic_queue_outcome())
    — same BUG-CRM-BYPASS-FINGERPRINT-PARITY reasoning applies: nothing here
    is worth diverging from the real {"lead_id", "deal_id"} payload for, so
    don't create a second representation of it. Never calls
    crm_create_deal, never touches ORIGIN_LEAD, never uses generic
    airtable_update — the payload keys are exactly what
    commercial_crm.link_lead_to_deal() expects and tools/dispatcher.py's
    "crm_link_lead_to_deal" case validates."""
    try:
        enforce("crm_link_lead_to_deal", identity)
    except ToolDenied as exc:
        logger.warning(
            "[DeterministicLinkLeadToDeal] נדחה לפני queue role=%s reason=%s",
            getattr(identity, "role", "unknown"), type(exc).__name__,
        )
        return str(exc)

    outcome = _queue_approval_detailed(
        "crm_link_lead_to_deal",
        {"lead_id": lead_id, "deal_id": deal_id},
        chat_id, channel, user_text,
        trusted_source="deterministic_link_lead_to_deal",
    )
    return _finalize_deterministic_queue_outcome(
        outcome, chat_id, out_meta, "DeterministicLinkLeadToDeal",
        "לא הצלחתי להעביר את הקישור לאישור.",
    )


def _resolve_and_queue_lead_deal_link(
    lead_query: str, deal_query: str, chat_id: str, channel: str,
    user_text: str, identity, out_meta: dict | None = None,
) -> str:
    """One-shot resolve-both-then-queue path for the direct NL form
    ("קדם את X לעסקת Y") — resolves the Lead and the Deal by name (read-
    only, lead_deal_link.py), then hands off to
    _queue_deterministic_link_lead_to_deal() exactly like the guided
    flow's final step does. Never writes anything itself; a resolve
    failure (not found / ambiguous) returns the error message and queues
    nothing."""
    from lead_deal_link import resolve_lead_by_query, resolve_deal_by_query
    from tma_api import record_id as _record_id

    lead, err = resolve_lead_by_query(lead_query)
    if lead is None:
        return err
    deal, err = resolve_deal_by_query(deal_query, identity)
    if deal is None:
        return err

    return _queue_deterministic_link_lead_to_deal(
        _record_id(lead, required=True), _record_id(deal, required=True),
        chat_id, channel, user_text, identity, out_meta=out_meta,
    )


def _handle_lead_deal_link_reply(
    state: dict, chat_id: str, channel: str, user_text: str, identity,
    out_meta: dict | None = None,
) -> str:
    """/תקדםליד's guided-flow step handler — the single place that advances
    a parked lead_deal_link session (see session_store.py's
    set_lead_deal_link()/get_lead_deal_link()).

    Two steps only: "awaiting_lead" then "awaiting_deal". A resolve failure
    (not found / ambiguous) keeps the SAME step parked and returns the
    error, so the owner can simply retry with a more precise name — no
    special retry-count bookkeeping, exactly like a normal Q&A. A bare
    cancel word clears the state outright. The final resolve (Deal, on
    "awaiting_deal") clears the state and hands off to
    _queue_deterministic_link_lead_to_deal() — the ONE place that proposes
    crm_link_lead_to_deal, never a second writer path here.
    """
    from session_store import lead_sessions
    from lead_deal_link import resolve_lead_by_query, resolve_deal_by_query
    from tma_api import record_fields as _record_fields, record_id as _record_id
    from airtable_schema import LeadFields

    if user_text.strip().lower() in _CANCEL_WORDS:
        lead_sessions.clear_lead_deal_link(chat_id, channel=channel)
        return "🚫 קידום הליד לעסקה בוטל."

    step = state.get("step")
    if step == "awaiting_lead":
        lead, err = resolve_lead_by_query(user_text)
        if lead is None:
            return err
        lead_name = _record_fields(lead).get(LeadFields.NAME, "")
        lead_sessions.set_lead_deal_link(
            chat_id,
            {"step": "awaiting_deal", "lead_id": _record_id(lead, required=True),
             "lead_name": lead_name},
            channel=channel,
        )
        return f"❓ לאיזו עסקה לקדם את *{lead_name}*?"

    if step == "awaiting_deal":
        deal, err = resolve_deal_by_query(user_text, identity)
        if deal is None:
            return err
        lead_id = state.get("lead_id", "")
        lead_sessions.clear_lead_deal_link(chat_id, channel=channel)
        return _queue_deterministic_link_lead_to_deal(
            lead_id, _record_id(deal, required=True), chat_id, channel,
            user_text, identity, out_meta=out_meta,
        )

    # Corrupted/unrecognized step — fail closed, never loop forever.
    lead_sessions.clear_lead_deal_link(chat_id, channel=channel)
    return "⚠️ קידום הליד לעסקה בוטל עקב מצב לא תקין. אפשר להתחיל מחדש עם /תקדםליד."


def _queue_deterministic_task_update(
    intent: str, user_text: str, chat_id: str, channel: str, identity,
    out_meta: dict | None = None,
) -> str:
    """מנתב כתיבות משימה תלויות-ישות דרך ה-resolver וה-Gateway בלבד."""
    try:
        enforce("airtable_update", identity)
    except ToolDenied as exc:
        logger.warning(
            "[DeterministicTaskUpdate] נדחה לפני queue role=%s reason=%s",
            getattr(identity, "role", "unknown"), type(exc).__name__,
        )
        return str(exc)
    from core.turn_coordinator_runtime import queue_task_request
    query = re.sub(r"^(?:עדכן|שנה|סגור|סיים|complete)\s+משימ(?:ה|ת)\s*", "", user_text, flags=re.I).strip()
    fields = None
    if intent == "update_task":
        match = re.match(r"^(.*?)\s*:\s*(.+)$", query)
        if not match:
            return "נא לציין גם מה לעדכן במשימה."
        query, value = match.groups()
        from airtable_schema import TaskFields
        fields = {TaskFields.DESCRIPTION: value.strip()}
    outcome = queue_task_request(
        intent=intent, scope=getattr(identity, "memory_key", ""), query=query,
        fields=fields,
        queue=lambda tool, payload: _queue_approval_detailed(
            tool, payload, chat_id, channel, user_text,
        ),
        identity=identity,
    )
    return _finalize_deterministic_queue_outcome(
        outcome, chat_id, out_meta, "DeterministicTaskUpdate",
        "לא הצלחתי להעביר את הפעולה לאישור.",
    )


# ══════════════════════════════════════════════════
# Approval Gate Helpers
# ══════════════════════════════════════════════════

# SPEC Preview Content Fix (Site #3) — Contract Chain (10/07/2026) grepped
# airtable_schema.py for every phone/email/internal-identifier-shaped field
# key across all table classes, not just LeadFields. Tables with Hebrew
# schemas (e.g. ContactFields in "אנשי קשר (Contacts)") use "טלפון"/"אימייל"
# as the literal field key Claude passes in tool inputs — the English-only
# set from the original spec draft would silently leave those unmasked.
# "email"/"אימייל" included alongside phone for the same PII reasoning even
# though it wasn't in the original 4; "external_id" added because it's the
# same class of internal dedup/routing key as sender_id/memory_key/tenant_id
# (LeadFields.EXTERNAL_ID — "gmail:<msg_id>", not shown to a human approver).
_SENSITIVE_FIELD_KEYS = {
    "phone", "sender_id", "memory_key", "tenant_id", "external_id",
    "email", "טלפון", "אימייל",
}


def _format_field_value(key: str, value) -> str:
    """מסך שדות רגישים, וחותך ערכים ארוכים בבטחה."""
    if key.lower() in _SENSITIVE_FIELD_KEYS:
        s = str(value)
        return s[:2] + "*" * max(len(s) - 4, 0) + s[-2:] if len(s) > 4 else "****"
    s = str(value)
    if len(s) > 80:
        return s[:80] + "..."
    return s


# BUG-123-FU (approval message rendering): shown when a business-readable
# description cannot be safely built from the tool's inputs — fail closed
# instead of leaking a raw "?" placeholder, tool_name, or internal dict
# repr into user-facing approval text.
_APPROVAL_DESCRIPTION_FALLBACK = "לא הצלחתי להכין תיאור ברור לבקשה הזו. נא לנסח את הבקשה שוב."


def _describe_tool_call(tool_name: str, inputs: dict) -> str:
    """תיאור קריא-לעסק של קריאת כלי, לכפתורי/הודעות אישור.

    BUG-123-FU: לעולם לא חושף tool_name/record_id/contract_id גולמיים
    בטקסט הפונה למשתמש (callback_data של הכפתור, לא הטקסט הגלוי, הוא
    המקום הנכון למזהים טכניים — ראה _queue_approval_detailed_impl()).
    אם אין מספיק מידע עסקי לבנות תיאור אמיתי (טבלה/fields חסרים או
    מעוותים) — נכשל-סגור עם _APPROVAL_DESCRIPTION_FALLBACK, לא עם placeholder
    ("?") שהמשתמש לא יכול להבין ממנו כלום.

    Follow-up UX patch: לעולם לא חושף גם את שם הטבלה הגולמי ב-Airtable
    (רק tool_name/record_id/contract_id כוסו קודם) — כתיבה לטבלת Tasks
    מקבלת ניסוח עסקי משלה ("יצירת משימה"/"עדכון משימה"), וכל השאר נופל
    לניסוח גנרי, שאינו תלוי-טבלה ("הוספת רשומה"/"עדכון רשומה"). הכותרת
    מציינת את הפעולה עצמה, לא את התוכן העסקי — פירוט השדות מיד מתחתיה
    (ללא שינוי) כבר מציג כל שדה עסקי, כולל זה שהיה משוכפל כתצוגה
    מקדימה בכותרת, ולכן הכותרת בכוונה לא חוזרת עליו פעם נוספת.
    """
    if tool_name == "gmail_send_draft":
        return "📧 שלח מייל"
    if tool_name == "calendar_create_event":
        summary = inputs.get("summary")
        if not summary:
            return _APPROVAL_DESCRIPTION_FALLBACK
        start = str(inputs.get("start_time", "") or "")[:16]
        return f"📅 קבע: {summary}" + (f" ב-{start}" if start else "")
    if tool_name in ("airtable_add", "airtable_update"):
        table = inputs.get("table")
        fields = inputs.get("fields")
        if not table or not isinstance(fields, dict) or not fields:
            return _APPROVAL_DESCRIPTION_FALLBACK
        from airtable_schema import Tables
        from core.action_gateway import is_task_table
        icon = "➕" if tool_name == "airtable_add" else "✏️"
        # DIAMOND — BUSINESS FIELDS MIGRATION §7/§8 (06/09/2026): the
        # generic per-field dump below (_format_field_value) shows raw
        # internal enum tokens/field names verbatim — fine for
        # system/infra tables, but never right for a Diamond Deal, where
        # every SELECT field has a real business label and (for a few
        # fields) a separate Hebrew display value. Diamond-only branch,
        # reusing the SAME shared summary builder the completion message
        # uses (core/action_gateway.py) — one source of truth, never a
        # second per-field formatter.
        if table == Tables.DEALS:
            from commercial_completion_ux import deal_field_business_summary
            summary = deal_field_business_summary(fields)
            header = "פתיחת עסקה" if tool_name == "airtable_add" else "עדכון פרטי עסקה"
            return f"{icon} {header}:\n{summary}" if summary else f"{icon} {header}"
        fields_preview = "\n".join(
            f"  • {k}: {_format_field_value(k, v)}" for k, v in fields.items()
        )
        if is_task_table(table):
            header = "יצירת משימה" if tool_name == "airtable_add" else "עדכון משימה"
        else:
            header = "הוספת רשומה" if tool_name == "airtable_add" else "עדכון רשומה"
        # airtable_update: record_id הוא מזהה גולמי ב-Airtable — לעולם לא
        # מוצג בטקסט הפונה למשתמש (BUG-123-FU requirement 3). השדות
        # המשתנים הם התוכן העסקי המשמעותי כאן.
        return f"{icon} {header}:\n{fields_preview}"
    if tool_name == "crm_update_deal":
        # BusinessDraft Phase 4B: a generic Deals update (incl. the Deal
        # enrichment flow) is canonicalized into crm_update_deal before
        # queuing — keep the same label-aware Deal summary the generic
        # Deals branch above shows, via the inverse of the shared field map.
        from commercial_completion_ux import deal_field_business_summary
        from core.commercial_generic_canonicalization import deal_payload_as_airtable_fields
        summary = deal_field_business_summary(deal_payload_as_airtable_fields(inputs))
        return f"✏️ עדכון פרטי עסקה:\n{summary}" if summary else "✏️ עדכון פרטי עסקה"
    if tool_name in ("crm_create_payment_term", "crm_update_payment_term", "crm_create_payment", "crm_update_payment"):
        # BusinessDraft Phase 4B follow-up (live observation, 23/09/2026): none
        # of these four had a pending-approval label here at all -- every one
        # fell through to _APPROVAL_DESCRIPTION_FALLBACK ("לא הצלחתי להכין
        # תיאור ברור..."), which reads as a failure even though a real
        # approval is pending. crm_create_payment_term/crm_create_payment
        # already had this gap pre-Phase-4B (reachable via
        # CommercialCompletionRouter); crm_update_payment_term/crm_update_payment
        # became newly reachable in production the moment a generic Payment
        # Terms/Payments update started canonicalizing here. Same minimal
        # first-field-preview convention core.action_gateway's completion-
        # message fix for the same four tools uses -- one shared helper,
        # not a second summary system.
        from core.action_gateway import _first_field_preview
        if tool_name == "crm_create_payment_term":
            verb, preview = "➕ הוספת תנאי תשלום", str(inputs.get("name") or "").strip()
        elif tool_name == "crm_update_payment_term":
            verb, preview = "✏️ עדכון תנאי תשלום", ""
        elif tool_name == "crm_create_payment":
            amount = inputs.get("amount")
            verb, preview = "➕ יצירת תשלום", (str(amount) if amount not in (None, "") else "")
        else:
            verb, preview = "✏️ עדכון תשלום", ""
        if not preview:
            preview = _first_field_preview(inputs)
        return f"{verb}: {preview}" if preview else verb
    if tool_name == "sheets_append":
        sheet = inputs.get("sheet_name")
        if not sheet:
            return _APPROVAL_DESCRIPTION_FALLBACK
        return f"📊 כתוב ל-{sheet}"
    if tool_name == "crm_create_charge_from_term":
        # BUG-CHARGE-TERM-BYPASS fix requirement #8: the pending-approval
        # text must show enough business context to catch a mistake BEFORE
        # approval — Deal / Billing Term / Base Amount / Rate / Calculated
        # Charge — never just the raw basis_value the user typed (which is
        # NOT the Charge amount; see commercial_crm.describe_charge_from_
        # term_preview()'s own docstring). Fails closed to a bare header
        # (never a fabricated number) if the Deal/Term can't be read here.
        from commercial_crm import describe_charge_from_term_preview
        preview = describe_charge_from_term_preview(
            inputs.get("payment_term_id", ""), inputs.get("deal_id", ""), inputs.get("basis_value"),
        )
        header = "💳 יצירת חיוב מתנאי תשלום"
        return f"{header}:\n{preview}" if preview else header
    # Unknown/uncovered tool — never leak the raw tool_name or an inputs
    # dict repr (could contain internal keys/ids) into user-facing text.
    return _APPROVAL_DESCRIPTION_FALLBACK


def _write_execution_receipt(
    canonical_user_id: str, origin_channel: str, origin_chat_id: str,
    action_id: str, tool_name: str, result: str,
) -> None:
    """
    Stage A: ל-origin_channel שאינו טלגרם — אין נתיב outbound בדוק.
    מתעד ביצוע ב-log בלבד, ללא ניסיון שליחה.
    """
    logger.info(
        "[Approval] origin_channel=%s no outbound (Stage A) | action_id=%s "
        "canonical=%s chat=%s tool=%s result=%.80s",
        origin_channel, action_id, canonical_user_id, origin_chat_id, tool_name, result,
    )


# PA-01 approval-queue failure recovery helpers were mechanically extracted
# to core/approval_queue_recovery.py (structural cleanup, no behavior change).
# Re-imported here so app.py's existing call sites — and the tests that
# reference app._revoke_and_verify_contract / app._orphan_cleanup_failure_
# response — keep resolving them unchanged.
from core.approval_queue_recovery import (  # noqa: E402
    _SAFE_CANCELLED_CONTRACT_STATUSES,
    _revoke_and_verify_contract,
    _cancel_and_verify_pending,
    _orphan_cleanup_failure_response,
)


# TC6 (app.py integrator) — סמן terminal_outcome פנימי-בלבד, נוסף לסמנים
# הקיימים APPROVAL_QUEUE_ERROR / APPROVAL_QUEUE_ORPHANED /
# APPROVAL_QUEUE_NEVER_ATTEMPTED. לעולם לא מעוצב ישירות למשתמש — המפתח
# "message" נושא תמיד את הטקסט הבטוח הקיים בפועל; הסמן הזה נקרא רק
# על-ידי לוגיקת ה-tool-loop (run_agent(), ראו Branch A/Branch B למטה)
# כדי להחליט על בעלות-תשובה, בדיוק כמו שהסמנים הקיימים כבר נקראים
# על-ידי הנהלת-החשבונות של BUG-122 וחיפוש-התוצאה של PA-01.
_APPROVAL_OWNERSHIP_VERIFICATION_FAILED = "APPROVAL_OWNERSHIP_VERIFICATION_FAILED"


def _ownership_for_contract_or_none(gateway, contract_id: str | None):
    """TC6 (app.py integrator): גוזרת את ה-ActionLifecycleResult הקנוני לפי
    contract מדויק, עבור contract_id שהקריאה הזו כבר יודעת שהוא אמיתי (הוא
    זה עתה נוצר/נמצא ע"י propose_action() באותה הפונקציה).

    מחזירה ``None`` — לעולם לא ``ActionLifecycleResult`` מומצא — בכל כשל
    קריאה. קוראים חייבים להתייחס ל-``None`` כ"החזר את הטקסט הבטוח
    כבר-מחושב של הקריאה הזו עצמה, מתויג עם
    ``_APPROVAL_OWNERSHIP_VERIFICATION_FAILED``", לעולם לא כרישיון להמציא
    מצב מחזור-חיים/אישור/ביצוע סינתטי, ולעולם לא כרישיון ליפול בשקט
    לבעלות-תשובה של ה-Agent (עקרון-העיצוב של TC6: אין המצאה, אין
    ברירת-מחדל שקטה ל-Agent, אין סמכות בעלות שנייה ב-app.py).
    """
    try:
        return gateway.reply_ownership_for_contract(contract_id)
    except Exception:
        logger.warning(
            "[ActionGateway] קריאת בעלות TC6 לפי contract מדויק נכשלה "
            "עבור contract=%s.", contract_id, exc_info=True,
        )
        return None


def _queue_approval(tool_name: str, tool_inputs: dict,
                    user_chat_id: str, channel: str, user_text: str = "") -> str:
    """
    שומר פעולה ממתינה ושולח בקשת אישור לowner.
    מחזיר string לmodel: "⏳ ממתין לאישור..."
    Thin wrapper over _queue_approval_detailed() — kept string-returning for
    every existing caller/test that already depends on that contract; the
    raw Agent tool_use loop calls _queue_approval_detailed() directly since
    PA-01 needs the structured outcome, not just the message (see
    docs/architecture/turn-coordinator/PA-01_PLANNING_GATE.md §4.2a —
    planning assumed the Gateway's own result object was already in scope
    at the tool-loop call site; in the real code it is local to this
    function, hence this split).
    """
    return _queue_approval_detailed(tool_name, tool_inputs, user_chat_id, channel, user_text)["message"]


def _queue_approval_detailed(tool_name: str, tool_inputs: dict,
                             user_chat_id: str, channel: str, user_text: str = "",
                             fingerprint_payload: dict | None = None,
                             trusted_source: str = "agent",
                             extra_note: str | None = None,
                             continuation_hint: dict | None = None) -> dict:
    """
    Same behavior as _queue_approval() (see that docstring), but returns a
    structured outcome instead of just the model-facing message:
      {"message": str, "contract_id": str|None, "ok": bool,
       "terminal_outcome": str|None, "action_tool": str, "created_this_turn": bool}

    "created_this_turn" — PA-01 Main Integration Pass follow-up finding —
    is the single most load-bearing key here and is deliberately NOT
    inferred from contract_id truthiness: ActionGateway.propose_action()
    can return a non-None contract_id for a REJECTED/DUPLICATE/PRE-EXISTING
    contract too (existing.status == "pending"/"approved"/"executing"/
    "outcome_unknown" all return GatewayResult(ok=False, contract_id=
    existing.contract_id, ...) — core/action_gateway.py's own propose_action()
    body). A contract_id is therefore evidence a contract EXISTS, never proof
    it was created THIS turn. "created_this_turn" is set True on exactly one
    branch: the final success return below, and only when the underlying
    GatewayResult itself reports ok=True — which propose_action() only ever
    returns immediately after saving a brand-new ActionContract with a fresh
    uuid4() id (verified against that function's own body, not assumed).
    Every other branch — including shadow mode's own success-shaped return
    when the underlying proposal was itself a dedup/rejection that shadow
    mode doesn't block on — sets it False.

    "terminal_outcome" is None only for a genuine successful contract
    creation (created_this_turn=True). Every other branch sets one of two
    values, and the distinction is load-bearing (Codex re-audit of
    818c8a6):

      "APPROVAL_QUEUE_ERROR" — VERIFIED clean. Either provably no contract
      was ever attempted this call (duplicate fingerprint, cross-channel
      duplicate, propose_action()'s own pre-existing-contract dedup, or its
      failure_code="persistence_lookup_failed", which fails before any
      candidate contract is even constructed), or a contract this call
      proved it owns was revoked AND that revocation was independently
      re-verified by exact status (see _revoke_and_verify_contract()).
      contract_id=None here is a confirmed fact, not an assumption.

      "APPROVAL_QUEUE_ORPHANED" — unverified/unattributable. Used whenever
      ownership of any contract_id was never proven for this call (an
      exception from propose_action() itself, a
      failure_code="persistence_failed" acknowledgment-uncertain failure,
      or a canonicalization failure) OR a proven-owned contract's
      revoke/cancel could not be confirmed. contract_id here is either the
      real, proven-owned id (if cleanup on it failed verification) or None
      (if no id was ever attributable to this call at all) — see
      _orphan_cleanup_failure_response()'s own docstring for the exact
      distinction. This is a conservative "cannot verify, do not assume
      clean" state, never a claim that a contract definitely exists.

    ActionGateway's own rejection/dedup/pre-existing-contract paths return a
    real, non-None contract_id alongside APPROVAL_QUEUE_ERROR by design —
    that id points at an EXISTING contract this call did not create (kept
    for telemetry only), which is a different, already-understood situation
    from either of the two above.

    "action_tool" is the CANONICAL tool_name — after resolve_canonical_tool()
    below, the same name used for the fingerprint, the label, the EventBus
    payload, and the ActionGateway contract itself — on every branch,
    including the early-return ones (canonicalization happens once, before
    any of them). Never the pre-canonicalization tool_use block's own name.

    Exception safety: the caller-facing wrapper below this function's `_impl`
    catches any exception from ANY of this function's operations (EventBus,
    fingerprint/dedup lookups, cross-channel dedup, Gateway proposal, owner
    notification) and normalizes it to this exact same 6-key shape — no
    branch here, and no exception escaping this function, ever reaches the
    tool loop as anything other than this dict shape.

    PR #188: blocks re-queuing via executed_action_cache (raw chat_id fingerprint).
    Stage A: also dedupes cross-channel via canonical identity.memory_key.

    BUG-CANONICAL-TOOL-WIRING: resolved here, once, before anything else uses
    tool_name (dedup fingerprint, button label, legacy bus payload, and the
    ActionGateway contract all must agree) — resolving only inside
    propose_action() would leave the legacy bus item and button label
    pointing at the original (e.g. sheets_append) hint while the durable
    contract stores the resolved one (e.g. airtable_add), reintroducing the
    same fingerprint-mismatch class of bug fixed for the post-completion
    callback fallthrough (the button would fall through to a legacy dispatch
    of the wrong tool).

    continuation_hint: DIAMOND PATH nested-entity approval continuation —
    only ever passed by CommercialCompletionRouter's queue() callback when
    the queued create is a nested Contact/Organization (len(session.frames)
    > 1; see commercial_completion_routing.py's _inspect()). A dict with
    "nested_entity"/"return_field"/"nonce" keys, translated below into a
    typed ContinuationRef and attached to the ActionContract itself — never
    a free dict on the contract, never a second persisted copy of session
    state. None (the overwhelming common case) for every other call.
    """
    from core.action_gateway import CanonicalizationError
    try:
        return _queue_approval_detailed_impl(
            tool_name, tool_inputs, user_chat_id, channel, user_text,
            fingerprint_payload=fingerprint_payload,
            trusted_source=trusted_source,
            extra_note=extra_note,
            continuation_hint=continuation_hint,
        )
    except CanonicalizationError as exc:
        # PR2 staging acceptance incident, 29/07/2026: resolve_canonical_call()
        # raises this BEFORE any propose_action()/persistence call is ever
        # made — "no contract exists" is a verified fact here, not a guess,
        # unlike the generic except below. Distinct terminal_outcome so the
        # tool loop's BUG-122 same-turn-mutation accounting (app.py, the
        # _mutating_approvals_this_turn increment) can tell this apart from a
        # real (or merely unverified) queued attempt and NOT consume this
        # turn's one-mutation slot for it — otherwise a legitimate,
        # differently-shaped retry in the same turn (e.g. the model falling
        # back from sheets_append to airtable_add directly) gets wrongly
        # blocked for a slot nothing ever actually occupied. The message is
        # also deliberately specific ("couldn't convert this request") rather
        # than the generic orphan-cleanup wording below, which describes a
        # different failure shape (something WAS queued and cleanup failed)
        # that never applies here.
        logger.error(
            "[Approval] _queue_approval_detailed canonicalization failed: tool=%s reason=%s",
            tool_name, exc,
        )
        # action_tool must stay canonical here too, for the same reason as
        # the generic except below: _impl's own canonicalized local variable
        # is lost when its frame unwinds on this exception — this handler
        # only ever sees ITS OWN parameter, the raw pre-canonicalization
        # name. resolve_canonical_tool() is pure/idempotent, so recomputing
        # it once here is safe and correct.
        try:
            from core.action_gateway import resolve_canonical_tool as _resolve_for_canon_error
            _canonical_tool_name = _resolve_for_canon_error(tool_name, tool_inputs, user_text)
        except Exception:
            _canonical_tool_name = tool_name
        # BusinessDraft Phase 4B: a generic call on Deals/Payment Terms/
        # Payments that can't be represented as its dedicated commercial tool
        # (incl. a legacy-shaped Payment CREATE) carries its own specific,
        # user-safe reason -- same verified "no contract exists" outcome.
        _commercial_message = getattr(exc, "user_message", None)
        return {
            "message": _commercial_message or (
                "❌ לא הצלחתי להמיר את הבקשה הזו לפעולת Airtable תקינה. "
                "נסה לנסח מחדש את הבקשה (למשל בלי לציין Sheets), או פנה "
                "למנהל המערכת אם זה חוזר על עצמו."
            ),
            "contract_id": None, "ok": False,
            "terminal_outcome": "APPROVAL_QUEUE_NEVER_ATTEMPTED",
            "action_tool": _canonical_tool_name, "created_this_turn": False,
        }
    except Exception as exc:
        # Fail-closed, uniform shape (decision 5 in this program's
        # fail-safe-degraded policy, extended here to _queue_approval_detailed
        # itself): any unexpected exception from EventBus/dedup/Gateway/owner-
        # notify is a queue-time failure, never a phantom success, and never
        # a raw exception reaching the tool loop for it to guess a shape from.
        logger.error(
            "[Approval] _queue_approval_detailed unexpected error: tool=%s error_type=%s",
            tool_name, type(exc).__name__, exc_info=True,
        )
        # action_tool must stay canonical in EVERY branch, including this
        # outermost catch-all: _impl's own canonicalized local `tool_name`
        # variable is lost when its frame unwinds on an exception — this
        # handler only ever sees ITS OWN parameter, the raw pre-
        # canonicalization name. resolve_canonical_tool() is pure/idempotent,
        # so recomputing it here (once) is safe and correct even when the
        # exception happened deep inside _impl, after it had already
        # canonicalized internally. Falls back to the raw name (telemetry
        # only) if canonicalization itself is what raised — the one case
        # where "canonical" is genuinely unknowable.
        try:
            from core.action_gateway import resolve_canonical_tool as _resolve_for_cleanup
            _canonical_tool_name = _resolve_for_cleanup(tool_name, tool_inputs, user_text)
        except Exception:
            _canonical_tool_name = tool_name

        # Codex re-audit of 818c8a6 — architectural ruling: this handler has
        # no contract_id proven to belong to THIS call (if it did, the
        # exception would have been handled locally in _impl by one of the
        # ownership-proven cleanup sites below, which never reach here).
        # A fingerprint match cannot substitute for that proof — it would
        # equally match a pre-existing contract from an earlier turn or a
        # concurrently-created one from a different turn, and mutating
        # either would silently interfere with a request this call has no
        # authority over. No lookup, no revoke — the conservative, honest
        # answer is "ownership not established," not "confirmed clean."
        return _orphan_cleanup_failure_response(_canonical_tool_name, None)


_TELEGRAM_CALLBACK_DATA_MAX_BYTES = 64


def _approval_callback_data(
    action: str, action_id: str, contract_id: str | None = None,
) -> str:
    """Build the exact Telegram callback payload without truncating IDs."""
    if action not in ("approve", "reject"):
        raise ValueError(f"unsupported approval callback action: {action}")
    if not action_id:
        raise ValueError("approval callback requires an EventBus action_id")
    payload = f"{action}:{action_id}"
    if contract_id:
        payload += f":{contract_id}"
    payload_bytes = len(payload.encode("utf-8"))
    if payload_bytes > _TELEGRAM_CALLBACK_DATA_MAX_BYTES:
        raise ValueError(
            f"approval callback_data exceeds Telegram limit: "
            f"bytes={payload_bytes} payload={payload!r}"
        )
    return payload


class _DealDraftOutcome:
    """Internal result of :func:`_run_deal_business_draft` -- not a public
    API, never returned outside app.py."""
    __slots__ = ("blocked", "response", "tool_inputs", "draft_ctx")

    def __init__(self, *, blocked: bool, response: dict | None = None,
                 tool_inputs: dict | None = None, draft_ctx: tuple | None = None):
        self.blocked = blocked
        self.response = response
        self.tool_inputs = tool_inputs
        self.draft_ctx = draft_ctx


def _deal_blocked_response(tool_name: str, message: str) -> dict:
    """Same early-exit dict shape every other branch of
    _queue_approval_detailed_impl_body already returns -- no new response
    contract."""
    return {
        "message": message, "contract_id": None, "ok": False,
        "terminal_outcome": "APPROVAL_QUEUE_ERROR",
        "action_tool": tool_name, "created_this_turn": False,
    }


_DEAL_EMPTY_VALUES = (None, "", [], ())


def _run_deal_business_draft(tool_name: str, tool_inputs: dict, identity, channel: str, user_chat_id: str) -> "_DealDraftOutcome":
    """BusinessDraft Phase 3 (Deal Golden Path) -- the single seam body for
    `crm_create_deal`/`crm_update_deal`, called once from inside
    `_queue_approval_detailed_impl` before any dedup/fingerprint layer or
    `ActionGateway.propose_action()` sees the payload. See
    docs/architecture/BUSINESSDRAFT_UX_CONTRACT_FREEZE_20260922.md and the
    Phase 3 implementation plan for the full design rationale -- summary:

      intent -> BusinessDraft CREATE/UPDATE -> Sessions persistence (CAS)
      -> explicit confirm() -> ConfirmedSnapshot -> (this function returns;
      the unchanged ActionGateway/approval/dispatcher/Golden-Writer chain
      takes over from here, exactly as it already does for every other tool)

    Never a second writer, never a second validator: field validation
    reuses core.business_draft.BusinessDraft/CommercialEntityAdapter
    (itself a thin wrapper over commercial_completion.py's existing
    FieldContract machinery); the final write is still, unconditionally,
    commercial_crm.create_deal()/update_deal().
    """
    from core.business_draft import (
        BusinessDraftError, DraftConflictError, DraftOperation,
        create_draft, fields_from_airtable_record,
        fields_from_primitive_create, fields_from_primitive_update,
    )
    from commercial_crm import _valid_record_id
    from tool_registry import enforce, ToolDenied
    from tools.dispatcher import _resolve_authenticated_crm_owner
    from tools.airtable_read_adapter import get_record_fields
    from airtable_schema import Tables
    from core.lead_service import resolve_domain_word
    from session_store import lead_sessions

    entity_type = "deal"
    operation = DraftOperation.CREATE if tool_name == "crm_create_deal" else DraftOperation.UPDATE

    # 1. Authorization first, before any read. The dedicated dispatcher
    # case re-checks this again at dispatch time (defense in depth,
    # unchanged) -- this is the same existing gate, just proven earlier.
    try:
        enforce(tool_name, identity)
    except ToolDenied as exc:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(tool_name, f"❌ {exc}"))

    # 2. Owner canonicalization -- operation-sensitive. CREATE always
    # resolves (owner_id is required by the existing primitive contract).
    # UPDATE resolves ONLY if owner_id was actually supplied -- calling the
    # resolver unconditionally would manufacture an Owner change the caller
    # never asked for, since the resolver treats an absent requested owner
    # as "use the authenticated actor's own Profile".
    raw_owner = tool_inputs.get("owner_id")
    resolved_owner: str | None = None
    if operation is DraftOperation.CREATE or raw_owner not in _DEAL_EMPTY_VALUES:
        resolved_owner, owner_error = _resolve_authenticated_crm_owner(identity, raw_owner)
        if owner_error:
            return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(tool_name, f"❌ {owner_error}"))

    # 3. Split remaining primitive inputs into (completion-field-name-keyed
    # mapped fields, unrecognized keys, raw primitive passthrough kwargs).
    if operation is DraftOperation.CREATE:
        mapped, unrecognized, passthrough_kwargs = fields_from_primitive_create(entity_type, tool_inputs)
    else:
        mapped, unrecognized, passthrough_kwargs = fields_from_primitive_update(entity_type, tool_inputs)
    if unrecognized:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
            tool_name, "❌ שדות לא נתמכים ב-" + tool_name + ": " + ", ".join(sorted(unrecognized)),
        ))

    original_fields: dict | None = None
    if operation is DraftOperation.UPDATE:
        # 4. UPDATE target identity -- fail closed, never guess, never
        # fuzzy-resolve.
        record_id = tool_inputs.get("record_id")
        if not _valid_record_id(record_id):
            return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
                tool_name, "❌ עדכון עסקה דורש מזהה רשומה (record_id) תקין.",
            ))
        # 5. Pre-read the current Deal to build original_fields. Same
        # reader commercial_crm.py already uses identically for this
        # purpose (commercial_crm.py:956). Authorization for this read is
        # the enforce() call above -- crm_update_deal's roles are already
        # treated as internal for Airtable-scope purposes, matching the
        # dedicated dispatcher case's own policy; no new tenant-filtered
        # reader is introduced here.
        try:
            raw = get_record_fields(Tables.DEALS, record_id)
        except Exception as exc:
            logger.warning(
                "[BusinessDraft/Deal] get_record_fields failed record_id=%s: %s",
                _sanitize_id(str(record_id)), exc,
            )
            raw = None
        if not raw:
            return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
                tool_name, "❌ לא נמצאה עסקה עם מזהה הרשומה שסופק.",
            ))
        original_fields = fields_from_airtable_record(entity_type, raw)
        # Normalize the live Domain select value (e.g. "Import") into the
        # same business-canonical representation ("import") BusinessDraft
        # edits use -- otherwise an unchanged Domain looks like a delta.
        # Reuses the existing canonicalizer; no new mapping table.
        if original_fields.get("domain"):
            canonical_domain = resolve_domain_word(str(original_fields["domain"]))
            if canonical_domain:
                original_fields["domain"] = canonical_domain

        # 6. UPDATE empty-value handling: an explicitly-supplied empty
        # value on a MAPPED field has no canonical BusinessDraft "explicit
        # clear" representation yet (build_update_payload()'s delta logic
        # can only express "changed to a new value") -- fail closed rather
        # than silently treat it as "unchanged" (which would silently drop
        # the caller's requested clear) or as "omit" (same problem).
        cleared_fields = sorted(
            name for name, value in mapped.items() if value in _DEAL_EMPTY_VALUES
        )
        if cleared_fields:
            return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
                tool_name,
                "❌ ניקוי מפורש (ערך ריק) של שדה עדיין לא נתמך במסלול הזה: "
                + ", ".join(cleared_fields),
            ))
    else:
        # CREATE: empty optional values are simply omitted -- there is no
        # existing value to "clear".
        mapped = {k: v for k, v in mapped.items() if v not in _DEAL_EMPTY_VALUES}

    if resolved_owner is not None:
        mapped["owner"] = resolved_owner

    # 7. Build entirely in memory first -- every .set_field() call reuses
    # CommercialEntityAdapter/FieldContract.validate_value(), never a
    # second validator. Persist only ONCE the draft is fully populated.
    # .set_field() can raise either core.business_draft.BusinessDraftError
    # (BusinessDraft's own guards) or commercial_completion.CompletionError
    # (the underlying field-contract validation it wraps, e.g.
    # InvalidValueError/UnknownFieldError) -- both are genuine field
    # validation failures and must fail closed the same way, never bubble
    # up as an unhandled exception (which would be misclassified by the
    # outer _queue_approval_detailed() catch as an ambiguous/orphaned
    # failure instead of a clean, specific validation error).
    from commercial_completion import CompletionError
    try:
        draft = create_draft(
            entity_type=entity_type, operation=operation, tenant_id=identity.tenant_id,
            actor_role=identity.role, actor_user_id=identity.memory_key,
            source_channel=channel, sender=user_chat_id, original_fields=original_fields,
        )
        for field_name, value in mapped.items():
            draft = draft.set_field(field_name, value)
    except (BusinessDraftError, CompletionError) as exc:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(tool_name, f"❌ {exc}"))

    try:
        persisted_draft = lead_sessions.create_business_draft(user_chat_id, draft, channel=channel)
    except DraftConflictError:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
            tool_name, "⏳ יש כבר טיוטת עסקה ממתינה לביצוע עבורך. יש לפתור אותה קודם.",
        ))

    # 8. Confirm + persist CONFIRMED via the REAL CAS transition -- use the
    # object Sessions actually returns (stored_confirmed), never the
    # pre-save confirmed_draft/pre-confirm persisted_draft, for anything
    # downstream (cleanup ownership below depends on this being exact).
    # (confirm() itself raises BusinessDraftError -- caught below -- if an
    # UPDATE's delta payload is empty; no separate pre-check needed.)
    try:
        confirmed_draft, snapshot = persisted_draft.confirm()
    except BusinessDraftError as exc:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(tool_name, f"❌ {exc}"))

    stored_confirmed = lead_sessions.save_business_draft(
        user_chat_id, confirmed_draft, expected_version=persisted_draft.idempotency_key, channel=channel,
    )

    # 9. Merge the verified-safe raw primitive passthrough kwargs on top of
    # the adapter-derived canonical payload -- never compared across the
    # primitive/completion-field-name namespaces (see
    # core.business_draft._split_primitive_inputs()'s own docstring for
    # why that comparison would be unsafe).
    final_tool_inputs = {**passthrough_kwargs, **stored_confirmed.snapshot.tool_inputs}

    draft_ctx = (
        user_chat_id, entity_type, stored_confirmed.idempotency_key,
        stored_confirmed.snapshot.confirmed_at, identity,
    )
    return _DealDraftOutcome(blocked=False, tool_inputs=final_tool_inputs, draft_ctx=draft_ctx)


def _finalize_deal_draft_cleanup(draft_ctx: tuple, result: dict, channel: str) -> None:
    """BusinessDraft Phase 3 -- delete the CONFIRMED Deal draft THIS attempt
    created, but only once `_queue_approval_detailed_impl_body`'s own final
    PUBLIC outcome is determinate (never depends on an internal
    ActionGateway `failure_code`, which isn't reliably present at this
    level), and only if the stored slot still matches exactly what this
    attempt wrote -- never touches a draft this attempt doesn't own (e.g.
    an unrelated pre-existing CONFIRMED slot). Best-effort: any failure
    here just leaves the slot in place, surfacing as a fail-closed
    DraftConflictError on the next attempt rather than silent data loss.
    """
    sender, entity_type, idempotency_key, confirmed_at, identity = draft_ctx
    if result.get("terminal_outcome") == "APPROVAL_QUEUE_ORPHANED":
        return  # acknowledgement-uncertain -- retain as a fail-closed retry guard

    from session_store import lead_sessions
    try:
        stored = lead_sessions.load_business_draft(
            sender, entity_type, tenant_id=identity.tenant_id,
            actor_user_id=identity.memory_key, source_channel=channel, channel=channel,
        )
        if (
            stored is not None
            and stored.idempotency_key == idempotency_key
            and stored.snapshot is not None
            and stored.snapshot.confirmed_at == confirmed_at
        ):
            lead_sessions.delete_business_draft(sender, entity_type, channel=channel)
    except Exception as exc:
        logger.warning(
            "[BusinessDraft/Deal] cleanup failed sender=%s entity_type=%s: %s",
            _sanitize_id(sender), entity_type, exc,
        )


_COMMERCIAL_DRAFT_CREATE_TOOLS = frozenset({"crm_create_payment_term", "crm_create_charge_payment"})


def _run_commercial_draft(entity_type: str, tool_name: str, tool_inputs: dict, identity, channel: str, user_chat_id: str) -> "_DealDraftOutcome":
    """BUSINESSDRAFT PHASE 4A (PaymentTerm/Payment) -- the seam body for
    `crm_create_payment_term`/`crm_update_payment_term`/
    `crm_create_charge_payment`/`crm_update_payment`, called once from
    inside `_queue_approval_detailed_impl` before any dedup/fingerprint
    layer or `ActionGateway.propose_action()` sees the payload. Mirrors
    `_run_deal_business_draft`'s Phase 3 CREATE+UPDATE shape exactly
    (BusinessDraft CREATE/UPDATE -> Sessions persistence (CAS) -> confirm()
    -> ConfirmedSnapshot) -- kept as a SEPARATE function rather than a
    generalized Deal helper so the runtime-verified Deal path is never
    touched by this change. Neither Payment Term nor Payment has an owner
    field or a Domain select field, so this omits Deal's owner-resolution
    and domain-canonicalization steps entirely (they do not apply here).

    `crm_create_charge_payment` is `model_exposed=False` -- it is never
    called directly by the Agent tool_use loop. It reaches this seam only
    via CommercialCompletionRouter's `_inspect()`/finalize step (its own
    `self._queue(tool, inputs)` callback resolves to `_queue_approval_
    detailed`, which always calls `_queue_approval_detailed_impl` --
    unconditionally, regardless of whether the call originated from a model
    tool_use event or from the completion router's own internal finalize).
    That is the exact same route Deal CREATE already takes today
    (MUTATION_TOOLS["deal"] == "crm_create_deal", also model-exposed and
    also DIAMOND-reachable) -- this is not a new pattern, just the second
    entity to use it. `crm_create_payment` (the legacy, flat writer) is
    deliberately absent from `_COMMERCIAL_DRAFT_CREATE_TOOLS` below and
    from `commercial_completion_routing.MUTATION_TOOLS` -- it is a
    separately-classified legacy/compatibility surface, untouched, never
    the BusinessDraft "payment" CREATE binding (see
    ENTITY_CONTRACTS["payment"]'s own "unresolved_rules" note and
    test_business_draft_phase4_payment.py's routing-reachability checks).
    """
    from core.business_draft import (
        BusinessDraftError, DraftConflictError, DraftOperation,
        create_draft, fields_from_airtable_record,
        fields_from_primitive_create, fields_from_primitive_update,
    )
    from commercial_crm import _valid_record_id
    from tool_registry import enforce, ToolDenied
    from tools.airtable_read_adapter import get_record_fields
    from airtable_schema import Tables
    from session_store import lead_sessions
    from commercial_completion import CompletionError

    _commercial_draft_tables = {"payment_term": Tables.PAYMENT_TERMS, "payment": Tables.PAYMENTS}
    operation = DraftOperation.CREATE if tool_name in _COMMERCIAL_DRAFT_CREATE_TOOLS else DraftOperation.UPDATE

    # 1. Authorization first, before any read -- same role gate the
    # dedicated dispatcher case re-checks at dispatch time (defense in
    # depth, unchanged).
    try:
        enforce(tool_name, identity)
    except ToolDenied as exc:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(tool_name, f"❌ {exc}"))

    # 2. Split primitive inputs into (mapped completion fields, unrecognized
    # keys, raw passthrough kwargs). Neither entity has any passthrough
    # kwargs today (every Golden-Writer-accepted CREATE/UPDATE key has a
    # completion field equivalent) -- passthrough_kwargs is always empty
    # here, kept only for shape parity with the Deal seam / a future entry.
    if operation is DraftOperation.CREATE:
        mapped, unrecognized, passthrough_kwargs = fields_from_primitive_create(entity_type, tool_inputs)
    else:
        mapped, unrecognized, passthrough_kwargs = fields_from_primitive_update(entity_type, tool_inputs)
    if unrecognized:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
            tool_name, "❌ שדות לא נתמכים ב-" + tool_name + ": " + ", ".join(sorted(unrecognized)),
        ))

    original_fields: dict | None = None
    if operation is DraftOperation.UPDATE:
        # 3. UPDATE target identity -- fail closed, never guess.
        record_id = tool_inputs.get("record_id")
        if not _valid_record_id(record_id):
            return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
                tool_name, "❌ עדכון דורש מזהה רשומה (record_id) תקין.",
            ))
        # 4. Pre-read the current record to build original_fields. Same
        # reader Deal's seam uses; authorization for this read is the
        # enforce() role check above (matches Deal's existing posture
        # exactly -- tenant scope is re-checked at actual dispatch time by
        # the dedicated crm_update_payment_term/crm_update_payment
        # dispatcher case, same as Deal's crm_update_deal case).
        table = _commercial_draft_tables[entity_type]
        try:
            raw = get_record_fields(table, record_id)
        except Exception as exc:
            logger.warning(
                "[BusinessDraft/%s] get_record_fields failed record_id=%s: %s",
                entity_type, _sanitize_id(str(record_id)), exc,
            )
            raw = None
        if not raw:
            return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
                tool_name, "❌ לא נמצאה רשומה עם מזהה הרשומה שסופק.",
            ))
        original_fields = fields_from_airtable_record(entity_type, raw)

        # 5. UPDATE empty-value handling: same fail-closed boundary as
        # Deal's seam -- an explicit clear on a mapped field has no
        # canonical BusinessDraft representation yet.
        cleared_fields = sorted(
            name for name, value in mapped.items() if value in _DEAL_EMPTY_VALUES
        )
        if cleared_fields:
            return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
                tool_name,
                "❌ ניקוי מפורש (ערך ריק) של שדה עדיין לא נתמך במסלול הזה: "
                + ", ".join(cleared_fields),
            ))
    else:
        # CREATE: empty optional values are simply omitted -- there is no
        # existing value to "clear" (same as Deal's CREATE branch).
        mapped = {k: v for k, v in mapped.items() if v not in _DEAL_EMPTY_VALUES}

    # 6. Build entirely in memory first -- .set_field() reuses
    # CommercialEntityAdapter/FieldContract.validate_value(), never a second
    # validator. Persist only once fully populated.
    try:
        draft = create_draft(
            entity_type=entity_type, operation=operation, tenant_id=identity.tenant_id,
            actor_role=identity.role, actor_user_id=identity.memory_key,
            source_channel=channel, sender=user_chat_id, original_fields=original_fields,
        )
        for field_name, value in mapped.items():
            draft = draft.set_field(field_name, value)
    except (BusinessDraftError, CompletionError) as exc:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(tool_name, f"❌ {exc}"))

    try:
        persisted_draft = lead_sessions.create_business_draft(user_chat_id, draft, channel=channel)
    except DraftConflictError:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(
            tool_name, "⏳ יש כבר טיוטה ממתינה מסוג זה עבורך. יש לפתור אותה קודם.",
        ))

    # 7. Confirm + persist CONFIRMED via the real CAS transition -- use the
    # object Sessions actually returns for everything downstream.
    try:
        confirmed_draft, snapshot = persisted_draft.confirm()
    except BusinessDraftError as exc:
        return _DealDraftOutcome(blocked=True, response=_deal_blocked_response(tool_name, f"❌ {exc}"))

    stored_confirmed = lead_sessions.save_business_draft(
        user_chat_id, confirmed_draft, expected_version=persisted_draft.idempotency_key, channel=channel,
    )

    # 8. Merge verified-safe passthrough kwargs on top of the
    # adapter-derived canonical payload (always empty today -- see step 2).
    final_tool_inputs = {**passthrough_kwargs, **stored_confirmed.snapshot.tool_inputs}

    draft_ctx = (
        user_chat_id, entity_type, stored_confirmed.idempotency_key,
        stored_confirmed.snapshot.confirmed_at, identity,
    )
    return _DealDraftOutcome(blocked=False, tool_inputs=final_tool_inputs, draft_ctx=draft_ctx)


_COMMERCIAL_DRAFT_TOOLS = (
    "crm_create_payment_term", "crm_update_payment_term",
    "crm_create_charge_payment", "crm_update_payment",
)
_COMMERCIAL_DRAFT_ENTITY_FOR_TOOL = {
    "crm_create_payment_term": "payment_term",
    "crm_update_payment_term": "payment_term",
    "crm_create_charge_payment": "payment",
    "crm_update_payment": "payment",
}


def _queue_approval_detailed_impl(tool_name: str, tool_inputs: dict,
                                  user_chat_id: str, channel: str, user_text: str = "",
                                  fingerprint_payload: dict | None = None,
                                  trusted_source: str = "agent",
                                  extra_note: str | None = None,
                                  continuation_hint: dict | None = None) -> dict:
    """BusinessDraft Phase 3 (Deal Golden Path) seam — see
    docs/architecture/BUSINESSDRAFT_UX_CONTRACT_FREEZE_20260922.md and the
    Phase 3 plan. This is the SINGLE universal choke point every Deal
    mutation proposal converges on (deterministic completion router, raw
    Agent tool_use loop, and the dead _queue_deterministic_create_deal()) —
    so it is the one place a `crm_create_deal`/`crm_update_deal` proposal is
    routed through a persisted, confirmed BusinessDraft before ANY dedup/
    fingerprint layer or ActionGateway.propose_action() sees its payload.
    Every other tool's behavior is byte-for-byte unchanged; `identity` is
    resolved one step earlier than before (a pure, tool-independent lookup)
    purely so the Deal hook below can use it.

    BusinessDraft Phase 4B: resolve_canonical_call() below also turns a
    generic airtable_add/airtable_update on Deals/Payment Terms/Payments into
    its dedicated crm_* tool + primitive payload (or fails closed with
    CommercialCanonicalizationError), so a generic commercial request enters
    the SAME Deal / PaymentTerm / Payment seams below -- there is no separate
    generic draft lifecycle, and the generic origin is irrelevant from here on.
    """
    from core.action_gateway import complete_task_proposal, resolve_canonical_call
    tool_name, tool_inputs = resolve_canonical_call(
        tool_name, tool_inputs, user_text
    )
    identity = resolve_identity(channel, user_chat_id)
    # Task Golden Writer Gate 1: verify model-supplied links, derive a missing
    # Title from trusted context (Diamond), and only then — if no Title can be
    # derived — raise TaskCanonicalizationError, which _queue_approval_detailed()'s
    # CanonicalizationError handler turns into "ask for the title only", before
    # any dedup/EventBus/ActionContract. A completed payload drops the caller's
    # fingerprint_payload (same precedent as the Deal hook below).
    _completed_inputs = complete_task_proposal(
        tool_name, tool_inputs, trusted_source=trusted_source,
        identity=identity, user_text=user_text,
    )
    if _completed_inputs is not tool_inputs:
        tool_inputs = _completed_inputs
        fingerprint_payload = None

    _deal_draft_ctx = None
    if tool_name in ("crm_create_deal", "crm_update_deal"):
        _deal_result = _run_deal_business_draft(
            tool_name, tool_inputs, identity, channel, user_chat_id
        )
        if _deal_result.blocked:
            return _deal_result.response
        tool_inputs = _deal_result.tool_inputs
        # BUG-CRM-BYPASS-FINGERPRINT-PARITY precedent: never let a stale
        # caller-supplied fingerprint_payload diverge from the canonical
        # tool_inputs ActionGateway is about to fingerprint and dispatch.
        fingerprint_payload = None
        _deal_draft_ctx = _deal_result.draft_ctx
    elif tool_name in _COMMERCIAL_DRAFT_TOOLS:
        # BUSINESSDRAFT PHASE 4 (PaymentTerm/Payment) -- same choke point,
        # same invariants as the Deal hook immediately above, kept as its
        # own branch so Deal's is never touched.
        _commercial_result = _run_commercial_draft(
            _COMMERCIAL_DRAFT_ENTITY_FOR_TOOL[tool_name], tool_name, tool_inputs, identity, channel, user_chat_id
        )
        if _commercial_result.blocked:
            return _commercial_result.response
        tool_inputs = _commercial_result.tool_inputs
        fingerprint_payload = None
        _deal_draft_ctx = _commercial_result.draft_ctx

    result = _queue_approval_detailed_impl_body(
        tool_name, tool_inputs, user_chat_id, channel, user_text,
        fingerprint_payload, trusted_source, extra_note, continuation_hint,
        identity,
    )

    if _deal_draft_ctx is not None:
        _finalize_deal_draft_cleanup(_deal_draft_ctx, result, channel)

    return result


def _queue_approval_detailed_impl_body(tool_name: str, tool_inputs: dict,
                                  user_chat_id: str, channel: str, user_text: str = "",
                                  fingerprint_payload: dict | None = None,
                                  trusted_source: str = "agent",
                                  extra_note: str | None = None,
                                  continuation_hint: dict | None = None,
                                  identity: "Identity | None" = None) -> dict:
    # DIAMOND PATH nested-entity approval continuation — see
    # _queue_approval_detailed()'s docstring. Built once, passed to
    # propose_action() below (whichever mode branch runs), attached
    # directly on the ActionContract it produces.
    continuation_ref = None
    if continuation_hint is not None:
        from commercial_completion import ContinuationRef
        continuation_ref = ContinuationRef.for_commercial_completion(
            session_key=user_chat_id,
            channel=channel,
            nested_entity=continuation_hint.get("nested_entity", ""),
            return_field=continuation_hint.get("return_field", ""),
            nonce=continuation_hint.get("nonce", ""),
        )

    from event_bus import bus, executed_action_cache, pending
    fp = executed_action_cache.compute(user_chat_id, tool_name, tool_inputs)
    if executed_action_cache.is_recently_executed(fp):
        logger.warning(
            f"[Approval] duplicate fingerprint blocked: {fp[:8]} | {tool_name} | user={_sanitize_id(user_chat_id)}"
        )
        return {
            "message": f"⚠️ פעולה זו כבר בוצעה לאחרונה ({tool_name}). כפילות נחסמה.",
            "contract_id": None, "ok": False, "terminal_outcome": "APPROVAL_QUEUE_ERROR",
            "action_tool": tool_name, "created_this_turn": False,
        }

    # Stage A: canonical dedup — אותה זהות עסקית מ-channel שני
    existing = bus.find_pending_by_business_fingerprint(
        canonical_user_id=identity.memory_key,
        tool_name=tool_name,
        normalized_inputs=tool_inputs,
    )
    if existing:
        origin = existing.get("origin_channel") or existing.get("payload", {}).get("origin_channel", "")
        logger.info(
            f"[Approval] cross-channel duplicate suppressed | {existing['action_id']} "
            f"| canonical={identity.memory_key} | tool={tool_name}"
        )
        return {
            "message": f"⏳ הפעולה כבר ממתינה לאישור הבעלים{' (מ-' + origin + ')' if origin else ''}.",
            "contract_id": None, "ok": False, "terminal_outcome": "APPROVAL_QUEUE_ERROR",
            "action_tool": tool_name, "created_this_turn": False,
        }

    label     = _describe_tool_call(tool_name, tool_inputs)

    # Stage B (shadow mode): ActionGateway ב-FEATURE_ACTION_GATEWAY=false.
    # propose_action רושם contract ל-ledger ולמעקב — לא חוסם את המסלול הקיים.
    # כאשר הדגל פעיל: GatewayResult(ok=False) יחזיר כאן ויפסיק את הזרימה.
    from feature_flags import is_enabled as _flag
    _gw_result = None  # PA-01: keep defined even if the shadow-mode try/except below never assigns it
    if _flag("FEATURE_ACTION_GATEWAY"):
        from core.action_gateway import (
            action_gateway as _gw,
            build_approval_lifecycle_result,
        )
        tenant_id = getattr(identity, "tenant_id", "boss_hq")
        _gw_result = _gw.propose_action(
            tenant_id=tenant_id,
            canonical_user_id=identity.memory_key,
            tool_name=tool_name,
            tool_inputs=tool_inputs,
            origin_channel=channel,
            origin_chat_id=user_chat_id,
            requires_approval=True,
            identity=identity,
            trusted_source=trusted_source,
            user_text=user_text,
            fingerprint_payload=fingerprint_payload,
            continuation_ref=continuation_ref,
        )
        if not _gw_result.ok:
            logger.info(
                "[ActionGateway] propose blocked: %s | contract=%s",
                _gw_result.reason, _gw_result.contract_id,
            )
            if _gw_result.failure_code == "persistence_failed":
                # Codex re-audit of 818c8a6, P1-3: self._ledger.save()
                # raising does not prove the durable write never landed —
                # ActionGateway gives no explicit "definitely not written"
                # signal for this failure_code (unlike persistence_lookup_
                # failed below, which fails BEFORE any candidate contract is
                # even constructed). No contract_id was returned either, so
                # ownership cannot be proven — no cleanup attempt is possible,
                # and this must not claim verified-clean.
                return {
                    "message": _gw_result.user_message or f"⏳ {_gw_result.reason}",
                    "contract_id": None, "ok": False,
                    "terminal_outcome": "APPROVAL_QUEUE_ORPHANED",
                    "action_tool": tool_name, "created_this_turn": False,
                }
            if _gw_result.failure_code == "existing_pending_blocks_agent":
                _pending_lifecycle = build_approval_lifecycle_result(
                    _gw.find_contract(_gw_result.contract_id),
                    canonical_state="pending_conflict",
                )
                # TC6 (app.py integrator) — rollback fix: הקרנת-הבעלות
                # הקנונית לפי contract מדויק מופעלת רק כש-
                # FEATURE_SINGLE_SPEAKER_APPROVAL_UX פעיל. כשהדגל כבוי, ה-
                # producer חייב לשמר את ההתנהגות המדויקת שהייתה לפני TC6 —
                # כשל קריאת-בעלות אסור שישנה ok/created_this_turn/
                # terminal_outcome, ואסור שיפיק APPROVAL_OWNERSHIP_
                # VERIFICATION_FAILED — אחרת דגל כבוי כבר לא שומר על
                # רולבק אמיתי.
                if _flag("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
                    _action_lifecycle_result = _ownership_for_contract_or_none(
                        _gw, _gw_result.contract_id,
                    )
                    if _action_lifecycle_result is None:
                        # Branch B: contract אמיתי (הידוע-כאמיתי — _pending_
                        # lifecycle כבר נבנה ממנו למעלה) נגע ב-turn הזה, אך
                        # סמכות-הבעלות עצמה לא ניתנה לאישור. לא משתמשים כאן
                        # ב-_orphan_cleanup_failure_response() — הניסוח שלה
                        # ("אירעה שגיאה בעת ניסיון לבטל בקשת אישור") שגוי
                        # סמנטית למקרה הזה (שום דבר מעולם לא בוטל). מחזירים
                        # את אותו טקסט ישן כבר-מחושב וכבר-בטוח
                        # (safe_user_message) יחד עם סמן terminal_outcome
                        # פנימי-בלבד, כדי שה-tool loop (run_agent()) יזהה זאת
                        # כ-"turn מתואם של אישור, בעלות לא-ניתנת-לאימות" ויכשל
                        # בסגירה לפני סבב Agent נוסף — לעולם לא
                        # ActionLifecycleResult מומצא, לעולם לא
                        # reply_owner="gateway" מומצא, לעולם לא נפילה שקטה
                        # לבעלות Agent.
                        return {
                            "message": _pending_lifecycle.safe_user_message,
                            "contract_id": _gw_result.contract_id,
                            "ok": False,
                            "terminal_outcome": _APPROVAL_OWNERSHIP_VERIFICATION_FAILED,
                            "action_tool": tool_name,
                            "created_this_turn": False,
                            "owner_notified": False,
                            "final_response_count": 1,
                        }
                    return {
                        "message": _pending_lifecycle.safe_user_message,
                        "contract_id": _gw_result.contract_id,
                        "ok": False,
                        "terminal_outcome": "APPROVAL_QUEUE_ERROR",
                        "action_tool": tool_name,
                        "created_this_turn": False,
                        "owner_notified": False,
                        "reply_owner": _action_lifecycle_result.reply_owner,
                        "lifecycle_result": _pending_lifecycle,
                        "action_lifecycle_result": _action_lifecycle_result,
                        "final_response_count": 1,
                    }
                # דגל כבוי — התנהגות legacy מדויקת, ללא הקרנת-בעלות חדשה.
                return {
                    "message": _pending_lifecycle.safe_user_message,
                    "contract_id": _gw_result.contract_id,
                    "ok": False,
                    "terminal_outcome": "APPROVAL_QUEUE_ERROR",
                    "action_tool": tool_name,
                    "created_this_turn": False,
                    "owner_notified": False,
                    "reply_owner": "gateway",
                    "lifecycle_result": _pending_lifecycle,
                    "final_response_count": 1,
                }
            # BUG-162: this is the generic ok=False fallback — it is what
            # actually fires for BUG-153's "business action already
            # rejected" block (and every other dedup/pending/approved/
            # executing/completed contract found by propose_action()), not
            # just the two failure_codes special-cased above. It was
            # missing "reply_owner"/"lifecycle_result" entirely, so the
            # single-speaker override at the tool-use loop's "_gateway_
            # owned" lookup (searches tool_results_log for reply_owner==
            # "gateway") could never match this branch — regardless of
            # FEATURE_SINGLE_SPEAKER_APPROVAL_UX's value, since the signal
            # it depends on was never produced here. Verified in production
            # (07/08/2026): the flag was already true and the Agent still
            # spoke in a gateway-owned turn — this branch, not the flag,
            # was the actual gap. Fixed the same way as the sibling
            # existing_pending_blocks_agent branch immediately above: build
            # the real lifecycle result when a contract_id is present (the
            # common case for every reason that reaches here) and mark
            # reply_owner="gateway" — never leave it unset when a real,
            # canonical Gateway-authored outcome exists to point to.
            _generic_contract_id = getattr(_gw_result, "contract_id", None)
            _generic_found_contract = (
                _gw.find_contract(_generic_contract_id) if _generic_contract_id else None
            )
            # Defensive: only build a lifecycle result (and claim
            # reply_owner="gateway") when the contract was actually found —
            # a contract_id with no matching record (should not happen in
            # practice; same synchronous call that just returned it) must
            # not fall back to build_approval_lifecycle_result(None, ...)'s
            # "no_contract" wording, which would misdescribe a real
            # rejected/pending/completed contract as if none existed.
            _generic_lifecycle = (
                build_approval_lifecycle_result(_generic_found_contract, repeated=True)
                if _generic_found_contract else None
            )
            # TC6 (app.py integrator): כשקיים contract אמיתי, סמכות-הבעלות
            # הקנונית נגזרת לפי contract מדויק — לעולם לא
            # reply_owner="gateway" מוצפן-קשיח באופן עצמאי — אבל רק כש-
            # FEATURE_SINGLE_SPEAKER_APPROVAL_UX פעיל (תיקון-רולבק): כשהדגל
            # כבוי, ה-producer חייב לשמר את ההתנהגות המדויקת שהייתה לפני
            # TC6 (reply_owner="gateway" מוצפן-קשיח, ללא ניסיון הקרנה, ללא
            # APPROVAL_OWNERSHIP_VERIFICATION_FAILED אפשרי) — אחרת כשל
            # קריאת-בעלות יכול לשנות ok/created_this_turn גם כשהדגל כבוי,
            # מה שמפר את דרישת הרולבק.
            _generic_action_lifecycle_result = None
            if _generic_lifecycle and _flag("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
                _generic_action_lifecycle_result = _ownership_for_contract_or_none(
                    _gw, _generic_contract_id,
                )
                if _generic_action_lifecycle_result is None:
                    # Branch B: אותו כלל fail-closed כמו בענפי
                    # existing_pending_blocks_agent למעלה — קיים contract
                    # מאומת (_generic_found_contract), אך סמכות-הבעלות עצמה
                    # לא ניתנה לאישור. לעולם לא להמציא, לעולם לא ליפול
                    # לבעלות Agent, לעולם לא _orphan_cleanup_failure_
                    # response() (ניסוח שגוי למקרה הזה — ראו ההערה
                    # המפורטת למעלה). משתמשת חוזרת באותו
                    # _generic_lifecycle.safe_user_message כבר-מחושב
                    # וכבר-בטוח.
                    return {
                        "message": _generic_lifecycle.safe_user_message,
                        "contract_id": _generic_contract_id,
                        "ok": False,
                        "terminal_outcome": _APPROVAL_OWNERSHIP_VERIFICATION_FAILED,
                        "action_tool": tool_name,
                        "created_this_turn": False,
                        "owner_notified": False,
                        "final_response_count": 1,
                    }
            return {
                "message": (
                    _generic_lifecycle.safe_user_message if _generic_lifecycle
                    else _gw_result.user_message or f"⏳ {_gw_result.reason}"
                ),
                # contract_id, if present (dedup/pending/approved/executing
                # found, or persistence_lookup_failed which never attempts a
                # save at all), points at an EXISTING contract this call did
                # NOT create, or is None because nothing was ever attempted —
                # both are verified, not guessed. Kept here for telemetry
                # only; created_this_turn=False is what actually gates row 2.
                "contract_id": _generic_contract_id,
                "ok": False, "terminal_outcome": "APPROVAL_QUEUE_ERROR",
                "action_tool": tool_name, "created_this_turn": False,
                **({
                    "owner_notified": False,
                    "reply_owner": (
                        _generic_action_lifecycle_result.reply_owner
                        if _generic_action_lifecycle_result is not None
                        # דגל כבוי — התנהגות legacy מדויקת.
                        else "gateway"
                    ),
                    "lifecycle_result": _generic_lifecycle,
                    **(
                        {"action_lifecycle_result": _generic_action_lifecycle_result}
                        if _generic_action_lifecycle_result is not None else {}
                    ),
                    "final_response_count": 1,
                } if _generic_lifecycle else {}),
            }
    else:
        # Shadow mode records proposals without enforcement, except for the
        # canonical BUG-122 boundary shared by both gateway modes.
        try:
            from core.action_gateway import (
                action_gateway as _gw,
                build_approval_lifecycle_result,
            )
            tenant_id = getattr(identity, "tenant_id", "boss_hq")
            _gw_result = _gw.propose_action(
                tenant_id=tenant_id,
                canonical_user_id=identity.memory_key,
                tool_name=tool_name,
                tool_inputs=tool_inputs,
                origin_channel=channel,
                origin_chat_id=user_chat_id,
                requires_approval=True,
                identity=identity,
                trusted_source=trusted_source,
                user_text=user_text,
                fingerprint_payload=fingerprint_payload,
                continuation_ref=continuation_ref,
            )
            if _gw_result.failure_code == "persistence_lookup_failed":
                # Structurally provable clean: this failure happens on the
                # very FIRST operation of propose_action(), before any
                # candidate contract is even constructed (core/action_
                # gateway.py's own propose_action() body) — genuinely
                # verified, not assumed.
                return {
                    "message": _gw_result.user_message or f"❌ {_gw_result.reason}",
                    "contract_id": None, "ok": False, "terminal_outcome": "APPROVAL_QUEUE_ERROR",
                    "action_tool": tool_name, "created_this_turn": False,
                }
            if _gw_result.failure_code == "existing_pending_blocks_agent":
                _pending_lifecycle = build_approval_lifecycle_result(
                    _gw.find_contract(_gw_result.contract_id),
                    canonical_state="pending_conflict",
                )
                # TC6 (app.py integrator) — אותו תיקון כמו הענף התאום ב-
                # מצב enforce למעלה: סמכות-הבעלות הקנונית נגזרת לפי contract
                # מדויק, לא reply_owner="gateway" מוצפן-קשיח, ורק כש-
                # FEATURE_SINGLE_SPEAKER_APPROVAL_UX פעיל (תיקון-רולבק —
                # ראו ההערה המפורטת בענף התאום ב-mode enforce למעלה).
                if _flag("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
                    _action_lifecycle_result = _ownership_for_contract_or_none(
                        _gw, _gw_result.contract_id,
                    )
                    if _action_lifecycle_result is None:
                        # Branch B — ראו את ההערה המפורטת בענף התאום ב-mode
                        # enforce למעלה לנימוק המלא.
                        return {
                            "message": _pending_lifecycle.safe_user_message,
                            "contract_id": _gw_result.contract_id,
                            "ok": False,
                            "terminal_outcome": _APPROVAL_OWNERSHIP_VERIFICATION_FAILED,
                            "action_tool": tool_name,
                            "created_this_turn": False,
                            "owner_notified": False,
                            "final_response_count": 1,
                        }
                    return {
                        "message": _pending_lifecycle.safe_user_message,
                        "contract_id": _gw_result.contract_id,
                        "ok": False,
                        "terminal_outcome": "APPROVAL_QUEUE_ERROR",
                        "action_tool": tool_name,
                        "created_this_turn": False,
                        "owner_notified": False,
                        "reply_owner": _action_lifecycle_result.reply_owner,
                        "lifecycle_result": _pending_lifecycle,
                        "action_lifecycle_result": _action_lifecycle_result,
                        "final_response_count": 1,
                    }
                # דגל כבוי — התנהגות legacy מדויקת, ללא הקרנת-בעלות חדשה.
                return {
                    "message": _pending_lifecycle.safe_user_message,
                    "contract_id": _gw_result.contract_id,
                    "ok": False,
                    "terminal_outcome": "APPROVAL_QUEUE_ERROR",
                    "action_tool": tool_name,
                    "created_this_turn": False,
                    "owner_notified": False,
                    "reply_owner": "gateway",
                    "lifecycle_result": _pending_lifecycle,
                    "final_response_count": 1,
                }
            if _gw_result.failure_code == "persistence_failed":
                # Codex re-audit of 818c8a6, P1-3: acknowledgment-uncertain —
                # see the identical comment in the enforce-mode branch above.
                return {
                    "message": _gw_result.user_message or f"❌ {_gw_result.reason}",
                    "contract_id": None, "ok": False,
                    "terminal_outcome": "APPROVAL_QUEUE_ORPHANED",
                    "action_tool": tool_name, "created_this_turn": False,
                }
            # Shadow mode does not early-return on _gw_result.ok == False for
            # any other reason (dedup/pending/approved found) — by design, it
            # never blocks the legacy bus path. Falls through to bus.request_
            # approval() below regardless. _gw_result.ok is read again at the
            # success return to compute created_this_turn correctly for this
            # case (a shadow-mode dedup must not be reported as a fresh
            # creation just because the legacy path queued anyway).
        except Exception as _gw_exc:
            # P1-A re-audit: a real (non-GatewayResult) exception from
            # propose_action() is NOT the same as a structured failure_code —
            # the old code here logged at debug level and fell straight
            # through to bus.request_approval() below, producing a real
            # legacy EventBus pending item with NO canonical Gateway evidence
            # backing the "ממתין לאישור" message the user would then see.
            #
            # Codex re-audit of 818c8a6 — architectural ruling: propose_
            # action() can raise AFTER it has already durably saved a
            # contract but BEFORE returning a GatewayResult — _gw_result
            # stays None (its outer-scope init at the top of this function)
            # in exactly that case, so there is no contract_id PROVEN to
            # belong to this call. A fingerprint-based rediscovery was
            # previously attempted here (removed — see
            # _revoke_and_verify_contract()'s module comment) but fingerprint
            # match is not ownership proof: it could equally be a pre-
            # existing or concurrently-created contract from a different
            # call. Re-raises so _queue_approval_detailed()'s outer handler
            # returns the conservative, ownership-agnostic ORPHANED state —
            # never attempting a mutation this call cannot prove it owns.
            logger.error(
                "[ActionGateway] shadow propose raised unexpectedly (not a "
                "structured GatewayResult failure): %s", _gw_exc, exc_info=True,
            )
            raise

    try:
        action_id, _ = bus.request_approval(
            action  = tool_name,
            payload = {
                "tool_name":         tool_name,
                "tool_inputs":       tool_inputs,
                "origin_channel":    channel,
                "origin_chat_id":    user_chat_id,
                "canonical_user_id": identity.memory_key,
                "user_chat_id":      user_chat_id,
                "channel":           channel,
                "contract_id":       getattr(_gw_result, "contract_id", None),
            },
            chat_id = user_chat_id,
            label   = label,
        )
    except Exception as _bus_exc:
        # P1-C re-audit: if propose_action() already durably saved a
        # brand-new ActionContract (_gw_result.ok=True) above, it must not be
        # left live+pending while this function returns contract_id=None —
        # revoke it before returning the structured failure.
        #
        # Codex re-audit of 8e05d67, P2: _gw_result.contract_id is known
        # precisely here (propose_action() already returned by this point),
        # so this uses it directly rather than a fingerprint rediscovery —
        # but the revoke itself is now VERIFIED (a fresh find_live_
        # contracts() re-query), never assumed just because reject() didn't
        # raise. If verification fails, the REAL contract_id is returned
        # with a distinct outcome rather than a false contract_id=None.
        logger.error(
            "[Approval] bus.request_approval failed after Gateway proposal: "
            "tool=%s error=%s", tool_name, _bus_exc, exc_info=True,
        )
        if _gw_result is not None and getattr(_gw_result, "ok", False) and getattr(_gw_result, "contract_id", None):
            if not _revoke_and_verify_contract(
                identity.memory_key, _gw_result.contract_id, "eventbus_publish_failed",
            ):
                return _orphan_cleanup_failure_response(tool_name, _gw_result.contract_id)
        return {
            "message": "❌ אירעה שגיאה בעת ניסיון להעביר את הפעולה לאישור. הפעולה לא בוצעה.",
            "contract_id": None, "ok": False, "terminal_outcome": "APPROVAL_QUEUE_ERROR",
            "action_tool": tool_name, "created_this_turn": False,
        }

    owner_chat_id = (
        os.environ.get("OWNER_TELEGRAM_ID", "") or
        os.environ.get("ELIYAHU_CHAT_ID", "") or
        os.environ.get("DIGEST_CHAT_ID", "")
    )
    # F52 PR6: proven (not assumed) — True only once bot.send_message() below
    # actually succeeds. Threaded into the return dict's "owner_notified" key
    # so the caller (the tool loop) can tell EvidenceFinalizerShadow a real
    # user/owner-visible message was sent this turn, even though A32's
    # Single-Speaker gate correctly returns "" for the agent's own text.
    _owner_notified = False
    if owner_chat_id:
        from core.action_gateway import action_gateway as _approval_gateway
        _lifecycle_result = _approval_gateway.lifecycle_result(
            getattr(_gw_result, "contract_id", None),
        )
        _callback_contract_id = _lifecycle_result.contract_id or ""
        from core.approval_lifecycle_message_adapter import from_approval_lifecycle_result
        from core.message_contract import InteractionType, MessageInteraction
        _approval_contract = from_approval_lifecycle_result(
            _lifecycle_result,
            interaction=MessageInteraction(
                type=InteractionType.CONFIRM_CANCEL,
                actions=("✅ אשר", "↩️ בטל"),
            ),
        )
        _approval_actions = _approval_contract.interaction.actions
        kb = telebot.types.InlineKeyboardMarkup()
        kb.add(
            telebot.types.InlineKeyboardButton(
                _approval_actions[0], callback_data=_approval_callback_data(
                    "approve", action_id, _callback_contract_id,
                ),
            ),
            telebot.types.InlineKeyboardButton(
                _approval_actions[1], callback_data=_approval_callback_data(
                    "reject", action_id, _callback_contract_id,
                ),
            ),
        )
        # BUG-123-FU: the raw action_id used to be shown directly in this
        # visible text ("ID: {action_id}") — a technical identifier with no
        # functional purpose here (routing is via the button's callback_data
        # above, or via display-index "1"/"2" for text-based disambiguation
        # elsewhere; nothing parses this ID back out of the message text).
        # Dropped from user-facing text entirely — the expiry countdown is
        # the only part of that line that's actually useful to the user.
        _legacy_pending_text = _lifecycle_result.safe_user_message
        # F52 PR6: shadow-only formatter pass — off (default) returns
        # _legacy_pending_text byte-identical; shadow computes+logs the
        # unified approval_pending text alongside it (never sent); on
        # returns the unified text instead. See
        # core.action_gateway.ActionGateway._render_pending_prompt().
        try:
            from core.action_gateway import action_gateway as _gw_render
            _pending_text = _gw_render._render_pending_prompt(
                tool_name, _gw_result.contract_id if _gw_result else None, _legacy_pending_text,
            )
        except Exception:
            logger.debug(
                "[F52 PR6] pending prompt formatter failed, using legacy text",
                exc_info=True,
            )
            _pending_text = _legacy_pending_text
        if extra_note:
            # BUG-156: למשל הודעת "השעה לא תישמר" של create_task — מצורף
            # אחרי שה-formatter של F52 רץ, על הטקסט בפועל שעומד להישלח, כדי
            # שישרוד ללא תלות באיזה מצב formatter (off/shadow/on) עיצב את
            # _pending_text.
            _pending_text = f"{_pending_text}\n\n{extra_note}"
        try:
            bot.send_message(
                owner_chat_id,
                _pending_text,
                reply_markup=kb,
            )
            _owner_notified = True
            logger.info(f"[Approval] ✅ sent to owner {_sanitize_id(owner_chat_id)} | {action_id}")
            # BUG-115: a bare "כן"/"מאשר" reply must resolve THIS contract,
            # not fall into ActionGateway's generic live-contract-count
            # disambiguation just because older unrelated contracts also
            # happen to still be pending. See
            # core.action_gateway.route_confirmation_word()'s bookmark check.
            if _gw_result is not None and getattr(_gw_result, "contract_id", None):
                try:
                    from session_store import lead_sessions as _ls_bm
                    _ls_bm.set_last_prompted_contract(
                        identity.memory_key, _gw_result.contract_id, kind="action_gateway",
                    )
                except Exception as exc:
                    logger.warning(f"[Approval] BUG-115 last-prompted-contract bookmark failed: {exc}")
        except Exception as e:
            logger.error(f"[Approval] ❌ failed to notify owner: {e}")
            # BOSS NEVER FAKES: לא מחזירים "ממתין לאישור" כשהשליחה נכשלה.
            # P1-C re-audit: by this point BOTH a live EventBus pending item
            # (created just above) and possibly a live ActionContract exist —
            # cancel/revoke both rather than silently returning
            # contract_id=None while they stay live and button-approvable
            # with no owner ever having seen the request.
            #
            # Codex re-audit of 8e05d67, P2/P3: both cleanups are now
            # VERIFIED (a fresh re-query after the attempt), never assumed
            # just because the cancel/revoke call itself didn't raise —
            # PendingActionsStore.cancel() and ActionGateway.reject() can
            # both complete "successfully" from this function's point of
            # view while the underlying item/contract remains live (reject()
            # in particular returns a message STRING on a durable-transition
            # failure, not an exception). If either cannot be confirmed
            # clear, the REAL contract_id is returned with a distinct
            # outcome instead of the false contract_id=None this re-audit
            # found.
            _pending_clear = _cancel_and_verify_pending(action_id, "owner_notify_failed")
            _contract_clear = True
            _live_contract_id = None
            if _gw_result is not None and getattr(_gw_result, "ok", False) and getattr(_gw_result, "contract_id", None):
                _live_contract_id = _gw_result.contract_id
                _contract_clear = _revoke_and_verify_contract(
                    identity.memory_key, _gw_result.contract_id, "owner_notify_failed",
                )
            if not _pending_clear or not _contract_clear:
                return _orphan_cleanup_failure_response(
                    tool_name, _live_contract_id if not _contract_clear else None,
                )
            return {
                "message": (
                    f"❌ לא הצלחתי לשלוח בקשת אישור לבעלים.\n"
                    f"הפעולה לא בוצעה: {label}"
                ),
                "contract_id": None, "ok": False, "terminal_outcome": "APPROVAL_QUEUE_ERROR",
                "action_tool": tool_name, "created_this_turn": False,
            }

    logger.info(f"[Approval] queued {action_id} | {tool_name} | user={_sanitize_id(user_chat_id)}")
    # created_this_turn tracks _gw_result.ok specifically, NOT contract_id
    # truthiness — propose_action() only ever returns ok=True immediately
    # after saving a brand-new ActionContract; ok=False with a populated
    # contract_id (dedup/pending/approved found) must never read as "created"
    # even though shadow mode falls through to this same success return.
    _created_this_turn = bool(_gw_result and getattr(_gw_result, "ok", False))
    _contract_id = _gw_result.contract_id if _gw_result else None
    from core.action_gateway import action_gateway as _approval_gateway
    _lifecycle_result = _approval_gateway.lifecycle_result(_contract_id)
    _final_message = _lifecycle_result.safe_user_message
    if extra_note:
        # BUG-156: אותה הודעה שמצורפת ל-pending prompt הפונה ל-owner למעלה —
        # מוחלת גם כאן כדי שגם requester שאינו ה-owner (שהתשובה שלו לא
        # מדוכאת כמו זו של ה-owner עצמו) יראה אותה.
        _final_message = f"{_final_message}\n\n{extra_note}"
    # TC6 (app.py integrator): סמכות-הבעלות הקנונית נגזרת לפי contract
    # מדויק — לעולם לא מ-_lifecycle_result.reply_owner (הישן) בלבד — אבל
    # רק כש-FEATURE_SINGLE_SPEAKER_APPROVAL_UX פעיל (תיקון-רולבק): כשהדגל
    # כבוי, ה-producer חייב לשמר את ההתנהגות המדויקת שהייתה לפני TC6
    # (reply_owner מ-_lifecycle_result הישן, ללא ניסיון הקרנה, ללא
    # APPROVAL_OWNERSHIP_VERIFICATION_FAILED אפשרי) — אחרת כשל
    # קריאת-בעלות יכול לשנות ok/created_this_turn גם כשהדגל כבוי, מה
    # שמפר את דרישת הרולבק.
    if _flag("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
        _action_lifecycle_result = _ownership_for_contract_or_none(
            _approval_gateway, _contract_id,
        )
        if _action_lifecycle_result is None:
            # Branch B: contract אמיתי (ידוע-כאמיתי כאן — זהו מסלול
            # ההצלחה), אך סמכות-הבעלות עצמה לא ניתנה לאישור. לעולם לא
            # להמציא, לעולם לא ליפול לבעלות Agent, לעולם לא
            # _orphan_cleanup_failure_response() (ניסוח שגוי — שום דבר לא
            # בוטל). משתמשת חוזרת באותו _final_message כבר-מחושב.
            #
            # CodeRabbit round: ה-contract עצמו (contract_id למעלה) נשאר
            # חי/pending ב-ledger ב-מכוון — Branch B הוא עצירת-בטיחות של
            # קריאת-הבעלות בלבד, לא קביעה שה-contract לא-תקין, ולכן אין
            # כאן revoke/cancel כלשהו. "created_this_turn": False כאן
            # אומר רק "אל תשתמש בזה כראיית-PA-01 ליצירה מאומתת" — לא
            # "אין contract". contract_id שמוחזר עדיין פותר ל-contract
            # אמיתי ופעיל (ראו core/test_tc6_reply_ownership.py ו-
            # test_tc6_app_reply_ownership.py R1-on לאימות).
            return {
                "message": _final_message,
                "contract_id": _contract_id,
                "ok": False,
                "terminal_outcome": _APPROVAL_OWNERSHIP_VERIFICATION_FAILED,
                "action_tool": tool_name,
                "created_this_turn": False,
                "owner_notified": _owner_notified,
                "final_response_count": 1,
            }
        return {
            "message": _final_message,
            "contract_id": _contract_id,
            "ok": _created_this_turn,
            "terminal_outcome": None if _created_this_turn else "APPROVAL_QUEUE_ERROR",
            "action_tool": tool_name,
            "created_this_turn": _created_this_turn,
            "owner_notified": _owner_notified,
            "reply_owner": _action_lifecycle_result.reply_owner,
            "lifecycle_result": _lifecycle_result,
            "action_lifecycle_result": _action_lifecycle_result,
            "final_response_count": 1,
        }
    # דגל כבוי — התנהגות legacy מדויקת: reply_owner מגיע מה-
    # ApprovalLifecycleResult הישן, ללא ניסיון הקרנה קנונית.
    return {
        "message": _final_message,
        "contract_id": _contract_id,
        "ok": _created_this_turn,
        "terminal_outcome": None if _created_this_turn else "APPROVAL_QUEUE_ERROR",
        "action_tool": tool_name,
        "created_this_turn": _created_this_turn,
        # F52 PR6: proven above, never assumed — see _owner_notified's own
        # comment at its assignment. Every other return branch in this
        # function implicitly omits this key; callers must read it via
        # .get("owner_notified", False), which is correctly False for all
        # of them (none actually sent the owner a message).
        "owner_notified": _owner_notified,
        "reply_owner": _lifecycle_result.reply_owner,
        "lifecycle_result": _lifecycle_result,
        "final_response_count": 1,
    }


def _promote_next_batch_item(canonical_user_id: str) -> None:
    """Discard legacy deferred items; automatic promotion is forbidden."""
    if not canonical_user_id:
        return
    try:
        from event_bus import batch_queue as _batch_queue
        queued = _batch_queue.count_pending(canonical_user_id)
        _batch_queue.clear(canonical_user_id)
        logger.info(
            "[BatchQueue] resolution_cleanup user=%s queue_count_before=%d "
            "queue_count_after=0 action=discard_no_promotion",
            _sanitize_id(canonical_user_id), queued,
        )
    except Exception as exc:
        logger.error(
            "[BatchQueue] resolution cleanup failed for user=%s: %s",
            _sanitize_id(canonical_user_id), exc, exc_info=True,
        )


def _gateway_reply_with_promotion(reply, canonical_user_id: str):
    """Compatibility wrapper: discard legacy deferred items after resolution."""
    _promote_next_batch_item(canonical_user_id)
    return reply


def _build_and_log_turn_envelope(
    identity, chat_id: str, session_snapshot: dict | None, entry_point: str = "run_agent",
    live_contracts_snapshot: list | None = None,
) -> None:
    """TurnCoordinator Phase 0 — observation only, log-only, no routing
    effect. See core/turn_envelope.py's module docstring for exact scope and
    docs/architecture/turn-coordinator/TURN_COORDINATOR_PROPOSAL_V2.md /
    docs/architecture/f52-unified-approval-runtime/audits/phase-4c/
    TURN_OWNERSHIP_EXTENSION.md for the design and call-site inventory.

    Reads already-live state (ActionGateway contracts, BatchQueueStore)
    purely for logging — never pops/mutates anything, never changes what
    run_agent() does next. Must never raise into the caller: this whole
    function is a best-effort side effect, called before any of this turn's
    own routing has run.

    session_snapshot: the SAME dict run_agent() already loaded via
    session_store.lead_sessions.get(chat_id) at "1.6 Session snapshot" —
    reused here instead of calling get_pending_lead_preview() (which does
    its own internal .get()), to preserve the single-Sessions-read-per-turn
    invariant test_session_snapshot.py (LL-11) guards. This inlines
    get_pending_lead_preview()'s own TTL check read-only — it deliberately
    does not replicate that method's expired-preview cleanup write, since
    Phase 0 must never mutate state.

    live_contracts_snapshot: the SAME list run_agent() already established at
    "1.65" — reused here instead of calling find_live_contracts() again
    (Case C read-amplification fix, TURN_OWNERSHIP_EXTENSION.md). Always
    provided by the one live caller (run_agent()); the None fallback below
    exists only for direct/standalone callers (tests) that construct their
    own envelope without going through run_agent()'s "1.65" step.

    Log content boundary: this runs unconditionally (no flag) on every turn,
    so identifiers embedded in queue_id (memory_key/chat_id — frequently a
    phone number for WhatsApp) are fingerprinted via _sanitize_id() before
    being placed anywhere a log line could reach, and lead-candidate
    PendingItem.id/label deliberately do NOT carry the raw phone/name — see
    inline notes below. No action payload, no user message text, and no
    business-record field values are ever passed to core/turn_envelope.py.

    entry_point: identifies which call site is calling, for the
    build_failed log below — lets a future second call site (TMA, the
    Telegram callback handler) be told apart from this one without adding a
    new mechanism.
    """
    try:
        from core.turn_envelope import (
            PendingItem, PendingQueueAwareness, build_turn_envelope, log_turn_envelope,
        )
        from core.action_gateway import action_gateway as _gw_te
        from event_bus import batch_queue as _bq_te

        live_contracts = (
            live_contracts_snapshot if live_contracts_snapshot is not None
            else _gw_te.find_live_contracts(identity.memory_key)
        )
        reconfirmation_required = any(
            getattr(c, "reconfirmation_required", False) for c in live_contracts
        )

        ac_queue = None
        if live_contracts:
            ac_queue = PendingQueueAwareness(
                queue_id=f"ac:{_sanitize_id(identity.memory_key)}",
                source="action_gateway",
                kind="action_contract",
                summary=f"{len(live_contracts)} live contract(s)",
                items=tuple(
                    # contract_id is an internal UUID, not PII — safe as-is.
                    PendingItem(
                        index=i + 1, id=getattr(c, "contract_id", "") or "",
                        kind="action_contract", label="",
                    )
                    for i, c in enumerate(live_contracts)
                ),
                approval_granularity="single_choice" if len(live_contracts) > 1 else "all_or_nothing",
                priority=3,
            )

        preview = None
        try:
            if session_snapshot:
                _candidate_preview = session_snapshot.get("pending_lead_preview")
                if _candidate_preview and (
                    time.time() - _candidate_preview.get("set_at", 0) <= 1800
                ):
                    preview = _candidate_preview
        except Exception:
            preview = None

        lead_queue = None
        if preview:
            candidates = preview.get("candidates") or []
            lead_queue = PendingQueueAwareness(
                queue_id=f"lead_preview:{_sanitize_id(chat_id)}",
                source="lead_capture",
                kind="lead_candidate",
                summary=f"{len(candidates)} candidate(s) pending",
                items=tuple(
                    # Deliberately NOT c["phone"]/c["name"] — Phase 0 has no
                    # consumer that needs the real value yet (to_log_dict()
                    # doesn't even serialize items today), so there is no
                    # reason to hold raw PII in this snapshot at all. A real
                    # label will be needed once Phase 2's
                    # resolve_numbered_reference() lands — that is an
                    # explicit future decision, not inherited silently here.
                    PendingItem(
                        index=i + 1, id=_sanitize_id(c.get("phone", "")),
                        kind="lead_candidate", label="",
                    )
                    for i, c in enumerate(candidates)
                ),
                # AP-12 / finding 1b: all-or-nothing only, no partial
                # selection exists today — see TURN_OWNERSHIP_EXTENSION.md.
                approval_granularity="all_or_nothing",
                priority=5,
            )

        other_queues = []
        try:
            batch_count = _bq_te.count_pending(identity.memory_key)
        except Exception:
            batch_count = 0
        if batch_count:
            other_queues.append(PendingQueueAwareness(
                queue_id=f"batch_queue:{_sanitize_id(identity.memory_key)}",
                source="action_gateway",
                kind="deferred_tool_call",
                summary=f"{batch_count} item(s) queued behind a live contract",
                priority=4,
            ))

        envelope = build_turn_envelope(
            live_contract_reply_owner="gateway" if live_contracts else None,
            reconfirmation_required=reconfirmation_required,
            action_gateway_queue=ac_queue,
            lead_capture_queue=lead_queue,
            other_queues=tuple(other_queues),
        )
        log_turn_envelope(envelope, canonical_user_id=identity.memory_key)

        # Case C1 signal (see docs/architecture/turn-coordinator/
        # CASE_C_CLARIFICATION_CONTINUITY.md) — more than one live
        # ActionContract simultaneously pending for this identity violates
        # BatchQueueStore's own single-live-contract invariant, regardless of
        # how it happened. Log-only: does not block or alter this turn.
        if len(live_contracts) > 1:
            from core.turn_envelope import log_case_c_signal
            log_case_c_signal(
                "C1", canonical_user_id=identity.memory_key,
                detail=f"live_contracts={len(live_contracts)}",
            )
    except Exception as exc:
        # Fail-open, not silent: a build failure must leave evidence, or the
        # one turn most likely to have unusual state (the one that broke
        # this) is exactly the one with no observation at all. error_type
        # only (never str(exc)) — an inner KeyError/AttributeError message
        # could echo back a dict key or attribute value that itself embeds
        # user content; type(exc).__name__ never can.
        logger.warning(
            "[TurnEnvelope] build_failed error_type=%s entry_point=%s user=%s",
            type(exc).__name__, entry_point, _sanitize_id(getattr(identity, "memory_key", "")),
        )
        logger.debug("[TurnEnvelope] build_failed detail", exc_info=True)


def _tool_user_message(result) -> str:
    """Extract display text from a C53-A structured tool result (dict) or pass through a plain string."""
    if isinstance(result, dict):
        msg = result.get("user_message")
        if isinstance(msg, str) and msg:
            return msg
        return str(result)
    return str(result or "")


# ══════════════════════════════════════════════════
# C60 — Tool Context Awareness (SPEC_C59_Tool_Context_Awareness.md;
# tracked as C60 in docs — "C59" collides with the already-merged
# Decision Hub Stage 1 Trust Layer).
# ══════════════════════════════════════════════════

def _capture_last_tool_result(chat_id: str, tool_name: str, result, tool_input: dict, ok: bool) -> None:
    """שומר את תוצאת הכלי האחרונה ב-session — תיקון 'עיוורון כלים' בין סבבי agent.
    result הוא חוזה C53-A {ok, tool, external_id, evidence, user_message} — לא
    {id/record_id/url/drive_url} כמו שהספק הניח; הותאם לחוזה האמיתי בקוד."""
    try:
        from session_store import lead_sessions
        from datetime import datetime, timezone

        evidence = result.get("evidence", {}) if isinstance(result, dict) else {}
        record_id = result.get("external_id", "") if isinstance(result, dict) else ""
        url = evidence.get("htmlLink") or evidence.get("url") or "" if isinstance(evidence, dict) else ""

        lead_sessions.set_last_tool_result(chat_id, {
            "tool":      tool_name,
            "status":    "success" if ok else "failed",
            "summary":   _tool_user_message(result)[:120],
            "record_id": record_id,
            "url":       url,
            "input":     str(tool_input)[:80],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

        # BUG-NEW-09: persist the real Lead record_id on the Session so
        # follow-up turns reference it instead of fabricating one.
        if ok and tool_name in ("airtable_add", "airtable_update") and tool_input.get("table") == "Leads":
            lead_sessions.set_current_lead_record_id(chat_id, record_id)
    except Exception as e:
        logger.warning(f"[C60] set_last_tool_result failed for {_sanitize_id(chat_id)}: {e}")


def _build_tool_context(chat_id: str, session: dict | None) -> str:
    """מזריק תקציר 'מה הכלים עשו לאחרונה' ל-system prompt (TTL 5 דקות).
    הספק קורא ל-_seconds_ago() ב-§5 בלי להגדיר אותה — ממומש כאן inline.

    `session`: snapshot שכבר נטען ע"י הקורא (run_agent) — חובה להעביר.
    אסור fallback-fetch כאן: זה נקרא פעם אחת לבקשה והקורא הוא היחיד
    שיודע אם session==None זה miss אמיתי או עדיין לא נטען (LL-11)."""
    from datetime import datetime, timezone

    if not session:
        return ""

    ltr = session.get("last_tool_result")
    luf = session.get("last_uploaded_file")
    parts = []

    if ltr and ltr.get("timestamp"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(ltr["timestamp"])).total_seconds()
        except Exception:
            age = None
        if age is not None and age < 300:
            status_emoji = "✅" if ltr.get("status") == "success" else "❌"
            line = (f"כלי אחרון שרץ ({int(age)}ש' לפני): {ltr.get('tool')} "
                    f"{status_emoji} {ltr.get('summary', '')}")
            if ltr.get("record_id"):
                line += f" | רשומה: {ltr['record_id']}"
            if ltr.get("url"):
                line += f" | קישור: {ltr['url']}"
            parts.append(line)

    if luf:
        parts.append(
            f"קובץ אחרון שהועלה: {luf.get('original_filename', '')} "
            f"({luf.get('type', '')}) | {luf.get('url', '')}"
        )

    if not parts:
        return ""
    return "\n🔧 הקשר כלים:\n" + "\n".join(f"• {p}" for p in parts)


def _build_action_resolution_context(memory_key: str) -> str:
    """BUG-149: injects the outcome of actions proposed earlier in this
    conversation into the system prompt — a distinct channel from
    _build_tool_context() above (which only reflects the last DISPATCHED
    tool, not an approval/rejection outcome) and from memory.get_for_claude()
    (ordinary user/assistant history, which never carried this signal —
    that gap is exactly BUG-149's root cause). See memory_store.py's
    add_context_event()/get_context_events_for_claude() docstrings for why
    this is a separate channel rather than a synthetic message pair spliced
    into history.

    NON-DURABLE, best-effort — see MemoryStore's class docstring. This is a
    mitigation on top of the deterministic MULTI_MUTATION_CONTEXT_MISMATCH
    guard in the tool loop below, not a substitute for it."""
    events = memory.get_context_events_for_claude(memory_key)
    if not events:
        return ""
    return "\n📌 סטטוס פעולות קודמות בשיחה זו:\n" + "\n".join(events)


CONTEXT_PRONOUNS = {
    "זה":          "last_tool_result",
    "הנספח":       "last_file",
    "הקובץ האחרון": "last_file",
    "הקובץ":       "last_file",
    "הקודם":       "last_tool_result",
    "ההוא":        "last_tool_result",
    "אותו":        "last_tool_result",
}


# BUG-124: core.ingress_classifier._TABLE_RE (Tier-4 gate) treats 2+ pipe
# characters — or even one Unicode box-drawing char — anywhere in a line as
# a pasted table/export, no matter where they came from. The substituted
# text below is a quoted business summary/filename, never meant to look
# tabular, but real tool summaries commonly use " | " as a field separator
# (e.g. "✅ בוצע: ... | מזהה: ..."). Left unsanitized, resolve_context_pronouns()
# could splice that "| ... | ..." straight into an otherwise ordinary
# message — so e.g. "כמה זה עולה" (a completely normal sentence, "זה" just
# meaning "this/it", nothing to do with a prior tool result) gets its "זה"
# replaced with a table-shaped chunk and the whole message is misclassified
# as tier=4/table_separator, blocked before it ever reaches the Router.
_TABLE_TRIGGER_CHARS = str.maketrans({"|": "·", "\t": " ", "│": "", "┃": ""})


def _sanitize_for_free_text(s: str) -> str:
    return s.translate(_TABLE_TRIGGER_CHARS)


# BUG-124 follow-up: a char-translate table only ever covers the ONE trigger
# class it was written for. core.ingress_classifier._is_tier4() has 7
# independent trigger classes (table separators, timestamps, WhatsApp export
# headers, Airtable record/field IDs, JSON blocks, CSV blocks, literal
# system-field markers/score-like numbers, table headers, fixed-width
# columns) — and real tool summaries defeat more than just the pipe one:
# airtable_add ("✅ רשומה נוספה | ID: recABC123XY"), airtable_update
# ("✅ רשומה recABC123XY עודכנה."), and tma_write ("✅ בוצע: ... | מזהה:
# recABC123XY") — 3 of the only 4 tools _MEMORABLE_TOOLS even persists —
# all embed the raw Airtable record_id verbatim, which still matches
# _AIRTABLE_ID_RE even after the pipe is translated away. A follow-up like
# "תעדכן גם את זה" right after any of these would still be silently blocked
# with the same "📄 נראה כמו טבלה" message — this bug's exact failure mode,
# just surfacing as a different _is_tier4() reason string.
#
# Fixed against the real classifier instead of another hand-picked char: the
# quoted snippet is checked with _is_tier4() before splicing, and only falls
# back to a plain unquoted reference if quoting would trip Tier-4 on its own.
# Nothing is lost by dropping the quote in that case — the LLM already gets
# the full record_id/url/tool name separately via _build_tool_context()'s
# system-prompt injection (below); this function's only job is giving the
# Router an explicit reference instead of a bare pronoun. Self-healing
# against any FUTURE trigger added to _is_tier4() too, not just today's list.
def _safe_context_quote(label: str, raw: str, fallback: str) -> str:
    quoted = f"{label} «{_sanitize_for_free_text(raw)}»"
    try:
        from core.ingress_classifier import _is_tier4
        if _is_tier4(quoted)[0]:
            return fallback
    except Exception:
        pass
    return quoted


def resolve_context_pronouns(text: str, chat_id: str, session: dict | None) -> str:
    """מחליף כינויי הצבעה ('זה'/'הנספח'/'הקודם' וכו') בהקשר אמיתי מה-session,
    כדי שה-Router וה-LLM יראו התייחסות מפורשת במקום לנחש. נקרא לפני intent detection.

    `session`: snapshot שכבר נטען ע"י הקורא (run_agent) — חובה להעביר.
    אסור fallback-fetch כאן: זה נקרא פעם אחת לבקשה והקורא הוא היחיד
    שיודע אם session==None זה miss אמיתי או עדיין לא נטען (LL-11)."""
    if not session:
        return text

    ltr = session.get("last_tool_result")
    luf = session.get("last_uploaded_file")
    resolved = text

    for pronoun, ref_type in CONTEXT_PRONOUNS.items():
        if pronoun in resolved:
            if ref_type == "last_file" and luf:
                filename = luf.get("original_filename", "")
                replacement = _safe_context_quote("הקובץ", filename, "הקובץ האחרון שהעלית")
                resolved = resolved.replace(pronoun, replacement)
            elif ref_type == "last_tool_result" and ltr:
                summary = ltr.get("summary", "")
                replacement = _safe_context_quote("הפעולה", summary, "הפעולה האחרונה שביצעת")
                resolved = resolved.replace(pronoun, replacement)
    return resolved


def _handle_approval_callback(cq) -> None:
    """H3 top-level handler — דק, מעביר ל-impl ומדווח שגיאות לא-מטופלות."""
    try:
        _handle_approval_callback_impl(cq)
    except Exception as e:
        from core.error_reporter import report_error
        report_error(e, context="_handle_approval_callback")
        raise


def _handle_lead_draft_callback(cq) -> None:
    """Resolve a Telegram Lead Draft button through ActionGateway."""
    action, token = (cq.data or "").split(":", 1)
    chat_id = str(cq.message.chat.id)
    approver = resolve_identity("telegram", str(cq.from_user.id))
    if not (approver.is_owner or approver.can("actions.approve")):
        bot.answer_callback_query(cq.id, "⛔ אין לך הרשאה לאשר פעולה זו")
        return

    from session_store import lead_sessions
    draft = lead_sessions.get_lead_draft(chat_id)
    if not draft or draft.get("mode") != "review" or draft.get("callback_token") != token:
        bot.answer_callback_query(cq.id, "ℹ️ הטיוטה כבר אינה זמינה, ולכן לא בוצעה פעולה.")
        try:
            bot.edit_message_reply_markup(cq.message.chat.id, cq.message.message_id, reply_markup=None)
        except Exception:
            pass
        return

    if action == "lead_draft_cancel":
        lead_sessions.clear_lead_draft(chat_id)
        bot.answer_callback_query(cq.id, "↩️ בוטל")
        try:
            from core.lead_service import render_lead_draft_message
            bot.edit_message_text(
                render_lead_draft_message(draft, state="cancelled"),
                cq.message.chat.id, cq.message.message_id,
            )
        except Exception:
            bot.edit_message_reply_markup(cq.message.chat.id, cq.message.message_id, reply_markup=None)
        return

    if action == "lead_draft_edit":
        draft["mode"] = "edit_choice"
        draft["awaiting_field"] = None
        lead_sessions.set_lead_draft(chat_id, draft)
        bot.answer_callback_query(cq.id, "✏️ עריכה")
        try:
            bot.edit_message_text(
                "איזה שדה לערוך? שם / טלפון / תחום / מקור / הערה.",
                cq.message.chat.id, cq.message.message_id,
            )
        except Exception:
            bot.edit_message_reply_markup(cq.message.chat.id, cq.message.message_id, reply_markup=None)
        return

    from core.lead_candidate_handler import _propose_lead_write
    proposal = _propose_lead_write(
        approver, draft["name"], draft["phone"], draft.get("note", ""),
        "telegram", draft.get("domain", "general"), origin_chat_id=chat_id,
    )
    if not proposal.ok or not proposal.contract_id:
        bot.answer_callback_query(cq.id, proposal.user_message or "⚠️ הפעולה לא אושרה")
        return

    from core.action_gateway import action_gateway
    lifecycle = action_gateway.approve_with_lifecycle_result(
        proposal.contract_id,
        approver=approver.memory_key,
        approver_role=approver.role,
    )
    if lifecycle.canonical_state in {"executed", "completed", "failed", "rejected"}:
        lead_sessions.clear_lead_draft(chat_id)
    bot.answer_callback_query(
        cq.id, "↩️ בוטל" if lifecycle.canonical_state == "rejected" else "✅ התקבל",
    )
    try:
        from core.lead_service import render_lead_draft_message
        final_state = "success" if lifecycle.canonical_state in {"executed", "completed"} else "failed"
        bot.edit_message_text(
            render_lead_draft_message(draft, state=final_state),
            cq.message.chat.id, cq.message.message_id,
        )
    except Exception:
        bot.edit_message_reply_markup(cq.message.chat.id, cq.message.message_id, reply_markup=None)


def _lead_draft_keyboard(token: str):
    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(
        telebot.types.InlineKeyboardButton(
            "✅ אשר", callback_data=f"lead_draft_approve:{token}"
        ),
        telebot.types.InlineKeyboardButton(
            "✏️ ערוך", callback_data=f"lead_draft_edit:{token}"
        ),
        telebot.types.InlineKeyboardButton(
            "↩️ בטל", callback_data=f"lead_draft_cancel:{token}"
        ),
    )
    return kb


def _notify_stale_or_resolved_callback(
    cq, *, notify_chat_id: str, label: str, state_text: str,
) -> None:
    """
    BUG-STALE-CALLBACK-UX: answer_callback_query()'s popup alone is a poor
    user-facing result for a completed/already-resolved/stale approval
    callback — small, disappears quickly, names no action, easy to miss.
    Sends a persistent chat message naming the action and confirming no
    duplicate execution occurred, and edits the original approval message
    to show its final state (removing the now-stale inline keyboard in the
    same call). Purely a notice about a callback that performed zero
    dispatcher calls, zero new Atomic Claims, and zero writes — never
    dispatches or claims anything itself.
    """
    if notify_chat_id and not _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
        try:
            bot.send_message(notify_chat_id, f"ℹ️ {label}\n\n{state_text}, ולכן לא בוצעה שוב.")
        except Exception as e:
            logger.error(f"[Approval] stale-callback notice send failed: {e}")
    try:
        bot.edit_message_text(
            f"ℹ️ *{state_text}*\n{label}",
            cq.message.chat.id, cq.message.message_id,
            parse_mode="Markdown",
        )
    except Exception:
        try:
            bot.edit_message_reply_markup(
                cq.message.chat.id, cq.message.message_id, reply_markup=None)
        except Exception:
            pass


def _reject_stale_telegram_approval(
    cq, item: dict, action_id: str, approver_chat_id: str,
) -> None:
    """
    BUG-112: called once _handle_approval_callback_impl() has determined an
    "approve" callback arrived after _PENDING_APPROVAL_TTL (the SAME 600s
    window advertised to the user as "פג תוקף בעוד 10 דקות") — even though
    event_bus.py's own, separate 30-minute PendingActionsStore TTL had not
    yet elapsed, so bus.pop() still handed back a live item.

    The bus item is already popped/removed by the caller (this function does
    not touch event_bus state itself). This function's job is everything
    else "stale" must mean:
      - never dispatch/execute (caller returns immediately after this call —
        no fallthrough to any dispatch_tool()/ActionGateway.approve() path)
      - reject the matching live ActionGateway contract, if one exists and
        can be positively verified via business fingerprint (never a blind
        "assume it worked" — mirrors the verified-cleanup convention used
        elsewhere in this module, e.g. _revoke_and_verify_contract())
      - notify the approver with a PERSISTENT chat message (not only the
        transient answer_callback_query popup)
      - edit the original approval message so it no longer looks actionable
    """
    payload   = item.get("payload", {}) or {}
    tool_name = payload.get("tool_name")
    canonical_user_id = payload.get("canonical_user_id", "")
    tenant_id = payload.get("tenant_id", "boss_hq")
    stored_contract_id = payload.get("contract_id")

    if tool_name and canonical_user_id:
        try:
            from feature_flags import is_enabled as _flag_stale
            if _flag_stale("FEATURE_ACTION_GATEWAY"):
                from core.action_gateway import action_gateway as _gw_stale
                _contract_stale = None
                if stored_contract_id:
                    # BUG-155: מאתרים את ה-contract לפי ה-id ששמור כבר על
                    # payload ה-bus מרגע ה-propose (הקריאה ל-bus.request_approval()
                    # ב-app.py), במקום לחשב מחדש business_action_fingerprint
                    # מתוך tool_inputs בלבד. חישוב-מחדש של fingerprint סוטה
                    # בשקט מה-fingerprint האמיתי בכל פעם ש-propose_action()
                    # נקרא עם fingerprint_payload שונה מ-tool_inputs — למשל
                    # יצירת משימה דטרמיניסטית, שה-fingerprint שלה כולל due_time
                    # (BUG-156) בעוד tool_inputs/task_fields לא. אי-ההתאמה הזו
                    # גרמה ל-find_by_fingerprint() להחזיר כלום, ולדלג בשקט על
                    # reject() למטה בזמן שהמשתמש עדיין מקבל "פג תוקף" — ה-contract
                    # נשאר חי ו-pending ללא הגבלת זמן.
                    _contract_stale = _gw_stale._ledger.find_by_id(stored_contract_id)
                if _contract_stale is None and not stored_contract_id:
                    # Fallback לפריטים ללא contract_id שמור (פריטים ישנים /
                    # מסלולים שלא עברו דרך ה-Gateway) — best effort בלבד.
                    _fp_stale = _gw_stale.compute_business_fingerprint(
                        tenant_id, canonical_user_id, tool_name,
                        _gw_stale.normalize_payload(payload.get("tool_inputs", {})),
                    )
                    _contract_stale = _gw_stale._ledger.find_by_fingerprint(_fp_stale)
                if _contract_stale is not None and _contract_stale.status == "pending":
                    _gw_stale.reject(_contract_stale.contract_id, rejected_by="ttl_expired")
                    _verify_stale = _gw_stale._ledger.find_by_id(_contract_stale.contract_id)
                    if not (_verify_stale and _verify_stale.status == "rejected"):
                        logger.error(
                            "[Approval] TTL-expired callback: ActionContract=%s "
                            "reject() did not verify as rejected — status=%s",
                            _contract_stale.contract_id,
                            getattr(_verify_stale, "status", None),
                        )
                elif _contract_stale is None and stored_contract_id:
                    logger.error(
                        "[Approval] TTL-expired callback: contract_id=%s from "
                        "bus payload not found in ledger — pending contract "
                        "(if any) may remain live.",
                        stored_contract_id,
                    )
        except Exception as _stale_exc:
            logger.warning(
                "[Approval] TTL-expired callback: contract cleanup failed "
                "(non-blocking, bus item already removed): %s", _stale_exc,
            )

    logger.info(
        "[Approval] TTL-expired Telegram callback: action_id=%s tool=%s — "
        "not executed", action_id, tool_name,
    )

    bot.answer_callback_query(cq.id, "⏰ פג תוקף — הפעולה לא בוצעה")
    if _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
        _deliver_callback_final(
            cq,
            origin_channel=payload.get("origin_channel", payload.get("channel", "telegram")),
            origin_chat_id=payload.get("origin_chat_id", payload.get("user_chat_id", approver_chat_id)),
            canonical_user_id=canonical_user_id,
            action_id=action_id,
            tool_name=tool_name or "",
            text="⏰ פג תוקף — הפעולה לא בוצעה",
        )
        return
    if approver_chat_id:
        try:
            bot.send_message(approver_chat_id, "⏰ פג תוקף — הפעולה לא בוצעה")
        except Exception as e:
            logger.error(f"[Approval] TTL-expired notify failed: {e}")
    try:
        bot.edit_message_text(
            f"⏰ *פג תוקף*\n{item.get('label', '')}",
            cq.message.chat.id, cq.message.message_id,
            parse_mode="Markdown",
        )
    except Exception:
        try:
            bot.edit_message_reply_markup(
                cq.message.chat.id, cq.message.message_id, reply_markup=None)
        except Exception:
            pass


# BUG-112 production follow-up: bus.pop() found NOTHING at all for this
# action_id — event_bus.py's own 30-minute PendingActionsStore TTL already
# elapsed, or this exact callback was already consumed by an earlier press
# (Telegram can and does redeliver a callback more than once). This is a
# DIFFERENT path from _reject_stale_telegram_approval() above (BUG-112
# proper: a known, still-live pending item found, but past the 10-minute
# TTL advertised on the button) — here there is no item/payload at all, so
# there is no label, no contract fingerprint to look up, nothing to reject.
#
# Production evidence: a repeated/duplicate press on an already-TTL-expired
# button landed here right after _reject_stale_telegram_approval() had
# already fired for the first press — producing THREE overlapping-but-
# different "this didn't happen" phrasings for what a user reads as one
# event: the popup + persistent message here used to say "פג תוקף — הפעולה
# לא קיימת יותר" / "פגה או כבר לא קיימת, ולכן לא בוצעה שוב." (via the
# generic _notify_stale_or_resolved_callback() label/state_text template,
# built for "already executed"/"already rejected" — see the two call sites
# below this function that still legitimately use it), right after the
# first press had already shown "⏰ פג תוקף — הפעולה לא בוצעה". Safety was
# never in question (bus.pop() returning None already guarantees zero
# dispatch either way) — this is a wording-only fix. Normalized to ONE
# literal phrase, reused identically for the popup, the persistent chat
# message, and the edited original message — never templated/combined with
# a generic label placeholder (there is no real label to show here).
#
# Follow-up UX patch: הניסוח המקורי ("הפעולה כבר פגה או אינה קיימת")
# כפל את אותה משמעות פעמיים ("פגה" ו"אינה קיימת" נקראים כאותו דבר
# מבחינת משתמש עסקי) והתבסס על שפה יישומית ("קיימת" מתארת מצב רשומה
# פנימי, לא תוצאה עסקית). נוסח מחדש למשפט יחיד, לא-כפול, פונה-לעסק:
# הפעולה/הקישור פשוט אינם זמינים יותר.
_MISSING_OR_EXPIRED_CALLBACK_TEXT = "ℹ️ הפעולה כבר אינה זמינה, ולכן לא בוצעה."


def _notify_missing_or_expired_callback(cq, approver_chat_id: str) -> None:
    """See the BUG-112 follow-up comment above this function."""
    bot.answer_callback_query(cq.id, _MISSING_OR_EXPIRED_CALLBACK_TEXT)
    if approver_chat_id and not _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
        try:
            bot.send_message(approver_chat_id, _MISSING_OR_EXPIRED_CALLBACK_TEXT)
        except Exception as e:
            logger.error(f"[Approval] missing-callback notify failed: {e}")
    try:
        bot.edit_message_text(
            _MISSING_OR_EXPIRED_CALLBACK_TEXT,
            cq.message.chat.id, cq.message.message_id,
        )
    except Exception:
        try:
            bot.edit_message_reply_markup(
                cq.message.chat.id, cq.message.message_id, reply_markup=None)
        except Exception:
            pass


def _recover_pending_item_from_contract(contract_id: str) -> dict | None:
    """BUG-158: bus.pop() משקף רק את ה-TTL הפנימי של event_bus.py (~30 דק',
    PendingActionsStore) — שעון הרבה יותר קצר ונפרד מ-24h TTL האמיתי של
    ה-ActionContract (core/action_contract_repository.py's
    CONTRACT_PENDING_TTL_SECONDS). contract שעדיין חי לעולם אסור שיידווח
    למשתמש כ"לא זמין יותר" רק כי העותק של ה-cache הישן הזה כבר פג.

    כפתורים בפורמט חדש (PR1) נושאים את ה-contract_id הקנוני ישירות
    ב-callback_data — עצמאי מ-item ה-EventBus. כש-bus.pop() לא מוצא כלום,
    הפונקציה הזו משחזרת item בצורת EventBus ישירות מתוך ה-ActionContract
    עצמו (כבר המקור הסמכותי לכל אחד מהשדות האלה), כך שהקוד הקיים למטה
    (approve/reject) רץ ללא שינוי כלל. מחזירה `None` — ה-fallback הקיים
    של הקורא ("לא זמין") עדיין נכון — כש-ה-contract חסר או כבר לא pending.
    """
    if not (contract_id and _flag_enabled("FEATURE_ACTION_GATEWAY")):
        return None
    from core.action_gateway import action_gateway as _gw_recover
    contract = _gw_recover.find_contract(contract_id)
    if contract is None or contract.status != "pending":
        return None
    logger.info(
        "[Approval] BUG-158 שוחזר contract pending אחרי פקיעת item ב-EventBus: "
        "contract=%s tool=%s", contract.contract_id, contract.tool_name,
    )
    return {
        "payload": {
            "tool_name": contract.tool_name,
            "tool_inputs": contract.normalized_payload,
            "user_chat_id": contract.origin_chat_id,
            "channel": contract.origin_channel,
            "origin_channel": contract.origin_channel,
            "origin_chat_id": contract.origin_chat_id,
            "canonical_user_id": contract.canonical_user_id,
            "contract_id": contract.contract_id,
            "tenant_id": contract.tenant_id,
        },
        "label": _describe_tool_call(contract.tool_name, contract.normalized_payload),
        "action": "",
        "chat_id": contract.origin_chat_id,
        "created": None,
    }


def _deliver_callback_final(
    cq,
    *,
    origin_channel: str,
    origin_chat_id: str,
    canonical_user_id: str,
    action_id: str,
    tool_name: str,
    text: str,
    reply_markup=None,
) -> int:
    """Deliver one persistent final response for a Telegram callback.

    `reply_markup` (BUG-DIAMOND-ENRICHMENT-RUNTIME-SWEEP, item 1): optional
    inline keyboard attached to the edited/sent message — None (the
    default, and every pre-existing call site) is fully backward
    compatible. Used by the post-Deal-creation enrichment offer's own
    כן/לא buttons, since that first message is delivered through this
    function rather than the generic out_meta-driven keyboard attachment
    every later enrichment prompt uses."""
    from core.approval_turn_metrics import begin, end, record_final_response
    _callback_metrics, _callback_token = begin()
    # פתרון ה-callback עשוי לבצע חיפושי lifecycle/replay, אך נשאר מוגבל
    # ולעולם לא סופר את אישור ה-popup של טלגרם כתשובה סופית.
    _callback_metrics.action_contract_read_count = 1

    def _metric_return(count: int) -> int:
        # מגיע לכאן רק אחרי מסירה מוצלחת למטה — exception מדלג על זה,
        # כך שמסירה שנכשלה לעולם לא נספרת כתשובה סופית, בעוד ש-end()
        # למטה עדיין תמיד מופעל.
        record_final_response(deterministic=True)
        return count

    try:
        callback_message = getattr(cq, "message", None)
        callback_chat = getattr(callback_message, "chat", None)
        callback_chat_id = str(getattr(callback_chat, "id", "") or "")
        if origin_channel == "telegram":
            if (
                _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX")
                and str(origin_chat_id) != callback_chat_id
            ):
                # Cross-chat approval: the requester owns the final response.
                # The approver's keyboard is only retired, not turned into a
                # second user-facing status message.
                bot.edit_message_reply_markup(
                    cq.message.chat.id, cq.message.message_id, reply_markup=None,
                )
                bot.send_message(origin_chat_id, text, reply_markup=reply_markup)
                return _metric_return(1)
            bot.edit_message_text(
                text, cq.message.chat.id, cq.message.message_id, reply_markup=reply_markup,
            )
            if (
                not _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX")
                and str(origin_chat_id) != callback_chat_id
            ):
                bot.send_message(origin_chat_id, text, reply_markup=reply_markup)
                return _metric_return(2)
            return _metric_return(1)

        _write_execution_receipt(
            canonical_user_id, origin_channel, origin_chat_id,
            action_id, tool_name, text,
        )
        bot.edit_message_text(text, cq.message.chat.id, cq.message.message_id)
        return _metric_return(1)
    finally:
        # תמיד רץ, הצלחה או exception, כדי שה-ContextVar לעולם לא ידלוף
        # לעבודה לא-קשורה על אותו worker.
        end(_callback_token, "callback")


def _tc8_claim_contract(contract, *, owner_kind: str, turn_id: str):
    """Claim ingress ownership before an existing lifecycle call."""
    from core.turn_state_repository import TurnStateRepository

    tenant_id = getattr(contract, "tenant_id", None) or "boss_hq"
    canonical_user_id = getattr(contract, "canonical_user_id", "")
    contract_id = getattr(contract, "contract_id", "")
    repository = TurnStateRepository()
    state = repository.begin_or_get(
        tenant_id, canonical_user_id, turn_id, contract_id,
    )
    operation_id = f"{owner_kind}:{uuid.uuid4()}"
    claimed = repository.claim(
        tenant_id, canonical_user_id,
        expected_version=state.version,
        operation_id=operation_id,
        owner_kind=owner_kind,
    )
    return repository, tenant_id, canonical_user_id, operation_id, claimed.state


def _tc8_finish_contract(tc8_context, contract, *, failure: bool = False) -> None:
    """Close coordination after the authoritative lifecycle call."""
    if tc8_context is None:
        return
    repository, tenant_id, canonical_user_id, operation_id, claimed = tc8_context
    from core.turn_state_repository import TurnStateError

    status = getattr(contract, "status", "")
    terminal = status in {
        "approved", "completed", "executed", "rejected", "failed", "outcome_unknown",
    }
    try:
        if terminal and not failure:
            repository.finalize(
                tenant_id, canonical_user_id,
                expected_version=claimed.version,
                operation_id=operation_id,
                terminal_reason=status,
            )
        else:
            repository.release(
                tenant_id, canonical_user_id,
                expected_version=claimed.version,
                operation_id=operation_id,
                terminal_reason="lifecycle_not_terminal",
            )
    except TurnStateError:
        logger.error("[TC8] unable to close coordination state", exc_info=True)


def _resolve_diamond_path_continuation(contract, canonical_record_id: str) -> str | None:
    """DIAMOND PATH nested-entity approval continuation — the ONE place
    that reloads a parked parent CompletionSession after a nested Contact/
    Organization create's approval resolves.

    canonical_record_id: the evidence-extracted record id when this call is
    for a SUCCESSFUL, verified execution — resumes the parent. Pass "" for
    a rejected approval, or a successful execution with no verified
    evidence — this correlates the same way but cleans the parked frame up
    (abandon_nested()) instead of folding a value, per owner decision
    (never leave an orphaned child frame parked forever).

    Returns the extra text (if any) the caller should append to its ONE
    Single-Speaker final message — None for the overwhelming common case
    (this contract never carried a continuation_ref at all), for every
    fail-closed mismatch (a different session now occupies the slot — see
    NestedResumeOutcome's own docstring), and for the cleanup branch (the
    original mutation-success/rejection message already covers it). Never
    raises — every failure mode here degrades to "say nothing more," since
    the mutation itself was already reported by the caller.
    """
    continuation_ref = getattr(contract, "continuation_ref", None)
    if continuation_ref is None:
        return None
    contract_id = getattr(contract, "contract_id", "?")
    try:
        from session_store import lead_sessions
        from commercial_completion_routing import (
            CommercialCompletionRouter, serialize_completion_session,
        )
        state = lead_sessions.get_commercial_completion(
            continuation_ref.session_key, channel=continuation_ref.channel,
        )
        if not state:
            logger.info(
                "[DiamondPath] CONTINUATION_STALE_OR_MISMATCH: no parked session "
                "for contract=%s session_key=%s", contract_id, continuation_ref.session_key,
            )
            return None
        router = CommercialCompletionRouter(
            queue=lambda tool, payload, continuation_hint=None: _queue_approval_detailed(
                tool, payload, continuation_ref.session_key, continuation_ref.channel, "",
                trusted_source="deterministic_commercial_completion",
                continuation_hint=continuation_hint,
            )
        )
        outcome = router.resume_nested(
            state,
            expected_nested_entity=continuation_ref.nested_entity,
            expected_return_field=continuation_ref.return_field,
            expected_nonce=continuation_ref.nonce,
            canonical_record_id=canonical_record_id,
        )
        if outcome.status == "mismatch":
            logger.info(
                "[DiamondPath] CONTINUATION_STALE_OR_MISMATCH: contract=%s "
                "session_key=%s reason=%s",
                contract_id, continuation_ref.session_key, outcome.reason,
            )
            return None
        if outcome.status == "corrupted":
            logger.warning(
                "[DiamondPath] parked continuation corrupted or terminated, "
                "cleaning up: contract=%s session_key=%s reason=%s",
                contract_id, continuation_ref.session_key, outcome.reason,
            )
            abandoned = outcome.session_to_abandon.abandon_nested()
            lead_sessions.set_commercial_completion(
                continuation_ref.session_key, serialize_completion_session(abandoned),
                channel=continuation_ref.channel,
            )
            return None

        # outcome.status == "resumed"
        route = outcome.route
        if route.outcome == "CLARIFY":
            lead_sessions.set_commercial_completion(
                continuation_ref.session_key, serialize_completion_session(route.session),
                channel=continuation_ref.channel,
            )
            return route.prompt or "נא להשלים את הפרט הבא."
        if route.outcome == "BLOCK":
            lead_sessions.clear_commercial_completion(
                continuation_ref.session_key, channel=continuation_ref.channel,
            )
            return route.reason or None
        # TOOL — the parent completion is now itself complete and was queued
        # (recursively, through the SAME queue() bound above) for its own
        # approval — never a second writer, never a duplicate final reply
        # here: _queue_approval_detailed() already sent its own separate
        # owner-facing approval prompt as a side effect of that queue() call,
        # exactly like every other deterministic completion queue.
        lead_sessions.clear_commercial_completion(
            continuation_ref.session_key, channel=continuation_ref.channel,
        )
        return _finalize_deterministic_queue_outcome(
            route.queue_outcome or {}, continuation_ref.session_key, None,
            "DeterministicCommercialCompletion",
            "לא הצלחתי להעביר את הפעולה לאישור.",
        )
    except Exception:
        logger.error(
            "[DiamondPath] continuation resolution failed unexpectedly: contract=%s",
            contract_id, exc_info=True,
        )
        return None


# BUG-DIAMOND-OPTIONAL-ENRICHMENT-GATES-CREATION (06/09/2026, owner
# architecture correction): the Deal completion flow had become a
# mandatory full-record gate — deal_type/relationship_type/currency/
# commercial_status/expected_value were required=ALWAYS in
# commercial_completion.py despite the canonical writer always treating
# them as optional. Fixed there (required fields gate creation; optional
# fields enrich after creation) — the two functions below implement the
# "offer enrichment after creation" half: once crm_create_deal succeeds,
# offer to collect these five fields, one at a time, writing them via the
# SAME approval-gated airtable_update() tool already used everywhere else
# (never a second Deal writer, never a bypassed approval). An optional
# field's failure never fails or rolls back the already-created Deal —
# every branch below either re-asks the same field or ends the flow
# leaving the Deal exactly as it already is.
_DEAL_ENRICHMENT_FIELDS: tuple[str, ...] = (
    # DIAMOND — BUSINESS FIELDS MIGRATION (06/09/2026, owner architecture
    # correction): "deal_type"/"relationship_type" mixed several distinct
    # business dimensions into two fields — replaced by three fields, each
    # representing exactly one dimension (see DealFields.BUSINESS_DEAL_TYPE's
    # own comment; the old fields are compat-only now, no longer asked
    # about here).
    "business_deal_type", "relationship_role", "engagement_duration",
    "currency", "commercial_status",
    # BUG-DIAMOND-EXPECTED-VALUE-RANGE (06/09/2026, owner architecture
    # correction): a single scalar "expected_value" number is the wrong
    # business contract for a Deal whose value is often only an estimate —
    # replaced with a basis + a bucketed range + optional notes. Order
    # matters: engagement_duration (above) is answered first, so by the
    # time this loop reaches "estimated_value_basis" it can derive the
    # basis from it (see _advance_past_derivable_deal_fields()) and skip
    # asking a redundant question.
    "estimated_value_basis", "estimated_value_range", "estimated_value_notes",
)
_ENRICHMENT_SKIP_WORDS = frozenset({"דלג", "skip", "לדלג"})

# DIAMOND REMEDIATION D2 (בטל vs לא): "לא"/"דוחה"/"no"/"n"/"❌" answer a
# yes/no-SHAPED prompt (decline just that one thing — the offer itself at
# OFFER stage, or "no notes" for a TEXT field) and never mean "abort the
# whole enrichment flow." Only this narrower subset genuinely means "stop
# everything" regardless of which field is active — kept separate from the
# broader _CANCEL_WORDS (module-level, shared with every other confirm/
# cancel surface in this file) specifically so a TEXT field's "no answer"
# semantics can be told apart from a real abort. See
# _handle_deal_enrichment_reply()'s docstring for the full semantics table.
_ENRICHMENT_FULL_CANCEL_WORDS = frozenset({"בטל", "ביטול", "עצור", "cancel"})


def _is_fresh_deterministic_command(user_text: str) -> bool:
    """DIAMOND REMEDIATION D2 — the SAME deterministic classifier boundary
    BUG-S2C-STALE-SESSION-SWALLOWS-NEW-COMMAND already trusts to detect a
    brand-new, well-formed business command arriving while a stale
    commercial_completion session is parked (see that block further below
    in this file). Reused verbatim here, rather than re-implemented, so a
    parked Deal enrichment offer/loop gets the identical escape hatch and
    the two can never silently drift apart. No fuzzy/AI intent detection —
    exact structural parse only, via the same parse_deterministic_* helpers
    route_request() itself would use to classify this text as a genuine new
    command."""
    from lead_deal_link import parse_direct_link_text, is_promote_lead_trigger
    from core.deterministic_commercial_update import parse_deterministic_commercial_update
    return bool(
        parse_deterministic_create_task(user_text).certain
        or parse_deterministic_create_deal(user_text).domain_resolved
        or parse_deterministic_commercial_completion(user_text).certain
        or parse_direct_link_text(user_text) is not None
        or is_promote_lead_trigger(user_text)
        # Phase 4C (live-found, 23/09/2026): a genuinely fresh, well-formed
        # commercial UPDATE command ("תעדכן בעסקה X את...") was still being
        # swallowed as a literal answer to a stale parked commercial_
        # completion CREATE session — the exact BUG-S2C-STALE-SESSION-
        # SWALLOWS-NEW-COMMAND failure class above, just for a command
        # family that didn't exist yet when that fix was written. Gated on
        # `matched` (not `certain`) so a guard-recognized-but-incomplete
        # UPDATE also escapes to its own deterministic CLARIFY, never gets
        # silently treated as a deal-name answer for the old session.
        or parse_deterministic_commercial_update(user_text).matched
    )


def _close_deal_enrichment_for_fresh_command(
    chat_id: str, channel: str, state: dict, user_text: str,
) -> None:
    """DIAMOND REMEDIATION D2 (fresh-command escape, mirrors
    commercial_completion's own BUG-S2C-STALE-SESSION-SWALLOWS-NEW-COMMAND
    fix): closes a parked Deal enrichment offer/loop the same way
    _handle_deal_enrichment_reply()'s own _finish() does — flush any
    already-collected optional field(s) via the same airtable_update()
    approval queue every other enrichment write uses, then clear the parked
    state — but deliberately returns nothing. The turn's ONE user-facing
    response is the fresh command's own routing result (run normally right
    after this call returns), never a second message about the enrichment
    closure itself. A failure to queue already-collected fields is logged
    only and never blocks the fresh command from routing — the same "an
    optional field's failure never rolls back the already-created Deal"
    guarantee _handle_deal_enrichment_reply() gives applies here too."""
    from session_store import lead_sessions
    from airtable_schema import Tables
    lead_sessions.clear_deal_enrichment_offer(chat_id, channel=channel)
    collected = dict(state.get("collected") or {})
    if not collected:
        return
    record_id = state.get("record_id") or ""
    try:
        _queue_approval_detailed(
            "airtable_update",
            {"table": Tables.DEALS, "record_id": record_id, "fields": collected},
            chat_id, channel, user_text,
            trusted_source="deterministic_commercial_completion",
        )
    except Exception:
        logger.warning(
            "[DealEnrichment] failed to flush collected fields on fresh-command "
            "escape for record=%s", record_id, exc_info=True,
        )


def _advance_past_derivable_deal_fields(remaining: list, collected: dict) -> tuple[list, dict]:
    """BUG-DIAMOND-EXPECTED-VALUE-RANGE, updated by DIAMOND — BUSINESS
    FIELDS MIGRATION: never ask "estimated_value_basis" when the Deal's
    own already-collected engagement_duration already establishes it
    (reuses commercial_completion.derive_estimated_value_basis() — the
    SAME derivation rule, not a duplicate). `collected` is keyed by
    Airtable field name (it doubles as the eventual airtable_update
    payload), so this reads it that way rather than going through
    CommercialCompletionWriter's internal field-name-keyed
    resolved_values()/ValueSource.DERIVED machinery, which assumes a
    different data shape."""
    from airtable_schema import DealFields
    from commercial_completion import derive_estimated_value_basis
    remaining = list(remaining)
    collected = dict(collected)
    while remaining and remaining[0] == "estimated_value_basis":
        derived = derive_estimated_value_basis(
            collected.get(DealFields.ENGAGEMENT_DURATION, ""),
        )
        if derived is None:
            break
        collected[DealFields.ESTIMATED_VALUE_BASIS] = derived
        remaining = remaining[1:]
    return remaining, collected


def _deal_enrichment_prompt(field_name: str, collected: dict) -> tuple[str, tuple]:
    """BUG-DIAMOND-EXPECTED-VALUE-RANGE: "estimated_value_range" gets a
    contextual prompt naming what the range is denominated in (never the
    flat, removed "מה השווי הצפוי?") — every other field keeps the generic
    presentation-driven prompt, unchanged.

    Returns (prompt_text, choices) — BUG-DIAMOND-ENRICHMENT-RUNTIME-SWEEP,
    item 1: the text keeps the existing "אפשרויות: ..." fallback listing
    unchanged (still shown if a keyboard can't be attached), while `choices`
    lets the caller also attach real inline buttons via the same
    out_meta["commercial_completion_choices"] mechanism the main
    (non-enrichment) completion flow already uses."""
    from commercial_completion_routing import CommercialCompletionRouter
    if field_name != "estimated_value_range":
        presentation = CommercialCompletionRouter._presentation("deal", field_name)
        return presentation["prompt"], tuple(presentation["choices"])
    from airtable_schema import DealFields, EstimatedValueBasis
    basis = collected.get(DealFields.ESTIMATED_VALUE_BASIS)
    base_prompt = {
        EstimatedValueBasis.MONTHLY: "מה טווח השווי החודשי המשוער?",
        EstimatedValueBasis.TOTAL: "מה טווח השווי הכולל המשוער?",
        EstimatedValueBasis.ONE_OFF: "מה טווח השווי המשוער של העסקה החד-פעמית?",
    }.get(basis, "מה טווח השווי המשוער?")
    presentation = CommercialCompletionRouter._presentation("deal", field_name)
    choices = tuple(presentation["choices"])
    options = " / ".join(choices)
    text = f"{base_prompt}\nאפשרויות: {options}" if options else base_prompt
    return text, choices


def _offer_deal_enrichment(chat_id: str, channel: str, record_id: str) -> str:
    """Persist a fresh enrichment offer for a just-created Deal and return
    the offer prompt text. Never raises — a failure to persist just means
    the offer isn't followed up on next turn, never that the Deal write
    itself is affected (this runs strictly after crm_create_deal already
    succeeded)."""
    try:
        from session_store import lead_sessions
        lead_sessions.set_deal_enrichment_offer(
            chat_id,
            {"stage": "offer", "record_id": record_id,
             "remaining_fields": list(_DEAL_ENRICHMENT_FIELDS), "collected": {}},
            channel=channel,
        )
    except Exception:
        logger.warning("[DealEnrichment] failed to persist offer for record=%s", record_id, exc_info=True)
        return ""
    return (
        "העסקה נוצרה בהצלחה. רוצה להשלים פרטים נוספים "
        "(סוג עסקה, אופי קשר, משך התקשרות, מטבע, סטטוס מסחרי, הערכת שווי)? "
        "השב 'כן' או 'לא'."
    )


from dataclasses import dataclass as _diamond_continuation_dataclass


@_diamond_continuation_dataclass
class DiamondContinuationOutcome:
    """DIAMOND REMEDIATION D1 — structured result of the ONE shared
    post-approval continuation hook (_apply_diamond_post_approval_
    continuation), consumed identically by both approval ingress paths
    (Telegram button callback and typed-text confirmation).

    Deliberately presentation-free: each caller formats/delivers
    `resume_text`/`enrichment_offer_text` itself (the callback path
    composes one Telegram message and builds its own keyboard from
    `enrichment_offer_choices`; the typed-confirmation path appends the
    text to its own reply and threads `enrichment_offer_choices` through
    out_meta["commercial_completion_choices"] — the SAME generic
    keyboard-attach mechanism both the plain-text-reply webhook path and
    the "commercial_completion:" callback branch already read for every
    other completion prompt, see _deal_enrichment_prompt()'s docstring)."""
    resume_text:               str | None = None
    enrichment_offer_text:     str | None = None
    enrichment_offer_choices:  tuple | None = None


def _apply_diamond_post_approval_continuation(
    contract_after, lifecycle_result,
    *, origin_chat_id: str | None = None, origin_channel: str | None = None,
) -> DiamondContinuationOutcome:
    """DIAMOND REMEDIATION D1 — the ONE shared post-approval continuation
    hook. Both approval ingress paths — the Telegram button callback
    (_handle_approval_callback_impl) and typed-text confirmation
    (core.action_gateway.ActionGateway.route_confirmation_word ->
    _resolve_single_contract) — call this immediately after their own
    approve_with_lifecycle_result() call succeeds, so a successful approval
    drives the SAME downstream continuation regardless of how the user
    answered. Before this, the nested-parent-resume and Deal-enrichment-
    offer behavior lived exclusively inside the callback path; a typed
    "כן"/"מאשר" approving the same contract executed the underlying write
    but silently skipped both.

    Consumes ONLY authoritative, already-verified lifecycle output — never
    re-reads or infers whether the write probably succeeded:
      - contract_after: the ActionContract re-fetched from the ledger AFTER
        approve_with_lifecycle_result() returned — its real terminal
        status, tool_name, continuation_ref.
      - lifecycle_result: the ApprovalLifecycleResult approve_with_
        lifecycle_result() itself returned for THIS call — evidence_ref/
        evidence_status come from here, never fabricated or re-derived.

    Only continues when contract_after genuinely reached a completed/
    executed terminal state. A rejected, still-pending, failed, or
    outcome-unknown contract yields an all-None outcome — no continuation,
    no enrichment offer. This is what makes "rejected/failed approval does
    not continue" hold structurally, not by caller discipline.

    Exactly-once is inherited, not reimplemented here: both callers only
    ever reach this function from the branch that itself just called
    approve_with_lifecycle_result() on a contract TC8 (_tc8_claim_contract)
    had exclusively claimed and that was still "pending" immediately before
    that call. A contract already terminal from an earlier call never
    re-enters that branch on either path (find_live_contracts() only
    returns pending contracts; the callback path's own
    BUG-STALE-CALLBACK-FALLTHROUGH guard short-circuits an already-terminal
    contract before ever calling approve_with_lifecycle_result() again) —
    so this hook cannot fire twice for the same successful approval.

    Nested Diamond continuation (resuming a parked parent Deal after a
    nested Contact/Organization approval) is delegated unchanged to
    _resolve_diamond_path_continuation() — keyed entirely off
    contract.continuation_ref, never off which ingress path called it, so
    its own behavior is unchanged beyond now also being reachable from
    typed confirmation.

    Deal enrichment offer is delegated unchanged to _offer_deal_enrichment()
    — same "crm_create_deal succeeded with verified evidence" gate as
    before, evaluated identically regardless of ingress. origin_chat_id/
    origin_channel decide only WHERE the offer is persisted/shown — never
    whether it fires. Both default to None, in which case they are read
    directly off contract_after itself (ActionContract.origin_chat_id/
    origin_channel — the same values propose_action() stored when this
    contract was first queued, and the authoritative single source of
    truth for "where this approval originated," rather than a second copy
    threaded separately through each caller). The callback path still
    passes them explicitly (unchanged from before this remediation); the
    typed-confirmation path's post_approval_hook adapter
    (_diamond_post_approval_hook, below) omits them and relies on this
    default.
    """
    outcome = DiamondContinuationOutcome()
    if contract_after is None or contract_after.status not in ("completed", "executed"):
        return outcome
    if origin_chat_id is None:
        origin_chat_id = getattr(contract_after, "origin_chat_id", "") or ""
    if origin_channel is None:
        origin_channel = getattr(contract_after, "origin_channel", "") or ""
    record_id = (
        lifecycle_result.evidence_ref
        if lifecycle_result is not None
        and lifecycle_result.evidence_status == "verified_write_success"
        else ""
    )
    outcome.resume_text = _resolve_diamond_path_continuation(contract_after, record_id)
    if contract_after.tool_name == "crm_create_deal" and record_id:
        offer_text = _offer_deal_enrichment(origin_chat_id, origin_channel, record_id)
        if offer_text:
            outcome.enrichment_offer_text = offer_text
            outcome.enrichment_offer_choices = ("כן", "לא")
    # Phase 4C — stamp "the record we just created" for any commercial CREATE
    # (Deal/Payment Term/Payment), not just Deal, so a follow-up deterministic
    # UPDATE referencing "שיצרנו עכשיו"/"האחרון" can resolve it. Uses the same
    # verified-evidence record_id computed above — never a guess.
    _last_create_entity = {
        "crm_create_deal": "deal",
        "crm_create_payment_term": "payment_term",
        "crm_create_charge_payment": "payment",
    }.get(contract_after.tool_name)
    if _last_create_entity and record_id:
        try:
            from session_store import lead_sessions as _lc_sessions
            _lc_sessions.set_last_commercial_create(
                origin_chat_id, _last_create_entity, record_id, channel=origin_channel,
            )
        except Exception:
            logger.warning(
                "[Phase4C] failed to stamp last_commercial_create entity=%s", _last_create_entity, exc_info=True,
            )
    return outcome


def _diamond_post_approval_hook(contract_after, lifecycle_result) -> DiamondContinuationOutcome:
    """DIAMOND REMEDIATION D1 — the exact 2-argument callable shape
    core.action_gateway.ActionGateway.route_confirmation_word()'s
    `post_approval_hook` dependency-injection parameter expects (see its
    own docstring for why this is injected rather than imported: that
    module must never import app.py, even deferred). A thin adapter over
    _apply_diamond_post_approval_continuation() — origin_chat_id/
    origin_channel are deliberately omitted here so that function derives
    them from contract_after itself."""
    return _apply_diamond_post_approval_continuation(contract_after, lifecycle_result)


def _handle_deal_enrichment_reply(
    state: dict, chat_id: str, channel: str, user_text: str, out_meta: dict | None = None,
) -> str:
    """Advance (or end) a parked post-creation Deal enrichment offer/loop.

    Never touches the Deal itself except through one accumulated
    airtable_update() call, queued through the exact same
    _queue_approval_detailed() boundary every other deterministic
    completion uses — never a second writer, never a bypassed approval.
    Declining, an invalid field answer, or abandoning mid-flow all leave
    the already-created Deal exactly as it is; only ever exactly one
    final reply string is returned per call, matching every other S2C
    turn in this file.

    `out_meta` (BUG-DIAMOND-ENRICHMENT-RUNTIME-SWEEP, item 1): when given,
    populated with the SAME "commercial_completion_choices"/
    "commercial_completion_choice_tokens" keys the main (non-enrichment)
    completion flow already uses — the existing generic keyboard-attach
    logic (both the plain-text reply path and the "commercial_completion:"
    callback handler) reads these unchanged, so every finite-choice
    enrichment prompt gets real inline buttons, the same infra, no new
    callback prefix.

    DIAMOND REMEDIATION D2 — frozen כן/לא/דלג/בטל semantics, one token never
    silently meaning two different scopes within the same stage:

      Stage       | כן              | לא                | דלג             | בטל
      ------------|-----------------|--------------------|-----------------|------------------
      OFFER       | enter loop      | decline enrichment | decline (=לא)   | decline (=לא)
      SELECT      | (a real choice) | cancel WHOLE loop  | skip this field | cancel WHOLE loop
      TEXT        | (stored as text)| skip this field    | skip this field | cancel WHOLE loop

      - "כן"/"לא" also accept every global confirm/cancel synonym (✅/ok/
        אוקי/בצע/קדימה/... via _CONFIRM_WORDS, already-union'd via
        _CANCEL_WORDS for decline) — never a second, narrower duplicated
        word list a user can dead-end against.
      - At OFFER, לא/דלג/בטל are deliberately equivalent (nothing has
        started yet, so "skip" and "cancel" both just mean "don't enter the
        loop") — the 3-way split only matters once collection is under way.
      - At a SELECT field, לא is not a valid field value (the field isn't
        yes/no-shaped) so it — like בטל — cancels the remaining loop;
        only דלג skips just the current field.
      - At a TEXT field (estimated_value_notes, prompted as a yes/no-shaped
        question), לא/דלג both mean "skip just this field, no notes" —
        _ENRICHMENT_FULL_CANCEL_WORDS (בטל/ביטול/עצור/cancel) is the
        narrower subset that still aborts the whole loop; any other free
        text is stored as the literal note.
    """
    from session_store import lead_sessions
    from airtable_schema import Tables
    from commercial_completion import (
        ENTITY_CONTRACTS, InputType, InvalidValueError, validate_value, _coerce_value,
    )
    from commercial_completion_routing import (
        CommercialCompletionRouter, _CREATE_CONFIRM_WORDS, _CREATE_DECLINE_WORDS,
    )
    from commercial_completion_ux import resolve_estimated_value_choice, resolve_select_answer

    record_id = state.get("record_id") or ""
    stage = state.get("stage") or "offer"
    remaining = list(state.get("remaining_fields") or [])
    collected = dict(state.get("collected") or {})
    choice = user_text.strip()
    choice_fold = choice.casefold()

    def _set_choices(choices: tuple) -> None:
        if out_meta is not None and choices:
            out_meta["commercial_completion_choices"] = tuple(choices)
            out_meta["commercial_completion_choice_tokens"] = None

    def _finish(final_text: str) -> str:
        lead_sessions.clear_deal_enrichment_offer(chat_id, channel=channel)
        if not collected:
            return final_text
        queue_outcome = _queue_approval_detailed(
            "airtable_update",
            {"table": Tables.DEALS, "record_id": record_id, "fields": collected},
            chat_id, channel, user_text,
            trusted_source="deterministic_commercial_completion",
        )
        # BUG-DIAMOND-ENRICHMENT-RUNTIME-SWEEP, item 4 ("one answer, one
        # owner"): _queue_approval_detailed() already proactively sends the
        # owner an interactive "⏳ בקשת אישור..." message as a side effect
        # when it successfully queues a NEW contract (bot.send_message()
        # inside _queue_approval_detailed_impl()) — re-embedding its
        # outcome["message"] here too would be a SECOND, untracked message
        # to the same chat (the normal single-owner case), on top of
        # `final_text` itself ("תודה!"/"בוטלה"), which then reads as
        # self-contradictory. _finalize_deterministic_queue_outcome() is
        # the ONE shared helper every other deterministic queue-then-approve
        # turn in this file routes through for exactly this reason (see its
        # own docstring, BUG-CRM-BYPASS-DEAL-DUPLICATE-REPLY) — when it
        # detects the owner was already notified in this same chat, the
        # completion layer's own reply (including `final_text`) is
        # correctly suppressed entirely, leaving exactly one message: the
        # Gateway's own approval prompt.
        return _finalize_deterministic_queue_outcome(
            queue_outcome, chat_id, out_meta, "DealEnrichment", final_text,
        )

    def _persist_and_ask(remaining_fields: list, collected_fields: dict) -> str:
        """Skip any auto-derivable field(s), then either ask the next real
        field or finish if none remain — the single path every advance
        (accept/skip/valid-answer) below goes through, so the derivation
        skip can never be missed on one branch and applied on another."""
        remaining_fields, collected_fields = _advance_past_derivable_deal_fields(
            remaining_fields, collected_fields,
        )
        if not remaining_fields:
            return _finish("תודה! הפרטים הנוספים הועברו לאישור." if collected_fields else
                            "תודה! העסקה נשארת כפי שנוצרה.")
        lead_sessions.set_deal_enrichment_offer(
            chat_id,
            {"stage": "collecting", "record_id": record_id,
             "remaining_fields": remaining_fields, "collected": collected_fields},
            channel=channel,
        )
        prompt_text, choices = _deal_enrichment_prompt(remaining_fields[0], collected_fields)
        _set_choices(choices)
        return prompt_text

    if stage == "offer":
        # D2 semantics table (docstring above): לא/דלג/בטל are equivalent
        # at OFFER — nothing has started yet, so all three simply mean
        # "don't enter the loop."
        if (
            choice_fold in _CREATE_DECLINE_WORDS
            or choice_fold in _CANCEL_WORDS
            or choice_fold in _ENRICHMENT_SKIP_WORDS
        ):
            return _finish("בסדר, העסקה נשארת כפי שנוצרה.")
        # D2 (confirmation-synonym normalization): also accepts every
        # global confirm synonym (✅/ok/אוקי/בצע/קדימה/...), not just this
        # flow's own narrower _CREATE_CONFIRM_WORDS — a user must never hit
        # a dead end here merely for using a synonym that works everywhere
        # else in the bot.
        if choice_fold in _CREATE_CONFIRM_WORDS or choice_fold in _CONFIRM_WORDS:
            if not remaining:
                return _finish("אין פרטים נוספים להשלים — העסקה כבר מלאה.")
            return _persist_and_ask(remaining, collected)
        # Unrecognized reply: re-render the exact same offer rather than
        # silently reinterpreting free text or dropping the offer.
        _set_choices(("כן", "לא"))
        return (
            "לא הבנתי. רוצה להשלים פרטים נוספים לעסקה שכבר נוצרה? השב 'כן' או 'לא'."
        )

    # stage == "collecting"
    current = remaining[0] if remaining else None
    if current is None:
        return _finish("אין פרטים נוספים להשלים — העסקה כבר מלאה.")

    contract = ENTITY_CONTRACTS["deal"].field(current)

    # BUG-DIAMOND-ENRICHMENT-RUNTIME-SWEEP, item 3 ("local 'לא' must own
    # the notes question"): estimated_value_notes is free text, prompted as
    # a yes/no-shaped question ("יש הערות על השווי המשוער?") — a decline
    # word answering IT means "no notes for this optional field," never
    # "cancel the whole enrichment." State-local field semantics outrank
    # the blanket cross-field _CANCEL_WORDS set here, the same precedence
    # invariant already used for a pending nested-create CREATE_CONFIRM
    # (see _has_pending_nested_create_confirm()'s docstring) — applied one
    # level down, to a single field's own answer rather than the whole
    # turn. Any other free text is stored as the literal note.
    if contract.input_type == InputType.TEXT:
        # D2 semantics table: בטל (unlike לא/דלג) still aborts the WHOLE
        # loop even at a TEXT field — previously conflated with the
        # "skip just this field" branch below, which meant a real cancel
        # word could never actually cancel anything once a TEXT field was
        # active. Checked first, narrower than _CANCEL_WORDS.
        if choice_fold in _ENRICHMENT_FULL_CANCEL_WORDS:
            return _finish("ההשלמה בוטלה. העסקה נשארת כפי שנוצרה.")
        if choice_fold in _CANCEL_WORDS or choice_fold in _ENRICHMENT_SKIP_WORDS:
            return _persist_and_ask(remaining[1:], collected)
        collected[contract.airtable_field] = choice
        return _persist_and_ask(remaining[1:], collected)

    if choice_fold in _CANCEL_WORDS:
        return _finish("ההשלמה בוטלה. העסקה נשארת כפי שנוצרה.")

    if choice_fold in _ENRICHMENT_SKIP_WORDS:
        return _persist_and_ask(remaining[1:], collected)

    # BUG-DIAMOND-ENRICHMENT-RUNTIME-SWEEP, item 2 (normalized SELECT
    # input), updated by DIAMOND — BUSINESS FIELDS MIGRATION §5: a
    # clicked/typed answer must tolerate harmless formatting noise (case,
    # surrounding whitespace, a stray leading/trailing "/", a missing
    # thousands-comma) without ever fuzzy/substring-matching — exact match
    # only, after normalization. estimated_value_basis/estimated_value_range/
    # commercial_status go through their documented Hebrew-label map first
    # (resolve_estimated_value_choice) since Commercial Status is now
    # display-translated the same way; every other SELECT field (deal_type,
    # relationship_type, business_deal_type, relationship_role,
    # engagement_duration, currency) has no separate label layer — its
    # stored value already IS the displayed choice — so it matches directly
    # against its own canonical choices via resolve_select_answer. No match
    # at all (including a genuinely ambiguous/garbled answer that
    # normalizes to more than one choice) falls through to the ORIGINAL
    # text, so validate_value() still rejects it with the normal "must be
    # one of <choices>" BLOCK — never silently accepted, never a value
    # invented or guessed.
    if current in ("estimated_value_basis", "estimated_value_range", "commercial_status"):
        lookup_choice = resolve_estimated_value_choice(current, choice)
    else:
        lookup_choice = resolve_select_answer(choice, contract.choices)
    validated_choice = lookup_choice if lookup_choice is not None else choice

    try:
        validate_value(contract, validated_choice)
    except InvalidValueError as exc:
        field_label = CommercialCompletionRouter._presentation("deal", current)["user_label"] or current
        safe_reason = CommercialCompletionRouter._validation_failure_message("deal", current, exc)
        _set_choices(tuple(CommercialCompletionRouter._presentation("deal", current)["choices"]))
        return (
            f"לא הצלחתי לשמור את {field_label}. {safe_reason}\n"
            "העסקה כבר נוצרה. אפשר להזין ערך אחר או לדלג."
        )

    collected[contract.airtable_field] = _coerce_value(contract, validated_choice)
    return _persist_and_ask(remaining[1:], collected)


def _handle_approval_callback_impl(cq) -> None:
    """מטפל בלחיצה על ✅/❌ של בקשת אישור."""
    from event_bus import bus

    data = cq.data or ""
    if ":" not in data:
        bot.answer_callback_query(cq.id, "⚠️ נתוני callback לא תקינים")
        return

    callback_parts = data.split(":", 2)
    action = callback_parts[0]
    action_id = callback_parts[1]
    callback_contract_id = callback_parts[2] if len(callback_parts) == 3 else ""

    if action in ("approve", "reject"):
        approver_chat_id = str(getattr(cq.from_user, "id", "") or "")
        approver_identity = resolve_identity("telegram", approver_chat_id)
        if not (approver_identity.is_owner or approver_identity.can("actions.approve")):
            logger.warning(
                f"[Approval] unauthorized {action} attempt {action_id} "
                f"by {_sanitize_id(approver_identity.user_id)} role={approver_identity.role}"
            )
            bot.answer_callback_query(cq.id, "⛔ אין לך הרשאה לאשר פעולה זו")
            return

        # New PR1 buttons carry the exact ActionContract id. This makes a
        # replay resolvable after the one-shot EventBus item has been popped,
        # without inventing Session state or guessing by fingerprint.
        if callback_contract_id and _flag_enabled("FEATURE_ACTION_GATEWAY"):
            from core.action_gateway import action_gateway as _callback_gateway
            _callback_result = _callback_gateway.lifecycle_result(
                callback_contract_id, repeated=True,
            )
            if _callback_result.canonical_state != "pending":
                _callback_contract = _callback_gateway.find_contract(callback_contract_id)
                bot.answer_callback_query(
                    cq.id, "↩️ בוטל" if action == "reject" else "✅ התקבל",
                )
                _deliver_callback_final(
                    cq,
                    origin_channel=getattr(_callback_contract, "origin_channel", "telegram"),
                    origin_chat_id=getattr(_callback_contract, "origin_chat_id", approver_chat_id),
                    canonical_user_id=getattr(_callback_contract, "canonical_user_id", ""),
                    action_id=action_id,
                    tool_name=getattr(_callback_contract, "tool_name", ""),
                    text=_callback_result.safe_user_message,
                )
                return

    if action == "approve":
        # BUG-SB-02: peek the bus item (without consuming) to resolve fingerprint →
        # ActionContract.status. Block if already executed/rejected before dispatching.
        # action_id is an event_bus key, NOT a contract_id — must go via fingerprint.
        # BUG-POST-COMPLETION-FALLTHROUGH: this used to call bus.get(), which does
        # not exist on EventBus (only pop() is exposed there) — every invocation
        # raised AttributeError, silently swallowed below as "non-blocking", so
        # this entire pre-check never actually ran. bus.peek() is the real
        # non-destructive read (see event_bus.py).
        try:
            from feature_flags import is_enabled as _flag_sb02
            if _flag_sb02("FEATURE_ACTION_GATEWAY"):
                _peek_item = bus.peek(action_id)
                if _peek_item:
                    _peek_payload = _peek_item.get("payload", {})
                    _peek_tool    = _peek_payload.get("tool_name", "")
                    _peek_inputs  = _peek_payload.get("tool_inputs", {})
                    _peek_uid     = _peek_payload.get("canonical_user_id", "")
                    _peek_tid     = _peek_payload.get("tenant_id", "boss_hq")
                    if _peek_tool and _peek_uid:
                        from core.action_gateway import action_gateway as _gw_sb02
                        _fp_sb02 = _gw_sb02.compute_business_fingerprint(
                            _peek_tid, _peek_uid, _peek_tool,
                            _gw_sb02.normalize_payload(_peek_inputs),
                        )
                        _contract_sb02 = _gw_sb02._ledger.find_by_fingerprint(_fp_sb02)
                        if _contract_sb02 is not None:
                            _peek_label = _peek_item.get("label") or _describe_tool_call(_peek_tool, _peek_inputs)
                            if _contract_sb02.status in ("completed", "executed"):
                                bot.answer_callback_query(cq.id, "✅ פעולה זו כבר בוצעה")
                                _notify_stale_or_resolved_callback(
                                    cq, notify_chat_id=approver_chat_id,
                                    label=_peek_label, state_text="כבר בוצעה",
                                )
                                logger.info(
                                    "[ActionGateway] SB-02: blocked duplicate callback "
                                    "action_id=%s contract=%s tool=%s status=executed",
                                    action_id, _contract_sb02.contract_id, _peek_tool,
                                )
                                return
                            if _contract_sb02.status == "rejected":
                                bot.answer_callback_query(cq.id, "❌ פעולה זו בוטלה")
                                _notify_stale_or_resolved_callback(
                                    cq, notify_chat_id=approver_chat_id,
                                    label=_peek_label, state_text="כבר בוטלה",
                                )
                                return
        except Exception as _sb02_exc:
            logger.warning("[ActionGateway] SB-02 status pre-check failed (non-blocking): %s", _sb02_exc)

        # atomic pop — בדיקת TTL ומחיקה בצעד אחד
        item = bus.pop(action_id)
        if not item:
            # BUG-158: לפני שמכריזים "אינה זמינה", בודקים אם ה-
            # callback_contract_id של הכפתור עצמו עדיין מצביע על
            # ActionContract חי ו-pending — ראו את ה-docstring של
            # _recover_pending_item_from_contract() להסבר למה הבדיקה
            # שמבוססת רק על EventBus הייתה שגויה.
            item = _recover_pending_item_from_contract(callback_contract_id)
        if not item:
            # No payload was ever available (SB-02's own peek above would
            # have found the same nothing) — no specific action to name,
            # but still give a persistent result, not just the popup. See
            # _notify_missing_or_expired_callback()'s own comment for why
            # this is a dedicated single-phrase notice rather than the
            # generic _notify_stale_or_resolved_callback() template.
            _notify_missing_or_expired_callback(cq, approver_chat_id)
            return

        payload          = item["payload"]
        tool_name        = payload.get("tool_name")   # absent on non-tool approvals
        user_chat_id     = payload.get("user_chat_id", item.get("chat_id", ""))
        channel          = payload.get("channel", "telegram")
        # Stage A: route notify to the channel the user actually requested from
        origin_channel   = payload.get("origin_channel", channel)
        origin_chat_id   = payload.get("origin_chat_id", user_chat_id)
        canonical_user_id = payload.get("canonical_user_id", "")

        # BUG-112: bus.pop() above only enforced event_bus.py's OWN, separate
        # 30-minute PendingActionsStore TTL — not the 10-minute window
        # actually advertised to the user on the button ("פג תוקף בעוד 10
        # דקות"). Enforce that SAME _PENDING_APPROVAL_TTL independently here,
        # for every "approve" callback (tool AND non-tool), before any
        # dispatch/execute decision is made. The bus item is already gone
        # (popped above) regardless of this check's outcome — this only
        # decides whether execution may proceed.
        _item_created_raw = item.get("created")
        if _item_created_raw:
            try:
                from datetime import datetime as _dt_stale
                _age_seconds = (
                    _dt_stale.now() - _dt_stale.fromisoformat(_item_created_raw)
                ).total_seconds()
            except (ValueError, TypeError) as _ts_exc:
                logger.warning(
                    "[Approval] TTL check: malformed created timestamp %r "
                    "(%s) — not treated as stale", _item_created_raw, _ts_exc,
                )
                _age_seconds = 0.0
            if _age_seconds > _PENDING_APPROVAL_TTL:
                _reject_stale_telegram_approval(cq, item, action_id, approver_chat_id)
                return

        # DIAMOND PATH nested-entity approval continuation: populated only
        # on the tool-approval branch below, for a contract that actually
        # carried a continuation_ref. None here covers every other branch
        # (non-tool approvals never carry one) so it is always safe to
        # reference at the single final-message composition point.
        _diamond_resume_text = None
        # BUG-DIAMOND-OPTIONAL-ENRICHMENT-GATES-CREATION: populated only
        # when this exact approval was a crm_create_deal execution that
        # succeeded — offers post-creation enrichment for the five V2
        # fields that no longer gate creation itself. Same single-message
        # composition point as _diamond_resume_text above.
        _enrichment_offer_text = None
        # BUG-DIAMOND-ENRICHMENT-RUNTIME-SWEEP, item 1: real כן/לא inline
        # buttons for the offer above — this specific message is delivered
        # through _deliver_callback_final() (an edit of the original
        # approval message), not the generic out_meta-driven keyboard
        # attachment every later enrichment prompt uses, so the keyboard is
        # built directly here instead.
        _enrichment_offer_keyboard = None

        if not tool_name:
            # Non-tool approval — emit {action}.confirmed event
            bus_action = item.get("action", "")
            logger.info(f"[Approval] non-tool confirm {action_id} | action={bus_action}")
            from event_bus import bus as _bus
            result = _bus.emit(f"{bus_action}.confirmed", payload, user_chat_id)
            if result is None:
                result = f"⚠️ אין handler ל-{bus_action} — הפעולה לא בוצעה."
                logger.error(f"[Approval] no handler for {bus_action}.confirmed")
        else:
            tool_inputs = payload.get("tool_inputs", {})
            identity    = resolve_identity(channel, user_chat_id)

            # TurnCoordinator Phase 0 — observation only (see
            # docs/architecture/turn-coordinator/). Extends coverage from
            # run_agent() (text turns) to the Telegram approval callback —
            # AP-02 in TURN_OWNERSHIP_EXTENSION.md, where the reply is
            # Gateway-authored, not agent-authored, and where a Case C1
            # multi-contract conflict is just as observable as at turn
            # start. No session_snapshot here (not a lead-preview context);
            # no pre-fetched live_contracts (this handler doesn't already
            # query it elsewhere, unlike run_agent()'s "1.65" — one read
            # here is the baseline, not an amplification of an existing one).
            _build_and_log_turn_envelope(
                identity, user_chat_id, None, entry_point="telegram_callback",
            )

            try:
                enforce(tool_name, identity)
            except ToolDenied as e:
                logger.warning(
                    f"[Approval] denied approved action {action_id} | "
                    f"{tool_name} | user={_sanitize_id(identity.user_id)} role={identity.role}: {e}"
                )
                bot.answer_callback_query(cq.id, "⛔ הפעולה כבר אינה מורשית")
                return

            # PR-0C: prefer executing through the frozen ActionGateway contract
            # (approve() = the single claim -> dispatch -> verify -> status
            # boundary) over re-implementing those same steps by hand here,
            # when a live contract exists for this fingerprint. Falls back to
            # the pre-migration direct dispatch_tool() call if no contract is
            # found (e.g. the shadow-mode propose_action() at _queue_approval
            # time failed silently, or FEATURE_ACTION_GATEWAY is off) — never
            # a new failure mode versus today. approver_role/approver here are
            # deliberately the button-clicking approver_identity (BUG-074: the
            # actual authenticated approver, never the original requester's
            # identity) — dispatch itself still executes scoped to the
            # requester, via contract.actor_role/actor_external_id already
            # captured by _queue_approval()'s propose_action(identity=...).
            _gw_contract_id = None
            _gw_terminal_reply = None
            _gw_terminal_contract_id = None
            _gw_terminal_status = None
            _tc8_context = None
            # STATIC-AUDIT-20260830 (follow-up 2/3): this lookup used to run
            # only when FEATURE_ACTION_GATEWAY was on, so a Telegram button
            # approval failed closed (LEGACY_GATEWAY_DISABLED, see the removed
            # `else` branch below) even against a live, valid contract
            # whenever the flag was off — while the free-text confirm path
            # (BUG-056, above in this same file) already looks up
            # ActionGateway contracts unconditionally, regardless of the
            # flag. Mirroring BUG-056 here: the flag no longer gates whether
            # a callback consults the Gateway, only whether propose_action()
            # additionally enforces at proposal time (see
            # _queue_approval_detailed_impl()). A button approval and a
            # free-text "כן" for the same contract now behave identically
            # regardless of FEATURE_ACTION_GATEWAY.
            try:
                from core.action_gateway import action_gateway as _gw_exec
                _contract_exec = _gw_exec.find_contract(
                    callback_contract_id or payload.get("contract_id", "")
                )
                if _contract_exec is None:
                    _fp_exec = _gw_exec.compute_business_fingerprint(
                        getattr(identity, "tenant_id", "boss_hq"),
                        canonical_user_id or identity.memory_key, tool_name,
                        _gw_exec.normalize_payload(tool_inputs),
                    )
                    _contract_exec = _gw_exec._ledger.find_by_fingerprint(_fp_exec)
                if _contract_exec:
                    if _contract_exec.status == "pending":
                        _gw_contract_id = _contract_exec.contract_id
                    elif _contract_exec.status in ("completed", "executed"):
                        _gw_terminal_reply = _gw_exec.lifecycle_result(
                            _contract_exec.contract_id, repeated=True,
                        ).safe_user_message
                        _gw_terminal_contract_id = _contract_exec.contract_id
                        _gw_terminal_status = _contract_exec.status
                    elif _contract_exec.status == "rejected":
                        _gw_terminal_reply = _gw_exec.lifecycle_result(
                            _contract_exec.contract_id, repeated=True,
                        ).safe_user_message
                        _gw_terminal_contract_id = _contract_exec.contract_id
                        _gw_terminal_status = _contract_exec.status
            except Exception as _gw_lookup_exc:
                logger.warning(
                    "[ActionGateway] contract lookup failed for execution — "
                    "falling back to legacy dispatch: %s", _gw_lookup_exc,
                )

            if _gw_terminal_reply:
                # BUG-POST-COMPLETION-FALLTHROUGH: the durable ActionContract for
                # this fingerprint already reached a terminal state (e.g. approved
                # via a text confirmation on this or another channel, while a
                # stale Telegram approval button for the same action was still
                # showing). Requirement: never fall through to the legacy
                # dispatch_tool() branch below on a terminal contract — Airtable-
                # level dedup detection is not a substitute for this authoritative
                # status check, and previously produced a misleading
                # "expected structured result dict; got plain string" failure.
                logger.info(
                    "[ActionGateway] blocked post-completion callback fallthrough: "
                    "action_id=%s contract=%s tool=%s status=%s",
                    action_id, _gw_terminal_contract_id, tool_name, _gw_terminal_status,
                )
                bot.answer_callback_query(
                    cq.id, "↩️ בוטל" if action == "reject" else "✅ התקבל",
                )
                _notify_stale_or_resolved_callback(
                    cq, notify_chat_id=approver_chat_id,
                    label=item.get("label") or _describe_tool_call(tool_name, tool_inputs),
                    state_text=(
                        "כבר בוצעה" if _gw_terminal_status in ("completed", "executed")
                        else "כבר בוטלה"
                    ),
                )
                return

            if _gw_contract_id:
                from core.action_gateway import action_gateway as _gw_exec
                try:
                    _tc8_context = _tc8_claim_contract(
                        _contract_exec,
                        owner_kind="callback",
                        turn_id=f"callback:{cq.id}",
                    )
                except Exception:
                    logger.warning(
                        "[TC8] callback approval ownership unavailable; refusing mutation",
                        exc_info=True,
                    )
                    bot.answer_callback_query(cq.id, "⏳ הפעולה כבר בטיפול או אינה זמינה.")
                    _notify_stale_or_resolved_callback(
                        cq, notify_chat_id=approver_chat_id,
                        label=item.get("label") or _describe_tool_call(tool_name, tool_inputs),
                        state_text="כבר בטיפול או אינה זמינה",
                    )
                    return
                _gw_approval_result = _gw_exec.approve_with_lifecycle_result(
                    _gw_contract_id,
                    approver=approver_identity.memory_key or approver_identity.user_id,
                    approver_role=approver_identity.role,
                )
                result = _gw_approval_result.safe_user_message
                result = _gw_exec._render_approval_lifecycle_reply(
                    _gw_approval_result, result,
                )
                _contract_after = _gw_exec._ledger.find_by_id(_gw_contract_id)
                _tc8_finish_contract(_tc8_context, _contract_after, failure=_contract_after is None)
                exec_failed = not (
                    _contract_after and _contract_after.status in ("completed", "executed")
                )
                fail_text   = result
                if not exec_failed and _contract_after is not None:
                    # DIAMOND REMEDIATION D1: nested-parent-resume and
                    # Deal-enrichment-offer now live in ONE shared
                    # post-approval hook (_apply_diamond_post_approval_
                    # continuation) — the SAME function typed-text
                    # confirmation calls (core.action_gateway.ActionGateway.
                    # route_confirmation_word -> _resolve_single_contract) —
                    # so a successful approval drives the same downstream
                    # continuation regardless of ingress. See that
                    # function's own docstring for the exactly-once
                    # reasoning and the completed/executed + verified-
                    # evidence gates it preserves unchanged from before.
                    _diamond_outcome = _apply_diamond_post_approval_continuation(
                        _contract_after, _gw_approval_result,
                        origin_chat_id=origin_chat_id, origin_channel=origin_channel,
                    )
                    _diamond_resume_text = _diamond_outcome.resume_text
                    _enrichment_offer_text = _diamond_outcome.enrichment_offer_text
                    if _enrichment_offer_text and _diamond_outcome.enrichment_offer_choices:
                        _enrichment_offer_keyboard = _completion_keyboard(
                            _diamond_outcome.enrichment_offer_choices
                        )
            else:
                # BUG-STALE-CALLBACK-FALLTHROUGH, unified regardless of
                # FEATURE_ACTION_GATEWAY (STATIC-AUDIT-20260830 follow-up
                # 2/3): no contract — pending or terminal — was found for
                # this exact fingerprint at all (a stale/replayed/unlinked
                # callback, or the shadow-mode propose_action() at
                # _queue_approval() time failed silently). A callback must
                # never execute a real write without a contract to back it —
                # fail closed with a deterministic reply, zero dispatches.
                # Previously this branch existed only for flag-on; flag-off
                # instead hard-disabled the callback entirely
                # (LEGACY_GATEWAY_DISABLED) even when a live contract DID
                # exist, purely because the lookup above never ran — that
                # asymmetry is what this change removes.
                logger.warning(
                    "[ActionGateway] stale/unlinked callback: no contract found for "
                    "fingerprint — refusing legacy dispatch. action_id=%s tool=%s",
                    action_id, tool_name,
                )
                bot.answer_callback_query(cq.id, "⏰ הפעולה פגה או כבר טופלה.")
                _notify_stale_or_resolved_callback(
                    cq, notify_chat_id=approver_chat_id,
                    label=item.get("label") or _describe_tool_call(tool_name, tool_inputs),
                    state_text="כבר טופלה או שאין לה רישום אישור פעיל",
                )
                return

            if exec_failed:
                logger.error(f"[Approval:A32] Execution failed: {tool_name} -- {fail_text}")
                try:
                    _deliver_callback_final(
                        cq, origin_channel=origin_channel,
                        origin_chat_id=origin_chat_id,
                        canonical_user_id=canonical_user_id,
                        action_id=action_id, tool_name=tool_name,
                        text=f"❌ אושר אך נכשל בביצוע\n{item['label']}\n\n{fail_text[:200]}",
                    )
                except Exception as e:
                    logger.error("[Approval] final callback delivery failed: %s", e)
                bot.answer_callback_query(cq.id, "✅ התקבל")
                return

            # PR #188: raw chat_id fingerprint
            from event_bus import executed_action_cache as _eac
            _eac.mark_executed(_eac.compute(user_chat_id, tool_name, tool_inputs))
            # Stage A: also clear cross-channel duplicate pending
            if canonical_user_id:
                bus.mark_equivalent_pending_completed(canonical_user_id, tool_name, tool_inputs)
            # Stage B sync: mark the Gateway contract completed so a subsequent
            # free-text "מאשר" on another channel doesn't re-dispatch the same tool.
            _gw_lifecycle_failure = None
            try:
                from feature_flags import is_enabled as _flag_gw
                if _flag_gw("FEATURE_ACTION_GATEWAY"):
                    from core.action_gateway import action_gateway as _gw_sync
                    _fp = _gw_sync.compute_business_fingerprint(
                        getattr(identity, "tenant_id", "boss_hq"),
                        canonical_user_id, tool_name,
                        _gw_sync.normalize_payload(tool_inputs),
                    )
                    _existing = _gw_sync._ledger.find_by_fingerprint(_fp)
                    if _existing and _existing.status == "pending":
                        _success_status = (
                            "completed" if _gw_sync._ledger._repository else "executed"
                        )
                        if not _gw_sync._ledger.update_status(
                            _existing.contract_id, _success_status,
                            approved_by=canonical_user_id,
                            approved_at=__import__("time").time(),
                        ):
                            raise RuntimeError("contract missing during lifecycle update")
                        logger.info(
                            "[ActionGateway] Stage-A callback synced contract=%s tool=%s → %s",
                            _existing.contract_id, tool_name, _success_status,
                        )
            except Exception as _gw_sync_exc:
                _gw_lifecycle_failure = str(_gw_sync_exc)
                logger.critical(
                    "[ActionGateway] Stage-A provider succeeded but durable lifecycle sync failed: "
                    "action=%s tool=%s error=%s",
                    action_id, tool_name, _gw_sync_exc,
                )

            if _gw_lifecycle_failure:
                _lifecycle_message = (
                    "⚠️ הספק החזיר הצלחה, אך סטטוס ActionContract לא נשמר "
                    "באופן עמיד. אין לנסות שוב עד לבדיקת המערכת."
                )
                try:
                    _deliver_callback_final(
                        cq, origin_channel=origin_channel,
                        origin_chat_id=origin_chat_id,
                        canonical_user_id=canonical_user_id,
                        action_id=action_id, tool_name=tool_name,
                        text=f"{_lifecycle_message}\n{item['label']}",
                    )
                except Exception as _notify_exc:
                    logger.error("[Approval] lifecycle failure notify failed: %s", _notify_exc)
                bot.answer_callback_query(cq.id, "⚠️ סטטוס הביקורת לא נשמר")
                return

            # BUG-SB-04: legacy approval path — wrap tool result via ActionFact + compose_status_reply
            # when FEATURE_ACTION_GATEWAY is enabled, so the reply text is gated by Single Speaker.
            try:
                from feature_flags import is_enabled as _flag_sb04
                if _flag_sb04("FEATURE_ACTION_GATEWAY") and isinstance(result, dict) and result.get("ok") is not None:
                    from core.action_gateway import ActionFact, action_gateway as _gw_sb04
                    _fact_sb04 = ActionFact(
                        tool_name=tool_name or "unknown",
                        contract_id=action_id or "legacy",
                        outcome="executed" if result.get("ok") else "failed",
                        record_id=result.get("external_id") or None,
                        error_code=None if result.get("ok") else "tool_failed",
                        raw_tool_response=result,
                    )
                    result = _gw_sb04.compose_status_reply(_fact_sb04)
                    # mark so _tool_user_message passthrough picks up .text
                    result = result.text
                else:
                    result = _tool_user_message(result)
            except Exception as _sb04_exc:
                logger.warning("[ActionGateway] SB-04 ActionFact wrap failed: %s", _sb04_exc)
                result = _tool_user_message(result)

        logger.info(f"[Approval] ✅ confirmed {action_id} | {tool_name or item.get('action')}")

        # Stage A/B: route success notify to origin_channel, not always telegram.
        # When flag=ON: SB-04 compose_status_reply produced the GatewayReply text — send as-is.
        # When flag=OFF: wrap with legacy "✅ הפעולה בוצעה:" prefix for consistent UX.
        _gw_on = _flag_enabled("FEATURE_ACTION_GATEWAY")
        user_notify_text = result if _gw_on else f"✅ הפעולה בוצעה:\n{result}"
        # DIAMOND PATH: the resumed parent-completion prompt (or its own
        # queue outcome) is appended into this SAME message — Single-Speaker
        # requires exactly one final response per callback resolution (see
        # _deliver_callback_final()'s own docstring), never a second send.
        if _diamond_resume_text:
            user_notify_text = f"{user_notify_text}\n\n{_diamond_resume_text}"
        if _enrichment_offer_text:
            user_notify_text = f"{user_notify_text}\n\n{_enrichment_offer_text}"
        try:
            _deliver_callback_final(
                cq, origin_channel=origin_channel,
                origin_chat_id=origin_chat_id,
                canonical_user_id=canonical_user_id,
                action_id=action_id,
                tool_name=tool_name or item.get("action", ""),
                text=user_notify_text,
                reply_markup=_enrichment_offer_keyboard,
            )
        except Exception as e:
            logger.error("[Approval] final callback delivery failed: %s", e)
        bot.answer_callback_query(cq.id, "✅ התקבל")
        # BUG-BATCH-DISCARD: this contract just resolved — promote the next
        # deferred batch item for this identity, if any and if none other is
        # still live.
        _promote_next_batch_item(canonical_user_id)

    elif action == "reject":
        item = bus.pop(action_id)
        if not item:
            # BUG-158: אותו שחזור כמו ב-branch "approve" למעלה — contract
            # שעדיין pending, ניתן-לפתרון דרך ה-callback_contract_id של
            # הכפתור עצמו, אסור שיידווח כ"אינה זמינה" רק כי העותק ב-
            # EventBus כבר פג.
            item = _recover_pending_item_from_contract(callback_contract_id)
        if not item:
            _notify_missing_or_expired_callback(cq, approver_chat_id)
            return

        payload = item.get("payload", {})
        tool_name = payload.get("tool_name", "")
        tool_inputs = payload.get("tool_inputs", {})
        user_chat_id = payload.get("user_chat_id", item.get("chat_id", ""))
        channel = payload.get("channel", "telegram")
        origin_channel = payload.get("origin_channel", channel)
        origin_chat_id = payload.get("origin_chat_id", user_chat_id)
        canonical_user_id = payload.get("canonical_user_id", "")
        label = item.get("label") or _describe_tool_call(tool_name, tool_inputs)

        # BUG-144: the button and ActionContract are one lifecycle. Reject
        # the canonical contract before reporting cancellation.
        if tool_name and _flag_enabled("FEATURE_ACTION_GATEWAY"):
            requester_identity = resolve_identity(channel, user_chat_id)
            from core.action_gateway import action_gateway as _gw_reject
            _reject_contract = _gw_reject.find_contract(
                callback_contract_id or payload.get("contract_id", "")
            )
            if _reject_contract is None:
                _reject_fp = _gw_reject.compute_business_fingerprint(
                    getattr(requester_identity, "tenant_id", "boss_hq"),
                    canonical_user_id or requester_identity.memory_key,
                    tool_name, _gw_reject.normalize_payload(tool_inputs),
                )
                _reject_contract = _gw_reject._ledger.find_by_fingerprint(_reject_fp)
            if not _reject_contract:
                logger.warning(
                    "[ActionGateway] reject callback has no canonical contract "
                    "action_id=%s tool=%s", action_id, tool_name,
                )
                bot.answer_callback_query(cq.id, "⏰ הפעולה פגה או כבר טופלה.")
                _notify_stale_or_resolved_callback(
                    cq, notify_chat_id=approver_chat_id, label=label,
                    state_text="כבר טופלה או שאין לה רישום אישור פעיל",
                )
                return
            try:
                _reject_context = _tc8_claim_contract(
                    _reject_contract,
                    owner_kind="callback",
                    turn_id=f"callback:{cq.id}",
                )
            except Exception:
                logger.warning(
                    "[TC8] callback rejection ownership unavailable; refusing mutation",
                    exc_info=True,
                )
                bot.answer_callback_query(cq.id, "⏳ הפעולה כבר בטיפול או אינה זמינה.")
                _notify_stale_or_resolved_callback(
                    cq, notify_chat_id=approver_chat_id, label=label,
                    state_text="כבר בטיפול או אינה זמינה",
                )
                return
            _reject_result = _gw_reject.reject_with_lifecycle_result(
                _reject_contract.contract_id,
                rejected_by=approver_identity.memory_key or approver_identity.user_id,
            )
            _reject_reply = _reject_result.safe_user_message
            # R8.6: the persistent callback surface follows the canonical
            # cancellation presenter; the callback popup remains transport-only.
            _reject_reply = _gw_reject._render_rejection_reply(
                _reject_contract, _reject_reply,
            )
            _reject_after = _gw_reject._ledger.find_by_id(_reject_contract.contract_id)
            _tc8_finish_contract(_reject_context, _reject_after, failure=_reject_after is None)
            if not _reject_after or _reject_after.status != "rejected":
                logger.error(
                    "[ActionGateway] reject callback durable transition failed "
                    "action_id=%s contract=%s",
                    action_id, _reject_contract.contract_id,
                )
                try:
                    _deliver_callback_final(
                        cq, origin_channel=origin_channel,
                        origin_chat_id=origin_chat_id,
                        canonical_user_id=canonical_user_id,
                        action_id=action_id, tool_name=tool_name,
                        text=_reject_reply,
                    )
                except Exception:
                    pass
                bot.answer_callback_query(cq.id, "✅ התקבל")
                return

        logger.info(
            "🚫 Rejected: %s | %s | canonical_user=%s",
            action_id, label, _sanitize_id(canonical_user_id),
        )
        # DIAMOND PATH: a rejected nested Contact/Organization create must
        # never leave its parked parent CompletionSession holding an
        # orphaned child frame — clean it up (abandon_nested()) the same
        # way a corrupted/unresumable success does. canonical_record_id=""
        # always takes the cleanup branch, never a fold — see
        # _resolve_diamond_path_continuation()'s own docstring.
        _reject_diamond_text = None
        if tool_name and _flag_enabled("FEATURE_ACTION_GATEWAY") and _reject_after is not None:
            _reject_diamond_text = _resolve_diamond_path_continuation(_reject_after, "")
        try:
            _reject_text = (
                _reject_reply if tool_name and _flag_enabled("FEATURE_ACTION_GATEWAY")
                else "הפעולה בוטלה"
            )
            if _reject_diamond_text:
                _reject_text = f"{_reject_text}\n\n{_reject_diamond_text}"
            _deliver_callback_final(
                cq, origin_channel=origin_channel,
                origin_chat_id=origin_chat_id,
                canonical_user_id=canonical_user_id,
                action_id=action_id, tool_name=tool_name,
                text=_reject_text,
            )
        except Exception as e:
            logger.error("[Approval] final callback delivery failed: %s", e)
        bot.answer_callback_query(cq.id, "✅ התקבל")
        _promote_next_batch_item(canonical_user_id)

    else:
        bot.answer_callback_query(cq.id, "⚠️ פעולה לא מוכרת")


def _typing_indicator(chat_id: str, channel: str, stop_event: threading.Event, interval: float = 2.5) -> None:
    """Send a periodic typing indicator while the Agent processes the request."""
    if channel == "telegram":
        try:
            bot.send_chat_action(chat_id, "typing")
        except Exception as e:
            logger.debug(f"[Typing] failed for {_sanitize_id(chat_id)}: {e}")

    while not stop_event.wait(interval):
        if channel == "telegram":
            try:
                bot.send_chat_action(chat_id, "typing")
            except Exception as e:
                logger.debug(f"[Typing] failed for {_sanitize_id(chat_id)}: {e}")
        else:
            # Future platforms can be added here if they support typing indicators.
            pass


def _safe_route(text: str, channel: str, identity, domain_from_channel: str = "", envelope_id: str = "") -> RouteDecision:
    """
    עוטף את route_request עם fallback.
    כלל ברזל #9: אם Router נכשל — ממשיכים עם intent=unknown, risk=review.
    לא נופלים.

    envelope_id: C94 Stage ג — forwarded to route_request()/capture_router;
    "" for any caller that didn't build an IngressEnvelope. This function's
    own blanket try/except below is UNCHANGED — it still catches every OTHER
    kind of router failure exactly as before (classify_ingress() failures
    specifically no longer reach here at all — capture_router.py degrades
    them to capture_ic=None internally; see C94 Stage ג).
    """
    try:
        return route_request(
            text                = text,
            channel_raw         = channel,
            identity            = identity,
            domain_from_channel = domain_from_channel,
            envelope_id         = envelope_id,
        )
    except Exception as e:
        logger.error(f"[Router] FAILED — fallback fail-closed: {e}", exc_info=True)
        from core.router.route_decision import RouteDecision, Intent, RouterDomain, Risk, Handler
        return RouteDecision(
            channel           = channel,
            intent            = Intent.UNKNOWN,
            domain            = RouterDomain.GENERAL,
            risk              = Risk.NEEDS_APPROVAL,  # fail-closed: router error → require approval
            handler           = Handler.APPROVAL,
            needs_approval    = True,
            confidence        = 0.0,
            matched_rule      = "fallback",
            response_override = "",
        )


# ══════════════════════════════════════════════════
# run_agent — Identity + Router + Agent Loop
# ══════════════════════════════════════════════════

def _action_result_to_a32_entry(result) -> "dict | None":
    """
    ממיר ActionResult לרשומת A32 tool_results_log.
    ClaimType קובע את שם הכלי — FOUND לא יהיה evidence ל-CREATED.
    מוחזר None עבור failures טכניים (flag off, junk) שאין להם claim_type.
    """
    if result is None:
        return None
    try:
        from core.action_result import ClaimType
        from core.claim_gate import check_claim
    except Exception:
        return None
    claim_type = getattr(result, "claim_type", None)
    if claim_type is None:
        return None
    gate = check_claim(result)
    if claim_type == ClaimType.CREATED:
        tool_name = "airtable_add"
    elif claim_type == ClaimType.FOUND:
        tool_name = "airtable_get"
    elif claim_type == ClaimType.UPDATED:
        tool_name = "airtable_update"
    elif claim_type == ClaimType.SCHEDULED:
        tool_name = "airtable_add"
    else:
        tool_name = "lead_capture"
    record_id = getattr(result, "record_id", "") or "-"
    return {
        "tool":    tool_name,
        "content": f"lead_capture:{claim_type.value}:record_id={record_id}",
        "ok":      bool(gate.ok),
    }


def _has_pending_nested_create_confirm(chat_id: str) -> bool:
    """True while a DIAMOND PATH CREATE_CONFIRM offer ("ליצור X חדש?
    [כן]/[לא]") is genuinely pending for this chat — i.e. the persisted
    commercial_completion session's active frame still carries the
    `_ux_pending_nested_create` marker set by
    commercial_completion_routing.py's own resolve_human_link() "create"
    branch.

    BUG-DIAMOND-CREATE-CONFIRM-PRECEDENCE (05/09/2026, production-reported):
    a bare "כן"/"לא" answering this state-local offer is also a member of
    this file's blanket _CONFIRM_WORDS/_CANCEL_WORDS sets, and PR2's own
    deterministic-approval fast path (_resolve_pr2_deterministic_approval,
    called further below) intercepts EVERY bare confirm/cancel word before
    the S2C block ever restores the persisted completion session — with no
    live ActionGateway contract to route to, it answers the canonical
    "אין פעולה שממתינה לאישור", and the offer (typed OR the inline button,
    which itself replies with this same literal text via run_agent()) is
    silently swallowed. Same self-fetching-Sessions-read pattern as
    should_prefer_lead_draft() below (only invoked when the text is already
    confirm/cancel-word shaped, so the common case stays at its existing
    read count) — a genuinely pending nested-create confirm must win this
    race exactly like a pending lead-draft review does, per the standing
    invariant: state-local confirmation outranks global approval/cancel
    semantics.
    """
    try:
        from session_store import lead_sessions as _ls_pending_probe
        state = _ls_pending_probe.get_commercial_completion(chat_id)
    except Exception:
        return False
    if not state:
        return False
    frames = state.get("frames") or [{}]
    last_frame = frames[-1] if frames else {}
    return bool((last_frame or {}).get("current_values", {}).get("_ux_pending_nested_create"))


def _has_pending_deal_enrichment_offer(chat_id: str) -> bool:
    """True while a parked post-creation Deal enrichment offer/loop
    (_offer_deal_enrichment()/_handle_deal_enrichment_reply()) is genuinely
    pending for this chat.

    BUG-DIAMOND-ENRICHMENT-OFFER-PRECEDENCE (06/09/2026, production-reported,
    same day as the enrichment offer's own PR): identical failure mode to
    _has_pending_nested_create_confirm() above — a bare "כן"/"לא" answering
    this state-local offer is also a member of this file's blanket
    _CONFIRM_WORDS/_CANCEL_WORDS sets, and PR2's own deterministic-approval
    fast path (_resolve_pr2_deterministic_approval, called further below)
    intercepts EVERY bare confirm/cancel word before run_agent()'s own
    deal_enrichment_offer check (further below, deliberately ahead of the
    S2C block) is ever reached — with no live ActionGateway contract to
    route to, it answers the canonical "אין פעולה שממתינה לאישור" and the
    offer is silently swallowed. This offer is never itself a live
    ActionContract (it lives in its own session_store key, independent of
    commercial_completion/S2C — see set_deal_enrichment_offer()'s
    docstring), so unlike a nested-create confirm it cannot fall through to
    a Tier-1 ActionGateway contract match later either — this precedence
    check is the only thing standing between it and that swallow. Same
    state-local-outranks-global invariant as the nested-create case.
    """
    try:
        from session_store import lead_sessions as _ls_pending_probe
        return bool(_ls_pending_probe.get_deal_enrichment_offer(chat_id))
    except Exception:
        return False


def _resolve_pr2_deterministic_approval(
    *, user_text: str, identity, live_contracts: list, out_meta: dict | None,
) -> str | None:
    """פותר את דקדוק ה-lifecycle הצר של PR2 לפני כל עבודה אחרת בטורן.

    הקורא מספק את ה-snapshot הקנוני היחיד של ActionContracts. הפונקציה
    הזו בכוונה לא קוראת ל-Session, Router, Business Memory, או ל-Agent,
    ונופלת דרך ללא שינוי עבור קלט לא-מזוהה.
    """
    from feature_flags import is_enabled
    if not (
        is_enabled("FEATURE_DETERMINISTIC_APPROVAL_COST_CUTS")
        and is_enabled("FEATURE_ACTION_GATEWAY")
    ):
        return None

    text = user_text.strip()
    lower = text.lower()
    # PR2 חייב להשתמש כאן רק בדקדוק המעוגן שלו, לעולם לא ב-
    # _PENDING_QUERY_RE.search() הישן והלא-מעוגן — זה pattern של חיפוש-
    # substring שנועד לנקודה מאוחרת ונמוכת-סיכון יותר בטורן (אחרי Router),
    # ואחרת היה מאפשר לטקסט עסקי רגיל כמו "הלקוח מחכה לאישור התקציב?"
    # לעקוף את Router/Agent לגמרי מכאן.
    is_pending_query = bool(_PR2_PENDING_EXISTENCE_RE.fullmatch(text))
    is_created_query = bool(_PR2_CREATED_QUERY_RE.fullmatch(text))
    is_confirm = lower in _CONFIRM_WORDS
    is_cancel = lower in _CANCEL_WORDS
    if not (is_pending_query or is_created_query or is_confirm or is_cancel):
        return None

    from core.action_gateway import action_gateway as gateway, build_approval_lifecycle_result
    from core.approval_turn_metrics import begin, end, record_final_response
    metrics, token = begin()
    # The snapshot is loaded before calling us. Count it once for this
    # resolver, regardless of whether the backing ledger was warm or durable.
    metrics.action_contract_read_count = 1
    try:
        # Confirmation replay guard, corrected (PR2 staging acceptance
        # incident, 29/07/2026 — the first version of this guard used a
        # 10-minute recency window, which would still have reproduced the
        # incident: the unrelated completed lead contract was only ~20
        # seconds old). Recency is not correlation, at any window size. A
        # bare confirm/cancel word ("כן"/"אשר"/"לא"/"דוחה"/"מבטל"/...) with no
        # live contract NEVER replays find_recent_terminal_by_user() — not at
        # 24h, not at 10 minutes, not at 5 seconds. There is no signal in a
        # bare confirm/cancel word alone that ties it to any specific past
        # contract; only an explicit canonical correlation (a live contract)
        # or an explicit status query ("יצרת?") may use terminal replay.
        # is_created_query is the ONLY branch that still calls
        # find_recent_terminal_by_user() — the user is actively asking "what
        # happened", so a 24h-old answer is still a real answer to that
        # question, unlike a bare "כן" answering nothing in particular.
        if is_pending_query:
            reply = gateway.describe_pending_queue(
                identity.memory_key, live_contracts=live_contracts,
            )
        elif is_created_query:
            if live_contracts:
                reply = (
                    build_approval_lifecycle_result(live_contracts[0])
                    if len(live_contracts) == 1
                    else build_approval_lifecycle_result(contracts=live_contracts)
                ).safe_user_message
            else:
                recent = gateway.find_recent_terminal_by_user(
                    identity.memory_key, max_age_seconds=_LIVE_CONTRACT_STALE_SECONDS,
                )
                if recent is not None:
                    reply = build_approval_lifecycle_result(recent, repeated=True).safe_user_message
                else:
                    reply = "לא מצאתי פעולה אחרונה ב־24 השעות האחרונות."
        elif is_confirm:
            if live_contracts:
                reply = gateway.route_confirmation_word(
                    identity.memory_key, approver_role=identity.role,
                    live_contracts=live_contracts, use_session_bookmark=False,
                    out_meta=out_meta, post_approval_hook=_diamond_post_approval_hook,
                )
            else:
                # No live contract: the canonical no-pending response, no
                # terminal replay, no mutation, no Agent call.
                reply = build_approval_lifecycle_result(canonical_state="no_contract").safe_user_message
        else:
            # PR2 only reaches the no-mutation multi-contract branch while its
            # own flag is on; the legacy route below remains byte-for-byte
            # available when the flag is off. A bare cancel word may replay
            # only the latest bounded rejected terminal presentation. It must
            # never replay completed/failed state and never mutate a terminal
            # contract.
            recent_rejected = gateway.find_recent_terminal_by_user(
                identity.memory_key, max_age_seconds=_LIVE_CONTRACT_STALE_SECONDS,
            )
            if recent_rejected is not None and recent_rejected.status != "rejected":
                recent_rejected = None
            reply = gateway.route_cancellation_word(
                identity.memory_key, live_contracts=live_contracts,
                recent_terminal=recent_rejected, safe_multiple=True,
            ) or "לא מצאתי פעולה ממתינה לביטול."
        if out_meta is not None:
            out_meta["source_module"] = "action_gateway"
        record_final_response(deterministic=True)
        return reply
    finally:
        end(token, "text")


def _ingress_source_ref_kind(source_channel: str) -> str:
    """Deterministic, bounded classification of an envelope's source_ref —
    used instead of logging the raw value, since file_upload's source_ref
    embeds the original filename (potentially identifying), while telegram/
    whatsapp's is just an opaque message id."""
    return "file" if source_channel == "file_upload" else "message_id"


def _log_ingress_envelope_accepted(envelope) -> None:
    """Bounded observability marker for a successfully constructed+validated
    IngressEnvelope — 'accepted' means construction/validation succeeded
    only, never approval/routing/write authorization. Safe identity/source
    metadata only: no normalized_text, no raw source_ref, no attachment
    content, no sender identity."""
    logger.info(
        "[IngressEnvelope] accepted envelope_id=%s source_channel=%s provider=%s source_ref_kind=%s",
        envelope.envelope_id, envelope.source_channel, envelope.provider,
        _ingress_source_ref_kind(envelope.source_channel),
    )


def _capture_turn_outcome_episodic(identity, turn_evidence, tool_results_log: list) -> None:
    """Episodic Memory Phase 1: append one 'outcome' EpisodicEntry for a
    completed turn. Fail-soft/history only — never raises, never touches
    final_reply. No session_id/entity_id: nothing in the live runtime
    proves one yet (see core/memory_retrieval_shadow.py's own comment on
    this same gap). Caller must check FEATURE_EPISODIC_CAPTURE first."""
    try:
        EpisodicMemoryRepository().insert(EpisodicEntry(
            tenant_id=identity.tenant_id,
            canonical_user_id=identity.user_id,
            event_type="outcome",
            source="run_agent",
            occurred_at=time.time(),
            domain_id=identity.domain_id,
            payload={
                "channel": identity.channel,
                "classification": turn_evidence.classification(),
                "tool_count": len(tool_results_log),
            },
        ))
    except (EpisodicMemoryError, EpisodicEntryValidationError) as exc:
        logger.warning(
            "[EpisodicCapture] outcome capture failed error_type=%s",
            type(exc).__name__,
        )
    except Exception as exc:
        # Fail-soft boundary of last resort: this helper must never take
        # run_agent() down with it. Class name only — never str(exc)/
        # traceback, which could embed payload or runtime values.
        logger.warning(
            "[EpisodicCapture] skipped unexpected_error=%s",
            type(exc).__name__,
        )


def _commercial_link_lookup(query: str, scope: str, limit: int, identity=None):
    """Identity-scoped exact-name lookup adapter for human completion input.

    BUG-CHARGE-TERM-BYPASS follow-up: commercial_completion_routing.py's
    answer_human() may append an optional "\x1f<deal_id>" suffix (only when
    resolving "billing_term" against an already-resolved Deal) — split it
    back out here rather than widen this function's own 3-arg contract
    every existing caller/test already relies on.
    """
    from commercial_crm import lookup_human_reference
    entity, _, rest = str(scope or "").partition(":")
    identity_scope, _, deal_id = rest.partition("\x1f")
    return lookup_human_reference(
        entity, query, scope=identity_scope, identity=identity, limit=limit,
        deal_id=deal_id,
    )


def _prefill_charge_context(router, result, identity):
    """BUG-CHARGE-TERM-BYPASS follow-up #2 (live production): a Deal/Payment
    Term/Lead already named in the ORIGINAL message that started a
    term-based Charge completion (see parse_deterministic_charge_context())
    must be applied to every question the router asks next, for as long as
    this message already answered it -- never surfaced as a fresh free-text
    question that discards what the user already said.

    Reads the "_charge_context_refs" marker this module seeds once into the
    session's own current_values at start() (see the "create_charge_from_term"
    branch below) -- not a separate app.py-local variable -- so this same
    call, made again after any later answer_human() (e.g. once the user
    resolves an ambiguous Deal by hand), still picks up a still-unconsumed
    Term/Lead reference from the SAME original message. A no-op for every
    other entity/session, which never has this marker.

    Every extracted reference is resolved through the exact same bounded
    resolve_human_link() lookup a typed reply goes through -- a wrong or
    unmatched extraction simply fails to resolve and this loop stops,
    falling back to asking the normal question exactly like before this
    existed, never a silent wrong bind. The `seen` guard stops a field that
    comes back as the same still-unresolved CLARIFY from being retried
    forever.
    """
    seen = set()
    while result.outcome == "CLARIFY" and result.session is not None:
        refs = dict(result.session.active.current_values.get("_charge_context_refs") or {})
        ref_text = refs.get(result.field_name)
        if not ref_text or result.field_name in seen:
            break
        seen.add(result.field_name)
        result = router.answer_human(
            result.session, ref_text,
            link_lookup=lambda query, scope, limit: _commercial_link_lookup(
                query, scope, limit, identity=identity,
            ),
            scope=identity.memory_key,
        )
    return result


_COMPLETION_CALLBACK_PREFIX = "commercial_completion:"
_TELEGRAM_CALLBACK_DATA_MAX_BYTES = 64


def _completion_keyboard(result, tokens=None):
    """Telegram presentation adapter for canonical completion choices.

    BUG-5-CALLBACK-TOKEN: the button TEXT is always the full human label —
    only callback_data is shortened. `tokens` (or `result.choice_tokens` when
    `result` carries it) is a short, deterministic, per-choice id the router
    persisted against the completion session; a callback reply with that
    token resolves back to the exact candidate shown, even when two choices
    share an identical label. Choices with no token (SELECT/static picker
    text, always short/unique today) fall back to sending the literal choice
    text, with a positional-index fallback if that text still would not fit
    Telegram's callback_data byte limit — a keyboard must never be built
    with a callback_data Telegram will reject.
    """
    choices = tuple(
        result if isinstance(result, (list, tuple))
        else getattr(result, "choices", ()) or ()
    )
    if not choices:
        return None
    choice_tokens = tokens
    if not choice_tokens and not isinstance(result, (list, tuple)):
        choice_tokens = getattr(result, "choice_tokens", ()) or ()
    buttons = []
    for index, choice in enumerate(choices):
        token = (
            str(choice_tokens[index])
            if choice_tokens and index < len(choice_tokens) and choice_tokens[index]
            else str(choice)
        )
        payload = f"{_COMPLETION_CALLBACK_PREFIX}{token}"
        if len(payload.encode("utf-8")) > _TELEGRAM_CALLBACK_DATA_MAX_BYTES:
            payload = f"{_COMPLETION_CALLBACK_PREFIX}{index + 1}"
        buttons.append(
            telebot.types.InlineKeyboardButton(str(choice), callback_data=payload)
        )
    kb = telebot.types.InlineKeyboardMarkup()
    kb.row(*buttons)
    return kb


def _send_with_keyboard_fallback(chat_id, text, reply_markup=None, **kwargs):
    """Send `text`, degrading to a plain (no-keyboard) send if Telegram
    rejects the keyboard itself — a completion prompt must still reach the
    user even when its buttons could not be attached (BUG-5-CALLBACK-TOKEN);
    losing the text too would leave a persisted CLARIFY session the user was
    never shown."""
    if reply_markup is not None:
        try:
            return bot.send_message(chat_id, text, reply_markup=reply_markup, **kwargs)
        except telebot.apihelper.ApiTelegramException as e:
            logger.error(f"[Telegram] keyboard send failed, retrying without keyboard: {e}")
    return bot.send_message(chat_id, text, **kwargs)


def run_agent(
    user_text:           str,
    chat_id:             str,
    channel:             str = "telegram",
    domain_from_channel: str = "",
    _skip_approval:      bool = False,
    _resolved_domain:    dict | None = None,
    _out_meta:           dict | None = None,
    raw_event_id:        str = "",
    _live_contracts_snapshot: list | None = None,
    _skip_legacy_lead_capture: bool = False,
) -> str:
    # _live_contracts_snapshot: Case C read-amplification fix (see
    # TURN_OWNERSHIP_EXTENSION.md) — an already-fetched find_live_contracts()
    # result for this identity from the caller's own ingress-gate query, so
    # this turn does not query again. None (default) is fully
    # backward-compatible: every caller that doesn't pass this (recursive
    # run_agent() calls, tests, any future caller) gets the exact original
    # behavior — this function fetches it once itself, the first time it's
    # needed, instead of not fetching at all. Either way, ONE fetch is
    # established below and reused for the rest of this turn — never
    # refetched, never cached across turns/calls.
    # raw_event_id: C94 Stage ג/ד — the channel's own raw event id (e.g.
    # Telegram update_id, Twilio MessageSid), if the caller has one. "" for
    # every existing caller (backward-compatible, zero behavior change) —
    # only the Telegram webhook and the Twilio WhatsApp webhook pass this
    # today. Used below to build an IngressEnvelope before routing. Meta
    # WhatsApp Cloud API deliberately does NOT pass this (see
    # core/whatsapp_ingress_adapter.py's module docstring) — it gets the
    # same classify_ingress() exception-safety fix (via capture_router.py,
    # channel-agnostic since Stage ג) but no envelope/Trace wiring yet.

    # ── 1. Identity ───────────────────────────────
    identity = resolve_identity(channel, chat_id)
    logger.info(f"[Identity] {identity}")

    # BUG-SESSION-DUP-RAM: stamp the channel for every session_store RAM
    # cache lookup made downstream in this turn (dozens of call sites that
    # only ever pass `sender`, never `channel`) — see session_store.py's
    # set_request_channel()/_ram_key() docstrings.
    try:
        from session_store import set_request_channel
        set_request_channel(channel)
    except ImportError:
        pass
    if identity.role in (Role.READONLY, Role.GUEST):
        logger.warning(
            f"[Identity] LOW-PRIVILEGE request — "
            f"channel={channel} id={_sanitize_id(chat_id)} role={identity.role} "
            f"msg='{user_text[:60]}'"
        )

    # ══════════════════════════════════════════════════════════════════
    # DIAMOND REMEDIATION D2 — final ingress precedence for run_agent()'s
    # text pipeline (one input, at most one valid owner):
    #
    #   0. Telegram button/callback ingress (a fully separate code path —
    #      _handle_approval_callback_impl / the "commercial_completion:"
    #      callback branch — never reaches this function's text branches
    #      at all, so it always resolves independently of anything below).
    #   1. Active local Deal enrichment state (deal_enrichment_offer) —
    #      UNLESS the text is a fresh deterministic command (escape hatch,
    #      below), in which case it closes/flushes and falls through.
    #   2. Active local commercial_completion / nested-create-confirm state
    #      — same fresh-command escape hatch.
    #   3. The legacy _pending_approvals bucket (── 2.5. Pending Approval
    #      Gate ──, below) and ActionGateway confirm/disambiguation/combined-
    #      word routing (── 2.55. ──).
    #   4. A fresh deterministic business command (Router/deterministic
    #      create-task/create-deal/S2C dispatch, further below).
    #   5. Explicit global cancel (_CANCEL_WORDS, handled inside 2.5/2.55).
    #   6. Read-only recommendation fallback (maybe_recommend) / full Agent
    #      tool loop — LAST resort, checked only once nothing above claimed
    #      the turn (see its new call site, ── 2.6 ── below).
    #
    # TTL/release housekeeping for the legacy pending-approval bucket runs
    # unconditionally right here (next line), regardless of which of the
    # above ends up owning the turn — previously it only ran inside step 3,
    # which an early return from step 1/2 skipped entirely, indefinitely
    # starving that chat's TTL cleanup for as long as local state stayed
    # open.
    # ══════════════════════════════════════════════════════════════════

    # DIAMOND REMEDIATION D2 (C1/precedence): pending-approval TTL/release
    # housekeeping must run every turn regardless of which state ends up
    # owning it — moved here, unconditional, before ANY early-return branch
    # (deal enrichment, commercial_completion, maybe_recommend, etc.) can
    # short-circuit the turn. Previously this only ran inside the ── 2.5.
    # Pending Approval Gate ── block below, which a parked enrichment/
    # completion state's own early return skips entirely — meaning stale
    # pending approvals for that chat never expired for as long as the
    # local state stayed open. Idempotent (a no-op once already released),
    # so the original call at ── 2.5. ── stays as a harmless second pass.
    try:
        with _pending_approvals_lock:
            _release_expired_pending_approvals(chat_id)
    except Exception:
        logger.warning("[PendingApproval] early TTL housekeeping failed (non-blocking)", exc_info=True)

    # PR2 קובע את ה-snapshot הקנוני של ActionContracts לפני כל עבודת lead
    # capture, Session, Router, Business Memory, או Agent. מסלולים ישנים
    # משתמשים חוזר באותו snapshot בהמשך הטורן.
    _snapshot_fetch_failed = False
    if _live_contracts_snapshot is None:
        try:
            from core.action_gateway import action_gateway as _gw_snapshot
            _live_contracts_snapshot = _gw_snapshot.find_live_contracts(identity.memory_key)
        except Exception:
            # Fallback ישן, ללא שינוי, לכל מסלול מתחת ל-PR2. PR2 עצמו
            # אסור לו להתייחס לחיפוש שנכשל כ"אין ממתין" (זו הייתה תשובה
            # בטוחה-ומוטעית בזמן תקלה אמיתית) — הוא פשוט לא מיירט את
            # הטורן הזה, ראו _snapshot_fetch_failed למטה.
            _live_contracts_snapshot = []
            _snapshot_fetch_failed = True

    # D-018 רץ מיד לאחר ה-snapshot היחיד של ActionContract ולפני lead
    # capture, Session, Router, Business Memory או Agent. היירוטים הישנים
    # נשארים כשומרי תאימות לניסוחים רחבים יותר, אך כוונות הסטטוס המעוגנות
    # חוזרות תמיד מכאן ולכן הבעלות עליהן דטרמיניסטית.
    _d018_text = _normalize_status_route_text(user_text)
    _d018_wrapper_stripped = _d018_text != str(user_text or "").strip()
    _d018_zero_width_removed = bool(_STATUS_ROUTE_ZERO_WIDTH_RE.search(str(user_text or "")))
    logger.info(
        "[ActionGatewayStatusRouteInput] raw_length=%d normalized_length=%d "
        "wrapper_stripped=%s zero_width_removed=%s line_count=%d",
        len(str(user_text or "")), len(_d018_text), _d018_wrapper_stripped,
        _d018_zero_width_removed, len(str(user_text or "").splitlines()) or 1,
    )
    _d018_pending_intent = (
        len(_d018_text) <= 80 and bool(_PENDING_QUERY_RE.fullmatch(_d018_text))
    )
    _d018_execution_intent = bool(
        _EXECUTION_STATUS_QUERY_RE.fullmatch(_d018_text)
    )
    _d018_cancelled_intent = bool(
        _CANCELLED_STATUS_QUESTION_RE.fullmatch(_d018_text)
        or _CANCELLED_STATUS_ASSERTION_RE.fullmatch(_d018_text)
    )
    if _snapshot_fetch_failed and (
        _d018_pending_intent or _d018_execution_intent or _d018_cancelled_intent
    ):
        logger.warning(
            "[ActionGatewayStatusRoute] status_route_owner=approval_runtime "
            "route_kind=unavailable records_scanned=0 fallback_used=True",
        )
        if _out_meta is not None:
            _out_meta["source_module"] = "action_gateway"
            _out_meta["status_route_owner"] = "approval_runtime"
        return "לא ניתן לבדוק כרגע את מצב הפעולה."
    if not _snapshot_fetch_failed:
        _cancelled_status_kind = None
        if _CANCELLED_STATUS_QUESTION_RE.fullmatch(_d018_text):
            _cancelled_status_kind = "question"
        elif _CANCELLED_STATUS_ASSERTION_RE.fullmatch(_d018_text):
            _cancelled_status_kind = "assertion"
        if _cancelled_status_kind is not None:
            from core.action_gateway import action_gateway as _gw_cancelled_status
            _cancelled_status = _gw_cancelled_status.query_cancellation_status(
                identity.memory_key,
            )
            _cancelled_known = _cancelled_status == "cancelled"
            if _cancelled_known:
                _cancelled_reply = (
                    "כן, הפעולה בוטלה."
                    if _cancelled_status_kind == "question"
                    else "נכון, הפעולה כבר בוטלה."
                )
            else:
                _cancelled_reply = "לא מצאתי פעולה אחרונה שבוטלה."
            logger.info(
                "[ActionGatewayStatusRoute] status_route_owner=approval_runtime "
                "route_kind=cancelled terminal_rejection_status=%s agent_calls=0 "
                "fallback_used=False",
                "cancelled" if _cancelled_known else "none",
            )
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
                _out_meta["status_route_owner"] = "approval_runtime"
            return _cancelled_reply
        if _d018_pending_intent:
            from core.action_gateway import action_gateway as _gw_d018_pending
            _d018_reply = _gw_d018_pending.describe_pending_queue(
                identity.memory_key, live_contracts=_live_contracts_snapshot,
            )
            logger.info(
                "[ActionGatewayStatusRoute] status_route_owner=approval_runtime "
                "route_kind=pending records_scanned=%d fallback_used=False",
                len(_live_contracts_snapshot),
            )
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
                _out_meta["status_route_owner"] = "approval_runtime"
            return _d018_reply
        if _d018_execution_intent:
            from core.action_gateway import action_gateway as _gw_d018_status
            _d018_reply = _gw_d018_status.query_execution_status(
                identity.memory_key, live_contracts=_live_contracts_snapshot,
            )
            _d018_fallback = _d018_reply is None
            if _d018_fallback:
                _d018_reply = "לא מצאתי מידע עדכני על הפעולה."
            logger.info(
                "[ActionGatewayStatusRoute] status_route_owner=approval_runtime "
                "route_kind=execution records_scanned_scope=canonical_user "
                "fallback_used=%s",
                _d018_fallback,
            )
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
                _out_meta["status_route_owner"] = "approval_runtime"
            return _d018_reply
    _pr2_reply = None
    # N18 Phase 2 (confirm/cancel dispatch unification): should_prefer_lead_
    # draft() used to be called independently at this site AND again at each
    # of the two ── 2.55 ── branches below (confirm, cancel) — up to 3 self-
    # fetching Sessions reads for one turn. Computed exactly once here now;
    # ── 2.55 ── reuses this same value instead of re-querying, so there is
    # exactly one decision point for "does a review-mode draft own this
    # confirm/cancel word," not three.
    #
    # Deliberately NOT gated on `_snapshot_fetch_failed`: that flag only
    # means the ActionGateway live-contracts fetch itself failed, which
    # should_prefer_lead_draft() never touches (it reads session-store
    # bookmarks only) — §2.55's original per-branch calls ran regardless of
    # that flag, so this single computation must too, or a review-mode
    # draft would silently stop resolving during an unrelated ActionGateway
    # outage.
    _pr2_confirm_probe = user_text.strip().lower()
    if _pr2_confirm_probe in _CONFIRM_WORDS or _pr2_confirm_probe in _CANCEL_WORDS:
        from core.lead_candidate_handler import should_prefer_lead_draft as _prefer_draft_pr2
        # BUG-DIAMOND-CREATE-CONFIRM-PRECEDENCE: a pending DIAMOND PATH
        # CREATE_CONFIRM offer must win this same race a pending lead draft
        # already does — see _has_pending_nested_create_confirm()'s docstring.
        # BUG-DIAMOND-ENRICHMENT-OFFER-PRECEDENCE: same race, for a pending
        # post-creation Deal enrichment offer/loop — see
        # _has_pending_deal_enrichment_offer()'s docstring.
        _prefer_draft_now = (
            _prefer_draft_pr2(identity.memory_key, chat_id)
            or _has_pending_nested_create_confirm(chat_id)
            or _has_pending_deal_enrichment_offer(chat_id)
        )
    else:
        _prefer_draft_now = False
    if not _snapshot_fetch_failed:
        # Lead Draft Card (2f76a50 follow-up): PR2's fast path is an EARLIER
        # confirm/cancel interception than the one 2f76a50 fixed below — it
        # has no knowledge of lead_draft either, and (when its own two flags
        # are on) unconditionally answers a bare "כן"/"לא" with either a
        # live-contract route or the canonical "no_contract" reply ("אין
        # פעולה שממתינה לאישור"), never reaching the later, already-fixed
        # branch. Same should_prefer_lead_draft() guard, called one level
        # higher so a pending review-mode draft skips this fast path
        # entirely and falls through to its real handling further down.
        #
        # LL-11 fix: should_prefer_lead_draft() self-fetches Sessions
        # (get_lead_draft -> lead_sessions.get()), a SECOND read on top of
        # run_agent's own canonical snapshot fetch above. Only computed
        # above when user_text is actually confirm/cancel-word shaped — the
        # only shape _resolve_pr2_deterministic_approval() itself would
        # otherwise "unconditionally answer" per the comment above; every
        # other message (the overwhelming common case) must stay at exactly
        # 1 Sessions read, matching this function's own "falls through
        # unchanged for unrecognized input" contract.
        if not _prefer_draft_now:
            _pr2_reply = _resolve_pr2_deterministic_approval(
                user_text=user_text,
                identity=identity,
                live_contracts=_live_contracts_snapshot,
                out_meta=_out_meta,
            )
    if _pr2_reply is not None:
        return _gateway_reply_with_promotion(_pr2_reply, identity.memory_key)

    # ── 1.5. WhatsApp Lead Capture (W0) ───────────
    # W0/N02: capture inbound WhatsApp leads and optionally score them.
    lead_capture_result = None   # CXX/A32: נשמר לשילוב ב-tool_results_log
    if identity.role == Role.LEAD and not _skip_legacy_lead_capture:
        try:
            from lead_capture import capture_inbound_lead
            # BUG-NEW-13: domain תמיד "general" כאן — ה-Router עוד לא רץ
            # (רץ ב-3. Router למטה). write_event=False כדי שלא ייכתב Lead
            # Event עם domain שגוי לליד קיים; נכתוב אותו בנפרד אחרי הניתוב.
            lead_capture_result = capture_inbound_lead(identity, user_text, write_event=False)
            # BUG-NEW-09: this path bypasses the dispatcher tool loop, so
            # _capture_last_tool_result never sees it — persist here instead.
            if lead_capture_result is not None and getattr(lead_capture_result, "record_id", ""):
                try:
                    from core.claim_gate import check_claim
                    if check_claim(lead_capture_result).ok:
                        from session_store import lead_sessions as _ls_lc
                        _ls_lc.set_current_lead_record_id(chat_id, lead_capture_result.record_id)
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"[LeadCapture] failed for {identity.memory_key}: {e}")

    # ── 1.6. Session snapshot (request-scoped cache) ─────────────
    # נטען פעם אחת ומועבר ל-resolve_context_pronouns / _build_tool_context,
    # כדי שלא יקראו ל-lead_sessions בנפרד באותה בקשה (תיקון: Sessions נשאל
    # פעמים רבות לאותה הודעה). חובה לטעון *אחרי* capture_inbound_lead —
    # אם הוא יוצר/מעדכן session, snapshot שנטען לפניו יהיה ישן.
    try:
        from session_store import lead_sessions as _ls
        _session_snapshot = _ls.get(chat_id)
    except Exception:
        _session_snapshot = None

    # BUG-DIAMOND-OPTIONAL-ENRICHMENT-GATES-CREATION: a parked post-creation
    # Deal enrichment offer/loop takes precedence over everything below —
    # it lives in its own session key (see set_deal_enrichment_offer()'s
    # docstring for why), completely independent of "commercial_completion".
    # A subsequent answer must never restart the offer or fall through to
    # the Agent; the Deal itself was already created before this marker
    # could ever exist, so nothing here can affect its validity.
    try:
        _deal_enrichment_offer = (_session_snapshot or {}).get("deal_enrichment_offer")
    except Exception:
        _deal_enrichment_offer = None
    if _deal_enrichment_offer:
        # DIAMOND REMEDIATION D2 (C4 — fresh-command escape for enrichment):
        # mirrors the S2C completion block's own BUG-S2C-STALE-SESSION-
        # SWALLOWS-NEW-COMMAND fix (below). Before this, ANY text while an
        # enrichment offer/loop was parked — including a brand-new,
        # unambiguous command like "צור משימה ..." — was force-fed into
        # _handle_deal_enrichment_reply() as a literal field answer: stored
        # verbatim for a TEXT field, or rejected with a BLOCK for a SELECT
        # field, either way trapping the user. A message that deterministically
        # parses as a genuine new command is unambiguously not a plausible
        # field answer — close the enrichment state (flushing whatever was
        # already collected, never silently dropped) and fall through to
        # normal routing this same turn, exactly like the S2C escape does.
        if _is_fresh_deterministic_command(user_text):
            _close_deal_enrichment_for_fresh_command(chat_id, channel, _deal_enrichment_offer, user_text)
            _deal_enrichment_offer = None
        else:
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
            return _handle_deal_enrichment_reply(
                _deal_enrichment_offer, chat_id, channel, user_text, out_meta=_out_meta,
            )

    # LEAD-DEAL-ASSOCIATION Model B: a parked /תקדםליד guided flow takes
    # precedence over everything below, same tier/reasoning as the Deal
    # enrichment offer above (own session key, independent of
    # "commercial_completion" — see set_lead_deal_link()'s docstring). This
    # block is a complete no-op for every chat that never ran /תקדםליד or
    # the "תקדם ליד" trigger (lead_deal_link stays None), so it cannot
    # affect any other flow's routing.
    try:
        _lead_deal_link_state = (_session_snapshot or {}).get("lead_deal_link")
    except Exception:
        _lead_deal_link_state = None
    if _lead_deal_link_state:
        if _is_fresh_deterministic_command(user_text):
            from session_store import lead_sessions as _ls_ldl_fresh
            _ls_ldl_fresh.clear_lead_deal_link(chat_id, channel=channel)
            _lead_deal_link_state = None
        else:
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
            return _handle_lead_deal_link_reply(
                _lead_deal_link_state, chat_id, channel, user_text, identity,
                out_meta=_out_meta,
            )

    # S2C: resume an in-progress commercial completion from the existing
    # universal Session store.  A subsequent answer must never restart the
    # writer or fall through to the Agent.
    try:
        from commercial_completion_routing import (
            CommercialCompletionRouter, serialize_completion_session,
        )
        _persisted_completion = (
            (_session_snapshot or {}).get("commercial_completion")
        )
    except Exception:
        _persisted_completion = None
    if _persisted_completion:
        # BUG-S2C-NO-CANCEL-ESCAPE (04/09/2026, production-reported): this
        # block used to force-feed every message into answer_human() as a
        # literal answer to whatever field the persisted session was parked
        # on — including a brand-new, unrelated command (e.g. "צור עסקה
        # בשם ...") or an explicit cancel word. Neither could ever advance
        # or clear the state: a fresh command just fails LINK resolution
        # ("לא מצאתי התאמה") since it isn't a real name, and there was no
        # escape hatch at all, so an abandoned/stale completion session
        # silently swallowed every subsequent message forever. A bare
        # cancel word (same _CANCEL_WORDS set every other confirm/cancel
        # surface in this file already uses) now clears it explicitly,
        # before any restore()/answer_human() call.
        #
        # BUG-S2C-DECLINE-SWALLOWED-BY-OUTER-CANCEL (05/09/2026, found while
        # building the acceptance matrix for the fix above): DIAMOND PATH's
        # confirm-to-create offer ("ליצור X חדש? [כן]/[לא]") has its OWN,
        # deliberately narrower "לא" handling inside answer_human() — decline
        # just this offer and re-ask the SAME field, keeping the rest of the
        # Deal alive (commercial_completion_routing.py's own design). But
        # "לא" is ALSO a member of this file's blanket _CANCEL_WORDS, so the
        # unconditional check right below always intercepted it FIRST and
        # cancelled the ENTIRE flow — making that inner decline branch
        # unreachable dead code from this, the only real production entry
        # point. Only while a nested-create confirm is genuinely pending
        # (the persisted state's active frame carries the
        # "_ux_pending_nested_create" marker) does a decline-shaped word
        # (the same _CREATE_DECLINE_WORDS the router itself recognizes) skip
        # this outer full-cancel branch and fall through to answer_human()
        # instead, where the narrower, correct decline runs. Any OTHER
        # cancel word ("בטל"/"עצור"/"cancel"/...) not in that set still
        # cancels the whole flow exactly as before — unchanged for every
        # other pending state, which never carries this marker at all.
        from commercial_completion_routing import _CREATE_DECLINE_WORDS
        _pending_nested_create_active = bool(
            (_persisted_completion.get("frames") or [{}])[-1]
            .get("current_values", {})
            .get("_ux_pending_nested_create")
        )
        _is_nested_create_decline = (
            _pending_nested_create_active
            and user_text.strip().lower() in _CREATE_DECLINE_WORDS
        )
        if user_text.strip().lower() in _CANCEL_WORDS and not _is_nested_create_decline:
            _ls.clear_commercial_completion(chat_id)
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
            return "❌ הפעולה בוטלה. אפשר להתחיל מחדש בכל עת."
        # BUG-S2C-STALE-SESSION-SWALLOWS-NEW-COMMAND (05/09/2026,
        # production-reported): a bare cancel word above was the only
        # escape this block ever had. A brand-new, well-formed command
        # (e.g. "צור משימה בדיקת דגימות...", the exact "צור עסקה בשם ..."
        # example named but left unhandled in the comment above) was still
        # force-fed into answer_human() as a literal field answer — which
        # can never match, and (since DIAMOND PATH's confirm-to-create) can
        # now trap the user in a [כן]/[לא]-only loop with the stale
        # session's own leftover text repeating verbatim every turn, no
        # matter what they type. A message that deterministically parses as
        # one of the same structured intents this exact function already
        # special-cases below (create_task, create_deal, or one of the S2C
        # completion entities) is unambiguously a NEW command, never a
        # plausible answer to a pending field — clear the stale completion
        # and fall through to normal routing this turn, exactly
        # generalizing the cancel-word escape above to a second, precise
        # (never heuristic/fuzzy) trigger.
        # DIAMOND REMEDIATION D2: reuses _is_fresh_deterministic_command(),
        # the SAME classifier now also shared with the Deal enrichment
        # escape hatch above — was a locally-duplicated 3-line OR here;
        # kept as one function so the two escape hatches cannot drift apart.
        if _is_fresh_deterministic_command(user_text):
            _ls.clear_commercial_completion(chat_id)
            _persisted_completion = None
    if _persisted_completion:
        if _out_meta is not None:
            _out_meta["source_module"] = "action_gateway"
        _completion_router = CommercialCompletionRouter(
            queue=lambda tool, payload, continuation_hint=None: _queue_approval_detailed(
                tool, payload, chat_id, channel, user_text,
                trusted_source="deterministic_commercial_completion",
                continuation_hint=continuation_hint,
            )
        )
        # The persisted field is contract-owned; restore() only inspects the
        # session and therefore supplies the exact next field for answer().
        # Re-run via the public answer() API with a single restored session.
        _restored = _completion_router.restore(_persisted_completion)
        if _restored.outcome == "BLOCK":
            _ls.clear_commercial_completion(chat_id)
            return _restored.reason or "לא ניתן להשלים את הפעולה בצורה בטוחה כרגע."
        _completion_result = _completion_router.answer_human(
            _restored.session, user_text,
            link_lookup=lambda query, scope, limit: _commercial_link_lookup(
                query, scope, limit, identity=identity,
            ),
            scope=identity.memory_key,
        )
        # BUG-CHARGE-TERM-BYPASS follow-up #2 (secondary issue): a Term/Lead
        # reference extracted from the ORIGINAL message that started this
        # session (e.g. the Deal needed disambiguation first) may still be
        # unconsumed — apply it now instead of asking a blank question for
        # it. A no-op for every session without the "_charge_context_refs"
        # marker (every entity other than charge_from_term).
        _completion_result = _prefill_charge_context(_completion_router, _completion_result, identity)
        if _completion_result.outcome == "CLARIFY":
            _ls.set_commercial_completion(
                chat_id, serialize_completion_session(_completion_result.session)
            )
            if _out_meta is not None:
                _out_meta["commercial_completion_choices"] = tuple(_completion_result.choices)
                _out_meta["commercial_completion_choice_tokens"] = tuple(_completion_result.choice_tokens)
            return _completion_result.prompt or "נא להשלים את הפרט הבא."
        if _completion_result.outcome == "BLOCK":
            # Validation BLOCKs retain the unchanged session so the user can
            # correct the same field. Only restore corruption is cleared above.
            if _completion_result.session is not None:
                _ls.set_commercial_completion(
                    chat_id, serialize_completion_session(_completion_result.session)
                )
            return _completion_result.reason or "לא ניתן להשלים את הפעולה בצורה בטוחה כרגע."
        # outcome == "TOOL"
        # BUG-DIAMOND-PARENT-ORPHANED-ON-NESTED-QUEUE (production-verified,
        # 05/09/2026): a TOOL outcome here can mean two different things —
        # the ROOT completion (e.g. the Deal itself) finished, or a NESTED
        # child (e.g. a DIAMOND PATH confirm-to-create Contact) just
        # finished and was queued for ITS OWN approval while the PARENT
        # frame underneath is still incomplete (session.frames still has
        # more than one entry — see commercial_completion_routing.py's
        # _inspect(), which marks but never pops the completed nested frame
        # for exactly this reason). Unconditionally clearing here — as this
        # code used to — wiped out the parked parent before the nested
        # child's approval callback ever ran, so
        # _resolve_diamond_path_continuation() found nothing to resume once
        # the Contact was approved: the child got created, the parent Deal
        # never did, silently. Only clear when this was the ROOT's own
        # completion; a pending nested continuation must stay parked for
        # the approval callback to resume, exactly like a CLARIFY session.
        if _completion_result.session is not None and len(_completion_result.session.frames) > 1:
            _ls.set_commercial_completion(
                chat_id, serialize_completion_session(_completion_result.session)
            )
        else:
            _ls.clear_commercial_completion(chat_id)
        return _finalize_deterministic_queue_outcome(
            _completion_result.queue_outcome or {}, chat_id, _out_meta,
            "DeterministicCommercialCompletion", "לא הצלחתי להעביר את הפעולה לאישור.",
        )

    # ── 1.65. Establish the single per-turn live-contracts snapshot ──
    # Case C read-amplification fix. If the caller (webhook handler) already
    # fetched this for the ingress-gate check, reuse it (0 additional
    # queries). Otherwise fetch it exactly once, here, and reuse it for
    # everything below in this turn (Pending Approval Gate at 2.55,
    # build_turn_envelope() at 1.7, and the Case C2 signal after the tool
    # loop) — never refetched within this call, never cached across turns.
    # Turn-start batch_queue count (RAM-only, not an Airtable read — no
    # amplification concern, captured here purely so the Case C2 check below
    # uses the same turn-start moment as build_turn_envelope() rather than a
    # separately-timed read).
    try:
        from event_bus import batch_queue as _bq_snapshot
        _batch_count_snapshot = _bq_snapshot.count_pending(identity.memory_key)
        logger.info(
            "[BatchQueue] turn_start user=%s queue_count=%d storage=memory",
            _sanitize_id(identity.memory_key), _batch_count_snapshot,
        )
        if _batch_count_snapshot:
            _bq_snapshot.clear(identity.memory_key)
            logger.warning(
                "[BatchQueue] turn_start_cleanup user=%s queue_count_before=%d "
                "queue_count_after=0 action=discard_no_promotion",
                _sanitize_id(identity.memory_key), _batch_count_snapshot,
            )
    except Exception:
        _batch_count_snapshot = 0

    # ── 1.7. TurnCoordinator Phase 0 (observation only) ──────────
    # Snapshot of turn-start pending state, logged only — see
    # _build_and_log_turn_envelope()'s docstring. Placed here, before the
    # Pending Approval Gate below pops anything, so it reflects what this
    # turn actually started with, not what's left after this turn's own
    # routing has already consumed it. Passes _session_snapshot through
    # (LL-11: single Sessions read per turn) instead of re-reading it, and
    # _live_contracts_snapshot through (Case C read-amplification fix)
    # instead of querying ActionGateway again.
    _build_and_log_turn_envelope(
        identity, chat_id, _session_snapshot, live_contracts_snapshot=_live_contracts_snapshot,
    )

    # ── 2. Rate Limit ─────────────────────────────
    if not rate_limiter.is_allowed(identity.memory_key):
        return "⚠️ יותר מדי בקשות. המתן דקה ונסה שוב."

    # ── 2.5. Pending Approval Gate ────────────────
    # LL-13: decision (which entry, confirm/cancel) + pop happen inside the
    # same lock-guarded critical section — there is no separate "check" step,
    # so two concurrent calls for the same chat_id can never both act on the
    # same pending entry (TOCTOU fix preserved from before BUG-070).
    #
    # BUG-070: _pending_approvals[chat_id] is now a dict of possibly multiple
    # queued entries, keyed by approval_id. A user reply can:
    #   - "כן" / "לא"                -> resolves only if exactly 1 is queued
    #     (fully backward compatible with the pre-BUG-070 behavior)
    #   - "כן 2" / "לא 2" / bare "2" -> targets entry with display_index=2
    #   - anything else with 2+ queued and no matching number -> ambiguous;
    #     nothing is popped, and the user is shown the numbered list again.
    pending_action = None   # "confirm" | "cancel" | None
    pending_entry  = None
    pending_id     = None
    pending_ambiguous = False

    with _pending_approvals_lock:
        # Stale-lock recovery runs on every turn for this chat, not only when
        # the user happens to send a confirmation word after expiry.
        _release_expired_pending_approvals(chat_id)
        bucket = _pending_approvals.get(chat_id)
        if bucket:
            stripped = user_text.strip()
            lower = stripped.lower()
            first_token = lower.split()[0] if lower.split() else ""

            if first_token in _CONFIRM_WORDS:
                pending_action = "confirm"
            elif first_token in _CANCEL_WORDS:
                pending_action = "cancel"
            elif len(bucket) > 1 and re.fullmatch(r"\d+", stripped):
                # BUG-070 review fix: a bare digit only means "approve item N"
                # when disambiguation is actually needed (2+ queued). With a
                # single pending item, a bare "1" is indistinguishable from an
                # unrelated numeric reply (quantity, price, date-of-month...)
                # elsewhere in the conversation — treating it as silent confirm
                # would execute the pending action without real user intent.
                # The single-pending case is already fully covered by
                # _CONFIRM_WORDS ("כן"/"אשר"/...), so no bare-digit fallback
                # is needed there.
                pending_action = "confirm"  # bare number selects among multiple pending

            if pending_action:
                resolved = _resolve_pending_reply(chat_id, stripped)
                if resolved:
                    pending_id, pending_entry = resolved
                elif len(bucket) > 1:
                    pending_ambiguous = True
                # else: single pending but no number given -> _resolve_pending_reply
                # already returns it via the len(bucket)==1 branch, so resolved
                # would only be None here if a number was given but didn't match
                # any queued item — treat as unrelated (fall through).

            if pending_entry is not None:
                if time.time() - pending_entry.get("created_at", 0) > _PENDING_APPROVAL_TTL:
                    logger.info("[PendingApproval] expired (>%ss) for %s",
                                _PENDING_APPROVAL_TTL, chat_id)
                    _pop_pending_approval(chat_id, pending_id, release_reason="expired")
                    pending_entry = None
                    pending_action = None
                else:
                    _pop_pending_approval(
                        chat_id, pending_id,
                        release_reason=(
                            "confirmed_for_dispatch"
                            if pending_action == "confirm" else "cancelled"
                        ),
                    )

    if pending_ambiguous:
        return _pending_clarification_message(chat_id)

    if pending_entry is not None:
        if pending_action == "confirm":
            logger.info(
                f"[PendingApproval] ✅ confirmed by {_sanitize_id(chat_id)} → "
                f"executing: {pending_entry['text'][:60]}"
            )
            return run_agent(
                pending_entry["text"], chat_id, channel,
                domain_from_channel=pending_entry.get("domain", domain_from_channel),
                _skip_approval=True,
                _resolved_domain=_resolved_domain,
            )
        elif pending_action == "cancel":
            logger.info(f"[PendingApproval] 🚫 cancelled by {_sanitize_id(chat_id)}")
            return "🚫 הפעולה בוטלה."
        # else: new unrelated message — nothing was popped above, treat normally

    # ── 2.55. Confirm-word + canonical tool-approval intercept ───────
    # Stage A / SPEC section 3.3: "מאשר" חופשי לעולם לא מאשר tool רגיש.
    # Stage B: "בצע שוב <קוד>" מיורט לפני Agent עבור DuplicateOverrideApproval.
    # אם FEATURE_ACTION_GATEWAY פעיל → route_confirmation_word מ-Gateway.
    # אחרת → Stage A bus.find_pending_tool_approval (מסלול הקיים).
    if pending_entry is None:
        _stripped = user_text.strip()
        _lower = _stripped.lower()

        # §10 §17 — "בצע שוב <קוד>" מיורט לפני Agent, בכל מצב flag
        _override_match = re.match(r"^בצע\s+שוב\s+(\d{4,8})$", _stripped)
        if _override_match:
            _override_code = _override_match.group(1)
            from core.action_gateway import action_gateway as _gw_ow
            return _gateway_reply_with_promotion(
                _gw_ow.route_override_word(identity.memory_key, _override_code),
                identity.memory_key,
            )

        # BUG-070 gap #1 — "כן 1"/"אשר 3"/"לא 2": אישור/דחייה ממוקדת בהודעה
        # אחת, בלי לדרוש קודם רשימה ממוספרת. חייב לרוץ *לפני* בדיקת
        # disambiguation הרגילה (§4 למטה) כדי שלא תנקה בטעות state תלוי,
        # ולפני _CONFIRM_WORDS/_CANCEL_WORDS כדי שלא ייפול ל-Agent.
        # פועל מול contracts חיים ישירות (כמו BUG-056) — לא תלוי בדגל.
        from core.action_gateway import action_gateway as _gw_combined
        _combined_reply = _gw_combined.route_combined_word(
            identity.memory_key, _stripped, approver_role=identity.role,
            out_meta=_out_meta, post_approval_hook=_diamond_post_approval_hook,
        )
        if _combined_reply is not None:
            logger.info(
                "[ActionGateway] route_combined_word: user=%s text=%.30r reply=%.60s",
                identity.memory_key, _stripped, _combined_reply,
            )
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
            return _gateway_reply_with_promotion(_combined_reply, identity.memory_key)

        # §4 disambiguation — "הראשונה"/"1"/etc. כשה-Gateway הציג רשימת בחירה.
        # חייב להיות לפני בדיקת "?" ולפני _CONFIRM_WORDS כדי שלא ייפול ל-Agent.
        from feature_flags import is_enabled as _flag_disambig
        if _flag_disambig("FEATURE_ACTION_GATEWAY"):
            from core.action_gateway import action_gateway as _gw_disambig
            _disambig_reply = _gw_disambig.route_disambiguation(
                identity.memory_key, _stripped, approver_role=identity.role,
                out_meta=_out_meta, post_approval_hook=_diamond_post_approval_hook,
            )
            if _disambig_reply is not None:
                logger.info(
                    "[ActionGateway] route_disambiguation: user=%s text=%.30r reply=%.60s",
                    identity.memory_key, _stripped, _disambig_reply,
                )
                if _out_meta is not None:
                    _out_meta["source_module"] = "action_gateway"
                return _gateway_reply_with_promotion(_disambig_reply, identity.memory_key)

        # BUG-141 (AG-01) — natural-language pending-queue questions ("מה
        # ממתין כרגע לאישור?") must route to the deterministic
        # describe_pending_queue() regardless of a trailing "?". Checked
        # BEFORE the general "?" status-query branch below: that branch used
        # to unconditionally capture any "?"-containing text (its own
        # _STATUS_QUERY_PATTERNS only covers past-tense completion verbs,
        # not "ממתין"), so _PENDING_QUERY_RE never ran for such questions.
        # Not gated by FEATURE_ACTION_GATEWAY — matches the elif branch this
        # replaces, which also ran unconditionally. Read-only: never
        # approves/rejects anything, so a false-positive match here is
        # harmless (worst case: shows an accurate pending-list instead of
        # routing to the Agent).
        if _PENDING_QUERY_RE.search(_stripped):
            from core.action_gateway import action_gateway as _gw_pq
            _pq_pending_count = len(_live_contracts_snapshot)
            _pq_reply = _gw_pq.describe_pending_queue(
                identity.memory_key, live_contracts=_live_contracts_snapshot,
            )
            # Review pass (23/07/2026), sampling-hygiene finding: this log
            # line is raw material for RP5/TurnCoordinator-Shadow sampling —
            # it must never carry user free-text or reply content (names/
            # phones/business descriptions can appear in both). Structured,
            # PII-free fields only.
            logger.info(
                "[ActionGateway] describe_pending_queue: user=%s pending_count=%d scope=action_contracts result_code=%s",
                identity.memory_key, _pq_pending_count, "found" if _pq_pending_count else "empty",
            )
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
            return _pq_reply

        # §8 — שאלות סטטוס ("?", "נכשל?", "אושר?") לא מהוות אישור לעולם.
        # §7 §20 — שאלות "נוספה?" / "הצליח?" נענות מה-ExecutionLedger בלבד, לא מטקסט Agent.
        if "?" in _stripped:
            from feature_flags import is_enabled as _flag_sq
            if _flag_sq("FEATURE_ACTION_GATEWAY"):
                _sq_lower = _stripped.lower().rstrip("?")
                _STATUS_QUERY_PATTERNS = (
                    "נוספה", "נוסף", "בוצע", "בוצעה", "עודכן", "עודכנה",
                    "הצליח", "הצליחה", "נשמר", "נשמרה", "נוצר", "נוצרה",
                    "הוספת", "הוספתי", "עדכנת", "נשלח", "נשלחה",
                )
                if any(_sq_lower.endswith(p) or p in _sq_lower for p in _STATUS_QUERY_PATTERNS):
                    from core.action_gateway import action_gateway as _gw_sq
                    _ledger_reply = _gw_sq.query_execution_status(identity.memory_key)
                    if _ledger_reply is not None:
                        logger.info(
                            "[ActionGateway] status_query: user=%s query=%.40r reply=%.60s",
                            identity.memory_key, _stripped, _ledger_reply,
                        )
                        if _out_meta is not None:
                            _out_meta["source_module"] = "action_gateway"
                        return _ledger_reply
            pass  # fall through — route to Agent as status query
        elif _lower in _CONFIRM_WORDS:
            # Lead Draft Card (Phase 1 follow-up): checked before the
            # BUG-117 Tier-2 recency check below, same recency-comparison
            # principle (should_prefer_lead_draft mirrors
            # should_prefer_batch_preview) — a review-mode draft card is a
            # THIRD pending-Lead mechanism this early confirm/cancel-word
            # dispatch predates and has no built-in knowledge of; without
            # this check, "כן" against an on-screen draft card falls all
            # the way through to "אין פעולה שממתינה לאישור" (observed in
            # staging: the draft was built and shown correctly by
            # handle_lead_candidate(), but this EARLIER branch always wins
            # for confirm/cancel words specifically, since
            # handle_lead_candidate() itself is only reached further below
            # in this same request-handling function).
            #
            # N18 Phase 2: reuses _prefer_draft_now, computed once above at
            # the PR2 fast-path site — no second should_prefer_lead_draft()
            # Sessions read here.
            if _prefer_draft_now:
                from core.lead_candidate_handler import resolve_lead_draft_confirmation as _resolve_draft_early
                _draft_reply_early = _resolve_draft_early(identity, chat_id, channel, is_confirm=True, is_cancel=False)
                if _draft_reply_early is not None:
                    logger.info(
                        "[LCH] resolve_lead_draft_confirmation(confirm): user=%s status=%s reply=%.60s",
                        identity.memory_key, _draft_reply_early.status, _draft_reply_early.message,
                    )
                    if _out_meta is not None:
                        _out_meta["source_module"] = "action_gateway"
                    return _draft_reply_early.message

            # BUG-117: recency check BEFORE the unconditional Tier-1 gate
            # below. A fresh Tier-2 batch lead-preview ("📋 זיהיתי N לידים
            # אפשריים בקבוצה...", core/lead_candidate_handler.py's
            # _handle_clean_batch / session_store.py's pending_lead_preview,
            # BUG-058) was being hijacked into generic disambiguation of old,
            # unrelated Tier-1 ActionContracts — the same "stale contracts
            # never expire" failure mode BUG-115 already fixed within Tier-1
            # itself, but one level up (Tier-1-vs-Tier-2 precedence), never
            # touched by that fix. should_prefer_batch_preview() compares
            # this Tier-2 preview's timestamp against BUG-115's own Tier-1
            # bookmark and only short-circuits here when Tier-2 is genuinely
            # the more recently shown prompt; otherwise falls through
            # unchanged to the existing Tier-1-first logic below.
            from core.lead_candidate_handler import should_prefer_batch_preview as _prefer_t2
            if _prefer_t2(identity.memory_key, chat_id):
                from core.lead_candidate_handler import resolve_pending_lead_preview as _resolve_t2_early
                _t2_reply_early = _resolve_t2_early(identity, chat_id, is_confirm=True, is_cancel=False)
                if _t2_reply_early is not None:
                    logger.info(
                        "[LCH] resolve_pending_lead_preview(confirm, recency-preferred): user=%s reply=%.60s",
                        identity.memory_key, _t2_reply_early,
                    )
                    if _out_meta is not None:
                        _out_meta["source_module"] = "action_gateway"
                    return _t2_reply_early

            # BUG-056: check ActionGateway live contracts FIRST, regardless of
            # FEATURE_ACTION_GATEWAY — LCH's Tier-1 lead-preview confirmation
            # (core/lead_candidate_handler.py: _propose_lead_write) always
            # registers a real contract here, even when the flag is off (its
            # default). Only when Gateway has nothing pending do we fall back
            # to the flag-gated Stage A/B logic exactly as before.
            from core.action_gateway import action_gateway as _gw_cw
            # NOTE: deliberately NOT reusing _live_contracts_snapshot here —
            # left as its own fresh find_live_contracts() call. Not required
            # for the Case C read-amplification fix (this branch never
            # executes on a greeting turn, the reported regression's
            # scenario) and test_c89_preview_confirmation.py's
            # test_app_py_confirm_word_checks_gateway_before_flag_branch
            # statically asserts this exact call appears here, ahead of the
            # FEATURE_ACTION_GATEWAY flag branch — an intentional structural
            # invariant, not incidental text.
            _live_confirmation_contracts = _gw_cw.find_live_contracts(identity.memory_key)
            if _live_confirmation_contracts:
                _tc8_context = None
                if len(_live_confirmation_contracts) == 1:
                    try:
                        _tc8_context = _tc8_claim_contract(
                            _live_confirmation_contracts[0],
                            owner_kind="text",
                            turn_id=f"text:{uuid.uuid4()}",
                        )
                    except Exception:
                        logger.warning(
                            "[TC8] text confirmation ownership unavailable; refusing mutation",
                            exc_info=True,
                        )
                        return "⏳ הפעולה כבר בטיפול או אינה זמינה."
                _gw_reply = _gw_cw.route_confirmation_word(
                    identity.memory_key, approver_role=identity.role, out_meta=_out_meta,
                    post_approval_hook=_diamond_post_approval_hook,
                )
                if _tc8_context is not None:
                    _tc8_contract_after = _gw_cw.find_contract(
                        _live_confirmation_contracts[0].contract_id,
                    )
                    _tc8_finish_contract(
                        _tc8_context, _tc8_contract_after,
                        failure=_tc8_contract_after is None,
                    )
                logger.info(
                    "[ActionGateway] route_confirmation_word: user=%s reply=%.60s",
                    identity.memory_key, _gw_reply,
                )
                if _out_meta is not None:
                    _out_meta["source_module"] = "action_gateway"
                return _gateway_reply_with_promotion(_gw_reply, identity.memory_key)

            # BUG-058: no live Tier-1 ActionGateway contract — check the
            # Tier-2 batch lead-preview next (core/lead_candidate_handler.py's
            # _handle_clean_batch). Tier-1 always wins when both exist
            # simultaneously for the same chat_id (BUG-056 precedent, same
            # ordering as above) — this check runs only after Tier-1 found
            # nothing. Not gated by FEATURE_ACTION_GATEWAY — separate mechanism.
            from core.lead_candidate_handler import resolve_pending_lead_preview as _resolve_t2
            _t2_reply = _resolve_t2(identity, chat_id, is_confirm=True, is_cancel=False)
            if _t2_reply is not None:
                logger.info(
                    "[LCH] resolve_pending_lead_preview(confirm): user=%s reply=%.60s",
                    identity.memory_key, _t2_reply,
                )
                if _out_meta is not None:
                    _out_meta["source_module"] = "action_gateway"
                return _t2_reply

            from feature_flags import is_enabled as _flag_cw
            if _flag_cw("FEATURE_ACTION_GATEWAY"):
                # Stage B: Gateway הוא מקור האמת לאישור (אין contract חי -> "אין פעולה...")
                _gw_reply = _gw_cw.route_confirmation_word(
                    identity.memory_key, approver_role=identity.role, out_meta=_out_meta,
                    post_approval_hook=_diamond_post_approval_hook,
                )
                logger.info(
                    "[ActionGateway] route_confirmation_word: user=%s reply=%.60s",
                    identity.memory_key, _gw_reply,
                )
                if _out_meta is not None:
                    _out_meta["source_module"] = "action_gateway"
                return _gateway_reply_with_promotion(_gw_reply, identity.memory_key)
            else:
                # Stage A fallback (flag כבוי)
                from event_bus import bus as _bus_cw
                _canonical_pending = _bus_cw.find_pending_tool_approval(identity.memory_key)
                if _canonical_pending:
                    logger.info(
                        f"[PendingApproval] free-text confirm intercepted — tool approval exists "
                        f"({_canonical_pending['action_id']}) for {identity.memory_key}"
                    )
                    return (
                        f"יש פעולה שממתינה לאישור: {_canonical_pending['label']}\n"
                        f"נא לאשר דרך כפתור ✅/❌ בהודעת האישור המקורית."
                    )
                else:
                    logger.info(
                        f"[PendingApproval] free-text confirm, no pending for {identity.memory_key}"
                    )
                    # BUG-PENDING-APPROVAL-B follow-up: this is the path
                    # actually hit by default (FEATURE_ACTION_GATEWAY off) —
                    # must also surface a specific "superseded" message
                    # instead of looking identical to "nothing ever happened".
                    # Hotfix E: describe_superseded_reason() first (narrow,
                    # same-turn), describe_no_pending_reason() (now history-
                    # free — no stale/unrelated contract replay) otherwise.
                    return (
                        _gw_cw.describe_superseded_reason(identity.memory_key)
                        or _gw_cw.describe_no_pending_reason(identity.memory_key)
                    )
        elif _lower in _CANCEL_WORDS:
            # Lead Draft Card (Phase 1 follow-up) — same recency-preferred
            # check as the _CONFIRM_WORDS branch above, symmetric for "לא".
            # N18 Phase 2: reuses _prefer_draft_now (see confirm branch above).
            if _prefer_draft_now:
                from core.lead_candidate_handler import resolve_lead_draft_confirmation as _resolve_draft_cancel
                _draft_cancel_reply = _resolve_draft_cancel(identity, chat_id, channel, is_confirm=False, is_cancel=True)
                if _draft_cancel_reply is not None:
                    logger.info(
                        "[LCH] resolve_lead_draft_confirmation(cancel): user=%s status=%s reply=%.60s",
                        identity.memory_key, _draft_cancel_reply.status, _draft_cancel_reply.message,
                    )
                    if _out_meta is not None:
                        _out_meta["source_module"] = "action_gateway"
                    return _draft_cancel_reply.message

            # BUG-056: same reasoning as _CONFIRM_WORDS above — LCH's Tier-1
            # preview may have a live ActionGateway contract regardless of
            # FEATURE_ACTION_GATEWAY. If none, fall through unchanged (existing
            # behavior: only the _pending_approvals dict block above handles
            # cancel words; this elif is a no-op passthrough to Agent otherwise).
            from core.action_gateway import action_gateway as _gw_cancel
            # PR Hotfix B (ממצא CodeRabbit על PR #494): נקודת-הקריאה הישנה
            # הזו השאירה את recent_terminal בברירת-המחדל sentinel שלו, שנופלת
            # ל-find_most_recent_by_user() — חיפוש בלתי-מוגבל בגיל, אפילו לא
            # ה-24h-מוגבל. אותה מחלקת-באג ש-BUG-151 תיקן לענפי confirm/cancel
            # של ה-resolver הדטרמיניסטי של PR2: "לא" חופשי בלי live contract
            # אסור לו לעולם לשחזר contract טרמינלי לפי recency בלבד. המסלול
            # הזה רץ כברירת מחדל תמיד כשהדגל של PR2 כבוי — זו הייתה החשיפה
            # החיה, הלא-מוגנת.
            _cancel_context = None
            _cancel_live_contracts = _gw_cancel.find_live_contracts(identity.memory_key)
            if len(_cancel_live_contracts) == 1:
                try:
                    _cancel_context = _tc8_claim_contract(
                        _cancel_live_contracts[0],
                        owner_kind="text",
                        turn_id=f"text:{uuid.uuid4()}",
                    )
                except Exception:
                    logger.warning(
                        "[TC8] text cancellation ownership unavailable; refusing mutation",
                        exc_info=True,
                    )
                    return "⏳ הפעולה כבר בטיפול או אינה זמינה."
            _cancel_reply = _gw_cancel.route_cancellation_word(
                identity.memory_key, recent_terminal=None,
            )
            if _cancel_context is not None:
                _cancel_contract_after = _gw_cancel.find_contract(
                    _cancel_live_contracts[0].contract_id,
                )
                _tc8_finish_contract(
                    _cancel_context, _cancel_contract_after,
                    failure=_cancel_contract_after is None,
                )
            if _cancel_reply is not None:
                logger.info(
                    "[ActionGateway] route_cancellation_word: user=%s reply=%.60s",
                    identity.memory_key, _cancel_reply,
                )
                if _out_meta is not None:
                    _out_meta["source_module"] = "action_gateway"
                return _gateway_reply_with_promotion(_cancel_reply, identity.memory_key)

            # BUG-058: no live Tier-1 contract was cancelled (route_cancellation_word
            # returned None) — check the Tier-2 batch lead-preview next. Same
            # Tier-1-wins precedence as the _CONFIRM_WORDS branch above.
            from core.lead_candidate_handler import resolve_pending_lead_preview as _resolve_t2_cancel
            _t2_cancel_reply = _resolve_t2_cancel(identity, chat_id, is_confirm=False, is_cancel=True)
            if _t2_cancel_reply is not None:
                logger.info(
                    "[LCH] resolve_pending_lead_preview(cancel): user=%s reply=%.60s",
                    identity.memory_key, _t2_cancel_reply,
                )
                if _out_meta is not None:
                    _out_meta["source_module"] = "action_gateway"
                return _t2_cancel_reply

    # DIAMOND REMEDIATION D2 (C1 — "local text must be owned before
    # recommendation fallback"): read-only tool-catalog recommendations are
    # the LAST-resort fallback, never a first-class interceptor — moved here
    # from the very top of run_agent(), where it used to run before ANY
    # session/state was even loaded and could steal free text intended for
    # an active Deal enrichment field (e.g. estimated_value_notes containing
    # "אני צריך..."), a pending nested-create confirm, an active
    # commercial_completion field, or a pending approval. By this point in
    # the turn, every one of those higher-precedence local-state owners has
    # already had the chance to claim the turn and return; reaching here
    # means none of them did, so a tool-catalog match is the correct
    # fallback, never a race. Recommendations still come only from the
    # canonical external-tool catalog; no upload, execution, approval, or
    # new source of truth.
    try:
        from business_tool_registry import maybe_recommend
        _tool_recommendation = maybe_recommend(user_text)
    except Exception:
        _tool_recommendation = None
    if _tool_recommendation:
        if _out_meta is not None:
            _out_meta["source_module"] = "business_tool_registry"
        return _tool_recommendation

    # ── 2.6. Context Pronoun Resolution (C60) ────────
    # "תעלה לדסישנס"/"זה הנספח" וכד' — לפני intent detection, כדי שה-Router
    # וה-LLM יראו התייחסות מפורשת במקום לנחש מהקשר חלקי.
    user_text = resolve_context_pronouns(user_text, chat_id, session=_session_snapshot)

    # ── 2.7. C94 Stage ג/ד — IngressEnvelope (Telegram + WhatsApp/Twilio) ──
    # Built BEFORE routing/classification, per C94's validation gate. Only
    # wired for channel="telegram"/"whatsapp" with a real raw_event_id — Meta
    # WhatsApp Cloud API's webhook deliberately never passes raw_event_id
    # (see core/whatsapp_ingress_adapter.py's module docstring), so it never
    # reaches this block; it's still untouched/gated. A build/validate
    # failure here degrades to no envelope (envelope_id="") rather than
    # blocking the request — this is observability plumbing, not a new gate
    # on the agent pipeline.
    # FEATURE_INGRESS_ENVELOPE: kill-switch, default ON (see feature_flags.py
    # _DEFAULTS — C94 is already on main/likely in prod, so an unset flag must
    # behave as if true, or deploying this line would silently disable it).
    envelope_id = ""
    if _flag_enabled("FEATURE_INGRESS_ENVELOPE") and raw_event_id and channel in ("telegram", "whatsapp"):
        try:
            if channel == "telegram":
                from core.telegram_ingress_adapter import build_telegram_envelope
                envelope = build_telegram_envelope(identity=identity, raw_event_id=raw_event_id, text=user_text)
            else:
                from core.whatsapp_ingress_adapter import build_whatsapp_envelope
                envelope = build_whatsapp_envelope(identity=identity, raw_event_id=raw_event_id, text=user_text)
            envelope.validate()
            envelope_id = envelope.envelope_id
            _log_ingress_envelope_accepted(envelope)
        except Exception as exc:
            logger.error(
                "[C94] %s envelope build/validate failed chat=%s error_type=%s",
                channel, chat_id, type(exc).__name__,
            )

    # ── 2.9. Lead-Deal Association (Model B) — deterministic pre-Router
    # triggers ("קדם את X לעסקת Y" direct form, "תקדם ליד" guided-flow
    # start). Both are narrow, anchored regexes (lead_deal_link.py) that
    # no-op for any other text, so this cannot affect any other flow's
    # routing — see _is_fresh_deterministic_command()'s own use of the same
    # two functions for why a stale pending flow correctly yields to these.
    if _flag_enabled("LEAD_DEAL_LINK") and identity.role in ("owner", "admin"):
        from lead_deal_link import parse_direct_link_text, is_promote_lead_trigger
        _direct_link = parse_direct_link_text(user_text)
        if _direct_link is not None:
            _lead_query, _deal_query = _direct_link
            _link_reply = _resolve_and_queue_lead_deal_link(
                _lead_query, _deal_query, chat_id, channel, user_text, identity,
                out_meta=_out_meta,
            )
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
            return _link_reply
        if is_promote_lead_trigger(user_text):
            from session_store import lead_sessions as _ls_ldl_start
            _ls_ldl_start.set_lead_deal_link(chat_id, {"step": "awaiting_lead"}, channel=channel)
            if _out_meta is not None:
                _out_meta["source_module"] = "action_gateway"
            return "❓ איזה ליד?"

    # ── 3. Router — CORE_02.6 Integration ────────
    route = _safe_route(user_text, channel, identity, domain_from_channel, envelope_id=envelope_id)
    logger.info(route.to_log())

    # BUG-NEW-13: כעת ש-domain אמיתי ידוע, כתוב Lead Event (אם דולג למעלה
    # כי מדובר בליד קיים) עם ה-domain הנכון מה-Router, לא "general".
    if lead_capture_result is not None and lead_capture_result.record_id:
        try:
            from core.action_result import ClaimType as _ClaimType
            if lead_capture_result.claim_type == _ClaimType.FOUND:
                from lead_capture import capture_lead_event
                capture_lead_event(identity, user_text, lead_capture_result.record_id, domain=route.domain)
        except Exception as e:
            logger.warning(f"[LeadCapture] deferred lead event failed for {identity.memory_key}: {e}")

    # ── 3.5. Resolved-domain — single source of truth ──────────────
    # תיקון: COG (_gateway_whatsapp_reply) ו-approval_response קיבלו את
    # domain_from_channel הישן (לפני Router) במקום הדומיין הסופי שה-Router
    # קבע. מחושב פעם אחת ומשמש גם ל-out-param וגם ל-approval flow.
    resolved_route_domain = getattr(route.domain, "value", str(route.domain))
    if _resolved_domain is not None:
        _resolved_domain["domain"] = resolved_route_domain

    # BUG-122: an unresolved canonical action owns the mutation slot.  A new
    # contract-required request must stop before LeadCandidate/approval/Agent
    # code can create another contract or retain deferred work.  Resolution
    # words and numbered selections have already been handled above.
    try:
        from core.router.risk_router import (
            intent_requires_contract_for_success as _requires_contract,
        )
    except Exception:
        _requires_contract = None
    if (
        _live_contracts_snapshot
        and _requires_contract is not None
        and _requires_contract(getattr(route, "intent", None))
    ):
        logger.warning(
            "[BUG-122] pending_gate_decision=block_new_action "
            "live_contracts_count=%d batch_queue_count=0 intent=%s user=%s",
            len(_live_contracts_snapshot), getattr(route, "intent", None),
            _sanitize_id(identity.memory_key),
        )
        return (
            f"יש לך כרגע {len(_live_contracts_snapshot)} בקשות הממתינות לאישור. "
            "שלח *מאשר* או *בטל* כדי לפתור את הפעולה הקיימת, ואז שלח מחדש "
            "את הבקשה החדשה."
        )

    # בעלות Turn Coordinator: בקשת יצירת משימה מלאה היא בקשת mutation שלמה.
    # מתזמנים כאן את ה-contract הקנוני, אחרי שער התור/האישור ולפני Agent או LCH.
    if route.handler == Handler.TOOL and route.intent == "create_task":
        _task_parse = parse_deterministic_create_task(user_text)
        if _task_parse.certain:
            return _queue_deterministic_create_task(
                _task_parse.title, chat_id, channel, user_text, identity, _out_meta,
                task_parse=_task_parse,
            )
    if route.handler == Handler.TOOL and route.intent in {"update_task", "complete_task"}:
        return _queue_deterministic_task_update(
            route.intent, user_text, chat_id, channel, identity, _out_meta,
        )
    # BUG-CRM-BYPASS follow-up: same Turn Coordinator short-circuit as
    # create_task above — the Agent must never choose between crm_create_deal
    # and generic airtable_add for a structured Deal-creation request.
    # S2C: every recognized commercial completion intent stays deterministic.
    # The router owns field/state orchestration; this adapter only renders the
    # next contract-owned question or sends a complete payload to the same
    # approval queue used by the existing deterministic writers.  No Agent
    # fallback is permitted for these intents.
    _completion_entities = {
        "create_deal": "deal",
        "create_payment_term": "payment_term",
        "create_organization": "organization",
        "create_charge": "charge",
        # BUG-CHARGE-TERM-BYPASS: the ONLY entity a term-based Charge intent
        # may ever start — never the generic "charge" entity above, which
        # asks for a raw Amount and can silently treat a calculation basis as
        # the final Charge. router.py's Intent classification already keeps
        # these two intents mutually exclusive (an explicit "ידני"/"ישיר"
        # qualifier is required for the generic "create_charge" intent).
        "create_charge_from_term": "charge_from_term",
        "create_charge_payment": "payment",
    }
    if route.handler == Handler.TOOL and route.intent in _completion_entities:
        if _out_meta is not None:
            _out_meta["source_module"] = "action_gateway"
        from commercial_completion_routing import CommercialCompletionRouter
        _completion_router = CommercialCompletionRouter(
            queue=lambda tool, payload, continuation_hint=None: _queue_approval_detailed(
                tool, payload, chat_id, channel, user_text,
                trusted_source="deterministic_commercial_completion",
                continuation_hint=continuation_hint,
            )
        )
        _current_values = {
            "owner": getattr(identity, "user_id", ""),
        }
        if route.intent == "create_deal":
            # BUG-CRM-BYPASS-DEAL-OPTIONAL-NAME-MARKER (05/09/2026): gated
            # on domain_resolved, not certain -- route_request() already
            # only reaches Handler.TOOL for this intent once the domain is
            # confidently resolved (see its own CREATE_DEAL branches), so
            # this early return is purely the "domain itself is unresolved/
            # ambiguous" case. A missing Deal Name alone must never repeat
            # here: _current_values below omits "name" when it wasn't
            # extracted, and the Commercial Completion writer's own
            # per-field CLARIFY asks for it next, exactly like any other
            # missing Deal field -- never a second "name or domain?"
            # message once domain is already known.
            _deal_parse = parse_deterministic_create_deal(user_text)
            if not _deal_parse.domain_resolved:
                return "לא בטוח שהבנתי את שם העסקה או את התחום."
            _current_values["domain"] = _deal_parse.domain
            if _deal_parse.name:
                _current_values["name"] = _deal_parse.name
        if route.intent == "create_charge_from_term":
            # BUG-CHARGE-TERM-BYPASS follow-up #2 (live production): the
            # SAME message that triggered this intent often already names
            # the Deal/Term/Lead ("צור חיוב לעסקה X לפי תנאי Y עבור Z") —
            # seed them once into current_values so _prefill_charge_context()
            # below (and, on a later turn, the persisted-session continuation
            # path) can resolve each one through the real resolver instead
            # of asking a blank free-text question for information the user
            # already gave.
            _charge_ctx = parse_deterministic_charge_context(user_text)
            _charge_refs = {}
            if _charge_ctx.deal_ref:
                _charge_refs["deal"] = _charge_ctx.deal_ref
            if _charge_ctx.term_ref:
                _charge_refs["billing_term"] = _charge_ctx.term_ref
            if _charge_ctx.lead_ref:
                _charge_refs["lead"] = _charge_ctx.lead_ref
            if _charge_refs:
                _current_values["_charge_context_refs"] = _charge_refs
        _completion_result = _completion_router.start(
            _completion_entities[route.intent],
            current_values=_current_values,
            source_context={"domain": resolved_route_domain},
            identity={"owner": getattr(identity, "user_id", "")},
        )
        if route.intent == "create_charge_from_term":
            _completion_result = _prefill_charge_context(_completion_router, _completion_result, identity)
        if _completion_result.outcome == "CLARIFY":
            from session_store import lead_sessions as _completion_sessions
            _completion_sessions.set_commercial_completion(
                chat_id, serialize_completion_session(_completion_result.session)
            )
            if _out_meta is not None:
                _out_meta["commercial_completion_choices"] = tuple(_completion_result.choices)
                _out_meta["commercial_completion_choice_tokens"] = tuple(_completion_result.choice_tokens)
            return (
                _completion_result.prompt or "נא להשלים את הפרט הבא."
            )
        if _completion_result.outcome == "BLOCK":
            return _completion_result.reason or "לא ניתן להשלים את הפעולה בצורה בטוחה כרגע."
        return _finalize_deterministic_queue_outcome(
            _completion_result.queue_outcome or {}, chat_id, _out_meta,
            "DeterministicCommercialCompletion", "לא הצלחתי להעביר את הפעולה לאישור.",
        )

    # Phase 4C — Deterministic Commercial UPDATE Routing. Same Turn
    # Coordinator short-circuit as the CREATE flows above: a structurally-
    # recognized commercial-field UPDATE ("עדכן בעסקה X את הסטטוס ל-Y") must
    # never leave the Agent to choose airtable_update/crm_update_* AND a
    # record by itself. router.py's override only assigns Handler.TOOL for
    # these three intents once its own bounded grammar match already fired
    # (parse_deterministic_commercial_update), so re-parsing here just
    # recovers the same structured fields, never re-decides recognition.
    _UPDATE_FIELD_INTENT_TO_ENTITY = {
        "update_deal_field": "deal",
        "update_payment_term_field": "payment_term",
        "update_payment_field": "payment",
    }
    if route.handler == Handler.TOOL and route.intent in _UPDATE_FIELD_INTENT_TO_ENTITY:
        from core.deterministic_commercial_update import (
            parse_deterministic_commercial_update, resolve_deterministic_update_record,
        )
        _cu_parse = parse_deterministic_commercial_update(user_text)
        _entity_label_he = {"deal": "עסקה", "payment_term": "תנאי תשלום", "payment": "תשלום"}
        if not _cu_parse.matched or _cu_parse.entity != _UPDATE_FIELD_INTENT_TO_ENTITY[route.intent]:
            # Structural re-parse disagreed with the router's own decision
            # (should not happen — same function, same input). This is NOT
            # a "fall through to Agent" case — router.py only ever assigns
            # Handler.TOOL for these three intents after its own call to
            # this exact parser already recognized the message (REQUIRED
            # INVARIANT: a recognizable protected commercial UPDATE never
            # reaches Handler.AGENT merely because parsing was incomplete).
            # A mismatch here means something changed between the two calls
            # (never expected) — fail closed to a deterministic clarify
            # rather than silently proceed on disagreeing state.
            return "לא הצלחתי לוודא את פרטי בקשת העדכון. נא לנסח מחדש."
        elif _cu_parse.grammar_incomplete:
            _entity_label = _entity_label_he[_cu_parse.entity]
            return (
                f"זיהיתי בקשת עדכון ל{_entity_label} אך לא הצלחתי לנתח אותה במדויק. "
                f"נא לנסח כך: \"עדכן ב{_entity_label} <שם/מזהה> את <שדה> ל-<ערך>\"."
            )
        elif _cu_parse.unknown_field:
            return "איזה שדה תרצה לעדכן?"
        elif _cu_parse.missing_record_ref:
            _entity_label = _entity_label_he[_cu_parse.entity]
            return f"לאיזה {_entity_label} להתייחס? אפשר לציין שם, מזהה רשומה, או שזו הרשומה שיצרנו עכשיו."
        else:
            _resolve_status, _record_id, _clarify_msg = resolve_deterministic_update_record(
                _cu_parse.entity, _cu_parse.record_ref_kind, _cu_parse.record_ref_text,
                identity=identity, chat_id=chat_id, channel=channel,
            )
            if _resolve_status == "resolved":
                _cu_outcome = _queue_approval_detailed(
                    _cu_parse.tool_name, {"record_id": _record_id, _cu_parse.field: _cu_parse.value},
                    chat_id, channel, user_text,
                    trusted_source="deterministic_commercial_update",
                )
                return _finalize_deterministic_queue_outcome(
                    _cu_outcome, chat_id, _out_meta,
                    "DeterministicCommercialUpdate", "לא הצלחתי להעביר את העדכון לאישור.",
                )
            # Every other resolve_deterministic_update_record() status is
            # "clarify" — including an entity/kind with no deterministic
            # resolver at all (e.g. Payment by typed name). There is no
            # third "fall through to Agent" branch: the REQUIRED INVARIANT
            # is that a recognizable protected commercial UPDATE never
            # reaches Handler.AGENT merely because record resolution was
            # incomplete or unsupported.
            return _clarify_msg or "לא הצלחתי לזהות את הרשומה לעדכון."

    # ── 3.6. LeadCandidate Handler (Section 4B / BUG-NEW-10) ──────
    # בעל הבית מכתיב ליד ("משה יצחקוב 050... תשמור") — short-circuit לפני agent.
    # sender_identity (אליהו) נשמר קבוע; subject (הליד) מטופל בנפרד.
    # SPEC 1 (Capture Policy Router-Integration): הועבר לכאן מ-שלב "1.45"
    # (היה *לפני* ה-Router — bypass מלא של Identity→Router→Context→Agent).
    # ה-Router רץ עכשיו תמיד קודם — LCH מקבל domain אמיתי מ-domain_router
    # (resolved_route_domain) במקום רק את ה-content-regex guess הפנימי שלו.
    # gate זהה לגמרי לישן (identity.is_internal) — לא route.capture_tier.
    # BUG-056: route.capture_ic (ה-IngressClassification המלא שה-Router כבר
    # חישב) מועבר ל-LCH במקום שLCH יריץ classify_ingress() שוב על אותו טקסט —
    # קריאה יחידה במקום שתיים (double-classification fix).
    if getattr(identity, "is_internal", False):
        try:
            from core.lead_candidate_handler import handle_lead_candidate
            _lch_reply = handle_lead_candidate(
                identity, user_text, chat_id, channel, domain=resolved_route_domain,
                ic=route.capture_ic, intent=route.intent, session=_session_snapshot,
            )
            if _lch_reply is not None:
                if _out_meta is not None and channel == "telegram":
                    from session_store import lead_sessions as _draft_sessions
                    _draft = _draft_sessions.get_lead_draft(chat_id)
                    if _draft and _draft.get("mode") == "review":
                        _out_meta["lead_draft_callback_token"] = _draft.get("callback_token", "")
                # BUG-SB-01: COG sees "lead_candidate_handler" as a different speaker.
                # LCH is a deterministic Gateway path — mark as "action_gateway"
                # so the Single Speaker guard passes, same as other GatewayReply paths.
                if _out_meta is not None:
                    _out_meta["source_module"] = "action_gateway"
                return _lch_reply
        except Exception as _lch_exc:
            logger.warning("[LCH] handler failed (falling through to agent): %s", _lch_exc)

    # ── 4. Dispatch ───────────────────────────────
    if route.handler == Handler.ENGINEERING_NOTE:
        # SPEC-ROUTER-06: bug reports / debug instructions never reach the
        # Agent or tools — no business write, no self-reported-fix claim.
        return route.response_override or "קיבלתי דיווח באג. לא שיניתי את המערכת. צריך שינוי קוד, בדיקות ופריסה."

    if route.handler == Handler.CLARIFY:
        return clarify_response(route)

    if route.handler == Handler.APPROVAL and not _skip_approval:
        # שומרים את הדומיין שה-Router פתר בפועל, לא domain_from_channel הישן
        # — אחרת pending approval ישמור domain שגוי (למשל "general") ויחזיר
        # אותו ב-recursive call לאחר אישור.
        return approval_response(route, user_text, chat_id, channel, resolved_route_domain)

    # לא עושים BLOCK רגיל ללקוח — restricted ממשיך לסוכן
    if route.restricted:
        logger.warning(
            f"[Restricted] external request: "
            f"user={_sanitize_id(identity.user_id)} role={identity.role} "
            f"intent={route.intent} notify_owner=True tool_allowed=False"
        )

    # ── 5. Agent Loop ─────────────────────────────
    if _flag_enabled("EMERGENCY_STOP_AI"):
        logger.warning(
            f"[CostWatchdog] EMERGENCY_STOP_AI active — blocking agent for {_sanitize_id(identity.user_id)}"
        )
        return "⛔ מערכת ה-AI בעצירת חירום עקב עלות גבוהה. נסה שוב מאוחר יותר."

    # ── 5.1. Deterministic Denial Short-Circuit ────
    # כמה צירופי (intent, כלי משוער) ידועים כבר עכשיו ב-100% כך ששער מאוחר
    # יחסום אותם בכל מקרה, לא משנה מה Claude יעשה — מדלגים על סבב Claude
    # לגמרי, באותה קונבנציה כמו EMERGENCY_STOP_AI למעלה. שומרים על
    # tool_allowed (לא handler==AGENT): נתיבי RESTRICTED/blocked/clarify/
    # approval כבר חזרו למעלה או שיש להם מנגנון קיים משלהם בהמשך
    # (app.py, "הבקשה נרשמה במערכת.") — אסור להחליף אותם בהודעה הזו.
    if route.tool_allowed:
        denial = check_deterministic_denial(route.intent, identity)
        if denial is not None:
            logger.warning(
                f"[DeterministicDenial] {denial.reason} short-circuited before Agent | "
                f"intent={route.intent} tool={denial.tool_name} role={identity.role} "
                f"user={_sanitize_id(identity.user_id)}"
            )
            return denial.message

    try:
        # R24-04A: RouteDecision is the temporary runtime authority. Create
        # exactly one reasoning identity before the first paid attempt.
        resolved_capability = resolve_agent_capability(route)
        reasoning_operation = create_operation(resolved_capability)
        execution_context = create_execution_context(
            resolved_capability, reasoning_operation, turn_id=None,
        )
        research_mode = user_text.startswith("#") and identity.is_owner
        clean_msg     = user_text[1:].strip() if research_mode else user_text

        # Context מקבל domain + handler מהראוטר
        ctx = build_context(
            identity,
            user_text,
            domain  = route.domain,
            handler = route.handler,
            intent  = route.intent,
        )
        # C60: הזרקת "הקשר כלים" — מה רץ בסבב הקודם — ל-system prompt
        ctx.system_prompt += _build_tool_context(chat_id, session=_session_snapshot)
        # BUG-149: outcome of earlier-proposed actions — see docstring above.
        ctx.system_prompt += _build_action_resolution_context(ctx.memory_key)
        history = memory.get_for_claude(ctx.memory_key)

        # C4.1: trim history if too large — prevents silent context overflow
        MAX_HISTORY_CHARS = 60_000
        if len(str(history)) > MAX_HISTORY_CHARS:
            logger.warning(
                f"[Agent] history too large ({len(str(history))} chars) "
                f"for {ctx.memory_key} — trimming to last 6 messages"
            )
            history = history[-6:]

        messages = history + [{"role": "user", "content": clean_msg}]

        logger.info(
            f"[Agent] {ctx.identity_label} | "
            f"intent={route.intent} domain={route.domain} | "
            f"model={ctx.model} tools={len(ctx.allowed_tools)}"
        )

        final_reply     = "⚠️ לא התקבלה תשובה."
        tool_calls_made = 0
        tool_results_log: list[dict] = []   # A32: accumulates all tool results
        turn_evidence = TurnEvidenceSummary()
        # LL-11: dedup repeated read-only lookups (e.g. Sessions/Leads GET)
        # within this turn — same (tool, inputs) reuses the cached result
        # instead of re-querying Airtable.
        _turn_read_cache: dict[tuple, dict] = {}
        # BUG-V1-MULTI-PENDING-PAYLOAD-CONTAMINATION: a single agent turn must
        # not queue more than one mutating (requires_approval) action.
        _mutating_approvals_this_turn = 0
        # CXX/A32: הוסף lead capture evidence — FOUND≠CREATED ב-A32
        _lc_a32 = _action_result_to_a32_entry(lead_capture_result)
        if _lc_a32:
            tool_results_log.append(_lc_a32)
            _lc_meta = get_tool_meta(_lc_a32["tool"])
            turn_evidence.record_verification(
                "ok" if _lc_a32["ok"] else "failed",
                read_only=bool(_lc_meta and _lc_meta.read_only),
            )

        while True:
            from core.approval_turn_metrics import record_agent_call
            record_agent_call()
            response = client.messages.create(
                model       = ctx.model,
                max_tokens  = ctx.max_tokens,
                temperature = 0.2,
                system      = ctx.system_prompt,
                tools       = ctx.allowed_tools,
                messages    = messages,
            )

            cost_monitor.record_call(
                model      = ctx.model,
                tokens_in  = getattr(response.usage, "input_tokens",  0),
                tokens_out = getattr(response.usage, "output_tokens", 0),
                caller     = ctx.memory_key,
            )
            try:
                from core.cost_watchdog import log_usage as _cw_log
                _src_type = "claude_sonnet" if "sonnet" in ctx.model else "claude_haiku"
                _cw_log(_src_type,
                        getattr(response.usage, "input_tokens", 0) + getattr(response.usage, "output_tokens", 0),
                        {"caller": ctx.memory_key})
            except Exception:
                pass
            # Cost Telemetry Reliability PR2 (shadow only): durable
            # provider/service/model-generic recording, in ADDITION to the
            # two calls above (unchanged) — does not feed AI_Usage_Daily or
            # EMERGENCY_STOP_AI yet. See core/usage_telemetry.py.
            try:
                from core.usage_telemetry import (
                    record_llm_usage,
                    usage_attribution_from_context,
                )
                record_llm_usage(
                    source     = "run_agent",
                    model      = ctx.model,
                    tokens_in  = getattr(response.usage, "input_tokens",  0),
                    tokens_out = getattr(response.usage, "output_tokens", 0),
                    caller     = ctx.memory_key,
                    request_id = getattr(response, "id", None),
                    **usage_attribution_from_context(execution_context),
                )
            except Exception as e:
                logger.error(f"[UsageTelemetry] run_agent recording failed (non-fatal): {e}", exc_info=True)

            tool_uses   = [b for b in response.content if b.type == "tool_use"]
            text_blocks = [b for b in response.content if b.type == "text"]

            # C54: אם Claude ייצר text ו-tool_use באותה תשובה —
            # ה-text נוצר לפני שראה תוצאה. מבטלים אותו.
            # התשובה האמיתית תגיע ב-turn הבא עם ה-ToolResult.
            _c54_pending_text = False
            if tool_uses and text_blocks:
                _c54_pending_text = any(
                    any(w in b.text for w in ("ממתינ", "אישור", "pending", "⏳"))
                    for b in text_blocks
                )
                logger.info(f"[C54] Suppressed premature text_block alongside tool_use: "
                            f"{[b.text[:40] for b in text_blocks]}"
                            f"{' [approval-language detected]' if _c54_pending_text else ''}")
                # Stage B §5: record AgentObservation for C54 contradiction (approval text + tool_use)
                if _c54_pending_text:
                    try:
                        from core.action_gateway import action_gateway as _gw_c54
                        _gw_c54.record_agent_observation(
                            contract_id=None,
                            kind="contradiction",
                            text=f"C54: Agent produced approval-pending text alongside tool_use "
                                 f"({[tu.name for tu in tool_uses]}). "
                                 f"Suppressed text; approval gate will handle routing.",
                        )
                    except Exception:
                        pass
                text_blocks = []

            if not tool_uses:
                final_reply = text_blocks[0].text if text_blocks else "✅ פעולה הושלמה."
                break

            if tool_calls_made >= MAX_TOOL_TURNS:
                logger.warning(
                    f"[Agent] reached max tool turns ({tool_calls_made}/{MAX_TOOL_TURNS}) "
                    f"for user={_sanitize_id(identity.user_id)} role={identity.role} intent={route.intent}"
                )
                final_reply = (text_blocks[0].text if text_blocks
                               else "⚠️ הגעתי למגבלת הפעולות לריצה זו. נסה לפרק את הבקשה לשלבים.")
                break

            # ── Tool Loop ────────────────────────
            tool_results = []
            # BUG-149: pre-scan for 2+ mutating tool_use blocks in ONE model
            # response, BEFORE any of them is dispatched/queued. Root cause:
            # the Agent's own conversation memory never learned the outcome
            # of an earlier-proposed action (see _build_action_resolution_
            # context() above — BUG-149's actual mitigation for that), so a
            # later unrelated turn could see it as still-open and re-propose
            # it alongside the real current request. The existing
            # _mutating_approvals_this_turn>=1 gate below only blocks the
            # SECOND-and-later mutation, keeping the first — which, for a
            # response combining a stale proposal with the current one, can
            # be the STALE one, silently discarding the user's actual
            # current request. This pre-scan fails the entire response
            # closed instead: zero ActionContracts created, zero dispatcher/
            # tool_executor/pending-event calls, for any of them — keeping
            # neither the first nor the last. `_mutating_approvals_this_turn`
            # remains as a second, independent guard for mutations spread
            # across multiple round-trips within one turn (a different
            # shape this pre-scan does not cover, since it only inspects one
            # response at a time).
            _mutating_tool_uses = [
                tu for tu in tool_uses
                if getattr(get_tool_meta(tu.name), "requires_approval", False)
            ]
            _multi_mutation_mismatch = route.tool_allowed and len(_mutating_tool_uses) >= 2
            if _multi_mutation_mismatch:
                logger.warning(
                    "[BUG-149] MULTI_MUTATION_CONTEXT_MISMATCH turn user=%s count=%d tools=%s",
                    _sanitize_id(chat_id), len(_mutating_tool_uses),
                    [tu.name for tu in _mutating_tool_uses],
                )
                _mismatch_text = (
                    "⛔ הבקשה כללה כמה פעולות-כתיבה בו-זמנית ולא נשמרה אף אחת מהן. "
                    "אנא שלח מחדש בקשה אחת בלבד."
                )
                for tu in tool_uses:
                    tool_results.append({
                        "type": "tool_result", "tool_use_id": tu.id, "content": _mismatch_text,
                    })
                tool_results_log.append({
                    "tool": "__multi_mutation_context_mismatch__",
                    "content": _mismatch_text, "ok": False, "contract_id": None,
                    "terminal_outcome": "MULTI_MUTATION_CONTEXT_MISMATCH",
                    "created_this_turn": False,
                })
                turn_evidence.record_verification("failed", read_only=False)
            for tu in ([] if _multi_mutation_mismatch else tool_uses):
                if not route.tool_allowed:
                    logger.info(f"[Tool] Silently blocked by route (restricted): {tu.name}")
                    # Was "הבקשה התקבלה ותועבר לטיפול." — no forwarding mechanism
                    # actually exists (route.notify_owner is set but never consumed
                    # anywhere; see backlog item for building real notification).
                    # Honest about current state: request was received and logged,
                    # nothing more.
                    tool_results.append({
                        "type":        "tool_result",
                        "tool_use_id": tu.id,
                        "content":     "הבקשה נרשמה במערכת.",
                    })
                    turn_evidence.record_verification("failed", read_only=False)
                    continue

                try:
                    meta = enforce(tu.name, identity)
                except ToolDenied as e:
                    logger.warning(f"[Tool] Denied: {tu.name} for {identity.role}")
                    tool_results.append({
                        "type": "tool_result", "tool_use_id": tu.id, "content": str(e)
                    })
                    # PA-01: gate-authored, non-agent text — see
                    # docs/architecture/turn-coordinator/PA-01_PLANNING_GATE.md §4.2b.
                    tool_results_log.append({
                        "tool": tu.name, "content": str(e), "ok": False,
                        "terminal_outcome": "PERMISSION_DENIED",
                    })
                    turn_evidence.record_verification("failed", read_only=False)
                    continue

                # ── Approval Gate ─────────────────────
                if meta.requires_approval:
                    # BUG-091: preflight — a write enforce_leads_write_gate()
                    # provably blocks must never become a pending approval at
                    # all ("אושר אך נכשל בביצוע" is worse than never asking,
                    # and previously nothing stopped it from being queued).
                    # source is hardcoded "agent" — this branch IS the raw
                    # Agent tool_use loop, never a trusted internal call site;
                    # never read from tu.input, which Claude fully controls.
                    if tu.name in ("airtable_add", "airtable_update"):
                        try:
                            enforce_leads_write_gate(
                                tu.name, {"table": tu.input.get("table", "")}, source="agent",
                            )
                        except LeadsDirectWriteBlocked as e:
                            logger.warning(
                                f"[Approval] preflight blocked Leads write before queueing: {tu.name}"
                            )
                            tool_results.append({
                                "type": "tool_result", "tool_use_id": tu.id, "content": str(e)
                            })
                            # PA-01: gate-authored, non-agent text — see
                            # docs/architecture/turn-coordinator/PA-01_PLANNING_GATE.md §4.2b.
                            tool_results_log.append({
                                "tool": tu.name, "content": str(e), "ok": False,
                                "terminal_outcome": "PREFLIGHT_BLOCKED",
                            })
                            turn_evidence.record_verification("failed", read_only=meta.read_only)
                            continue

                    # BUG-V1-MULTI-PENDING-PAYLOAD-CONTAMINATION originally
                    # blocked (discarded) any second mutating approval in the
                    # same turn outright. The payload-contamination it cited
                    # was never actually reproduced — dict(tu.input) already
                    # made an independent copy per call both before and after
                    # that fix, and each _queue_approval() call already
                    # creates its own independent EventBus item +
                    # ActionContract. The blanket block conflated "prevent a
                    # hypothetical shared-memory hazard" with "prohibit more
                    # than one pending action per turn", silently discarding
                    # every task beyond the first in a multi-task request.
                    #
                    # BUG-122: once this turn has created an unresolved
                    # contract, later mutations are neither contracted nor
                    # retained. The user must resolve the existing action and
                    # resend the remaining request.
                    if _mutating_approvals_this_turn >= 1:
                        logger.info(
                            "[BUG-122] same_turn_mutation_blocked tool=%s "
                            "user=%s batch_queue_count=0",
                            tu.name, _sanitize_id(chat_id),
                        )
                        _deferred_content = (
                            "⛔ הפעולה הנוספת לא נשמרה. יש לפתור את הפעולה "
                            "הממתינה ואז לשלוח את הבקשה מחדש."
                        )
                        tool_results.append({
                            "type": "tool_result", "tool_use_id": tu.id,
                            "content": _deferred_content,
                        })
                        from core.action_gateway import resolve_canonical_tool as _resolve_deferred_tool
                        _deferred_action_tool = _resolve_deferred_tool(tu.name, dict(tu.input), user_text)
                        tool_results_log.append({
                            "tool": "__approval_blocked_pending__",
                            "content": _deferred_content,
                            "ok": False,
                            "contract_id": None,
                            "terminal_outcome": "APPROVAL_BLOCKED_PENDING",
                            "action_tool": _deferred_action_tool,
                            "created_this_turn": False,
                        })
                        continue
                    _approval_outcome = _queue_approval_detailed(
                        tu.name, dict(tu.input), chat_id, channel, user_text
                    )
                    result = _approval_outcome["message"]
                    # BUG-122 accounting fix (PR2 staging acceptance incident,
                    # 29/07/2026): a provably contract-less failure — payload
                    # canonicalization rejected the request before any
                    # persistence attempt — must not consume this turn's
                    # one-mutation slot. Every other outcome (real contract
                    # created, or a genuinely pre-existing/pending one found)
                    # still counts, preserving BUG-122's original intent.
                    if _approval_outcome.get("terminal_outcome") != "APPROVAL_QUEUE_NEVER_ATTEMPTED":
                        _mutating_approvals_this_turn += 1
                    tool_results.append({
                        "type": "tool_result", "tool_use_id": tu.id, "content": result
                    })
                    # BUG-V1-FAKE-APPROVAL-STATE: inject A32 sentinel so
                    # sanitize_agent_response can verify the "⏳ ממתינה לאישור"
                    # echo came from a real approval, not hallucinated text.
                    # PA-01 Main Integration Pass fix: "action_tool" MUST be
                    # the CANONICAL tool name _queue_approval_detailed()
                    # actually used to create the contract (resolve_canonical_
                    # tool() can rewrite it, e.g. sheets_append -> airtable_add
                    # — BUG-CANONICAL-TOOL-WIRING), never tu.name (the raw,
                    # pre-canonicalization tool the model happened to call) —
                    # using tu.name here would make a genuine contract
                    # invisible to PA-01's expected-tool scoping whenever
                    # canonicalization rewrote the tool.
                    # "created_this_turn" (follow-up fix): a non-None
                    # contract_id alone does NOT prove a contract was created
                    # THIS turn — ActionGateway.propose_action() also returns
                    # a real, non-None contract_id for a rejected/duplicate/
                    # pre-existing contract it merely found. See
                    # docs/architecture/turn-coordinator/PA-01_PLANNING_GATE.md
                    # §4.2a / §8.
                    tool_results_log.append({
                        "tool": "__approval_queued__",
                        "content": result,
                        "ok": _approval_outcome["ok"],
                        "contract_id": _approval_outcome["contract_id"],
                        "terminal_outcome": _approval_outcome["terminal_outcome"],
                        "action_tool": _approval_outcome["action_tool"],
                        "created_this_turn": _approval_outcome["created_this_turn"],
                        # F52 PR6: proven-sent flag (see _queue_approval_detailed_
                        # impl()'s own "owner_notified" comment) — .get() with a
                        # False default so pre-existing test mocks/older call
                        # shapes that don't set this key read as "not proven
                        # sent," never as a silent KeyError or a false True.
                        "owner_notified": _approval_outcome.get("owner_notified", False),
                        "reply_owner": _approval_outcome.get("reply_owner"),
                        "lifecycle_result": _approval_outcome.get("lifecycle_result"),
                        # TC6 (app.py integrator): ה-ActionLifecycleResult
                        # הקנוני, מוקרן לפי contract מדויק — סמכות
                        # בעלות-התשובה של Branch A/Branch B ב-run_agent()
                        # למטה, לא ה-scalar "reply_owner" התאם-לאחור בלבד.
                        "action_lifecycle_result": _approval_outcome.get("action_lifecycle_result"),
                        "final_response_count": _approval_outcome.get("final_response_count", 0),
                    })
                    if _approval_outcome["created_this_turn"]:
                        turn_evidence.record_approval_pending()
                    elif _approval_outcome["terminal_outcome"] == "APPROVAL_QUEUE_ORPHANED":
                        turn_evidence.record_unverified_effect()
                    else:
                        turn_evidence.record_verification("failed", read_only=meta.read_only)
                    continue

                dedup_key = (tu.name, tuple(sorted(tu.input.items(), key=lambda kv: kv[0])))
                if meta.read_only and dedup_key in _turn_read_cache:
                    logger.info(f"[Tool] {tu.name} | dedup hit (LL-11) — reusing this turn's result")
                    cached = _turn_read_cache[dedup_key]
                    raw, result, result_text = cached["raw"], cached["result"], cached["result_text"]
                else:
                    logger.info(
                        "[Tool] name=%s input_key_count=%d",
                        tu.name,
                        len(tu.input or {}),
                    )
                    # BUG-091: raw Agent tool_use loop — always "agent",
                    # explicit for clarity/defense-in-depth even though
                    # airtable_add/update never reach this branch (both
                    # requires_approval=True, handled above).
                    raw    = dispatch_tool(tu.name, tu.input, identity, trusted_source="agent")
                    result = validate_tool_output(tu.name, raw)
                    result_text = _tool_user_message(result)
                    logger.info(
                        "[Tool] name=%s result_type=%s",
                        tu.name,
                        type(result).__name__,
                    )
                    if meta.read_only:
                        _turn_read_cache[dedup_key] = {"raw": raw, "result": result, "result_text": result_text}

                # A32 — verify tool actually succeeded
                exec_check = verify_execution(tu.name, result)
                if exec_check.status == "failed":
                    logger.error(f"[A32] Execution failed: {tu.name} — {exec_check.reason}")
                    result_text = f"❌ הפעולה לא הושלמה: {exec_check.reason}"
                elif exec_check.status == "warn":
                    logger.warning(f"[A32] Execution warn: {tu.name} — {exec_check.reason}")
                turn_evidence.record_verification(exec_check.status, read_only=meta.read_only)

                # Fix 2: persist successful write results for next-turn memory
                if tu.name in _MEMORABLE_TOOLS and "❌" not in result_text:
                    memory.add(
                        ctx.memory_key,
                        "user",   # only "user"/"assistant" valid in Claude messages[]
                        f"[🔧 {tu.name}]: {str(tu.input)[:60]} → {result_text[:60]}"
                    )

                entry = {"type": "tool_result", "tool_use_id": tu.id, "content": result_text}
                tool_results.append(entry)
                # A32: separate record (not sent to the API) — carries the real
                # tool name + ok status so sanitize_agent_response can verify
                # claims by tool identity, not by guessing from response text.
                tool_results_log.append({
                    "tool":    tu.name,
                    "content": result_text,
                    "ok":      exec_check.status != "failed",
                })
                # C60: זיכרון בין סבבים — "תעלה לדסישנס" אחרי כלי קודם יזהה שהוא רץ
                _capture_last_tool_result(chat_id, tu.name, result, tu.input, exec_check.status != "failed")

            # PR1 single-speaker boundary: once a real approval turn is owned
            # by the Gateway, do not call the Agent again and do not let any
            # fallback/status/success text escape from this function. The
            # Gateway prompt was either already delivered directly, or its
            # one safe message is returned for the channel adapter to send.
            # TC6 (app.py integrator): Branch A (בעלות Gateway קנונית) ו-
            # Branch B (turn מתואם, בעלות לא-ניתנת-לאימות) נגזרות שתיהן
            # מאותה רשומת tool_results_log מתואמת — לא משני היגדים
            # בלתי-תלויים על אותו log (סוגר את הפער-כפול-סמכות שתועד
            # ב-BUG-162_SINGLE_SPEAKER_CLOSURE_AUDIT_20260807.md §2.4).
            # נוכחות ה-sentinel לבדה לעולם אינה מספיקה — רק
            # action_lifecycle_result.reply_owner=="gateway" האמיתי, המוקרן
            # לפי contract מדויק, קובע.
            _gateway_owned = None
            _ownership_verification_failed_entry = None
            _correlated_approval_entry = next((
                entry for entry in reversed(tool_results_log)
                if entry.get("tool") == "__approval_queued__"
            ), None)
            if _correlated_approval_entry is not None:
                if _correlated_approval_entry.get("terminal_outcome") == _APPROVAL_OWNERSHIP_VERIFICATION_FAILED:
                    # Branch B: contract אמיתי נגע ב-turn הזה, אך הקרנת
                    # הבעלות שלו לפי contract מדויק לא ניתנה לאישור.
                    _ownership_verification_failed_entry = _correlated_approval_entry
                else:
                    _entry_action_lifecycle_result = _correlated_approval_entry.get("action_lifecycle_result")
                    if (
                        _entry_action_lifecycle_result is not None
                        and getattr(_entry_action_lifecycle_result, "reply_owner", None) == "gateway"
                    ):
                        # Branch A: בעלות Gateway קנונית, מאושרת.
                        _gateway_owned = _correlated_approval_entry

            if (
                _ownership_verification_failed_entry is not None
                and _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX")
            ):
                # Branch B — עצירת-בטיחות, לא סמכות בעלות-תשובה שנייה. שום
                # ActionLifecycleResult (אמיתי או מומצא) לא עומד מאחורי
                # הענף הזה; שום reply_owner="gateway" לא נטען; ה-Agent
                # לעולם לא מקבל סבב נוסף ב-turn הזה. משקף בדיוק את הצורה
                # של owner_notified/final_response_count של Branch A, כדי
                # שהודעה שכבר נמסרה לעולם לא תוכפל. הערת-תיקון טלמטריה:
                # לא reply_owner="unverified" — "unverified" אינו בעלים;
                # ownership_verification="failed" הוא שדה-תצפית נפרד,
                # לא טענת-בעלות.
                #
                # CodeRabbit round: זהו בדיוק מקרה-הקצה שהמנגנון הזה נועד
                # לזהות — בלי log ייעודי הוא בלתי-נצפה לחלוטין בפרודקשן
                # (Branch A רושם OwnershipSignal+evidence-finalizer;
                # Branch B חוזר לפני שניהם). רושמת log מובנה יחיד, לפני
                # ה-return.
                logger.warning(
                    "[TC6] ownership_verification=failed contract=%s "
                    "owner_notified=%s intent=%s user=%s — עצירת-בטיחות "
                    "(Branch B), לא סמכות בעלות שנייה",
                    _ownership_verification_failed_entry.get("contract_id"),
                    bool(_ownership_verification_failed_entry.get("owner_notified")),
                    getattr(route, "intent", "unknown"),
                    _sanitize_id(identity.memory_key),
                )
                # Cross-Layer Impact Matrix (RP5 guard, §1.5): Branch A כבר
                # צורכת את RP4's shadow evidence classifier
                # (observe_shadow_finalizer) כדי ש-turn_evidence.
                # safe_record() יכלול גם turns בבעלות-Gateway — Branch B
                # היה מדלג על זה במלואו (אף תצפית-shadow, לא רק אף
                # OwnershipSignal), מה שהיה משאיר בדיוק את מקרה-הקצה
                # שה-guard נועד לתפוס בלתי-נראה לחלוטין ל-RP4/RP5. לא
                # מנגנון-הצדקה עצמאי חדש — אותה קריאה קיימת בדיוק ל-RP4's
                # observe_shadow_finalizer(), shadow-only, לעולם לא חוסמת.
                try:
                    _evidence_finalizer_state = get_evidence_finalizer_state()
                    _ignored_text, _evidence_comparison = observe_shadow_finalizer(
                        "",
                        turn_evidence,
                        state=_evidence_finalizer_state,
                        approval_prompt_sent=bool(
                            _ownership_verification_failed_entry.get("owner_notified"),
                        ),
                    )
                    if _out_meta is not None and _evidence_comparison is not None:
                        _out_meta["evidence_finalizer_shadow"] = {
                            **_evidence_comparison.safe_record(),
                            "evidence": turn_evidence.safe_record(),
                        }
                    if _evidence_comparison is not None:
                        # TC7-B2: no ActionLifecycleResult (real or invented)
                        # stands behind Branch B (see comment above) -- an
                        # RP4 agent-loop surface with no correlated
                        # lifecycle, exactly TC7-B1's lifecycle_state=None case.
                        _claim_authorization = observe_claim_authorization_shadow(
                            _evidence_comparison,
                            lifecycle_state=None,
                            state=_evidence_finalizer_state,
                        )
                        # TC7-B3: capture the authorization decision on the
                        # turn's own recorded output -- previously computed
                        # and discarded here, reachable only via a log line.
                        if _out_meta is not None and _claim_authorization is not None:
                            _out_meta["claim_authorization"] = _claim_authorization.safe_record()
                except Exception:
                    logger.debug(
                        "[EvidenceFinalizerShadow] ownership-verification-failed "
                        "observation skipped",
                        exc_info=True,
                    )
                if _out_meta is not None:
                    _out_meta.update({
                        "final_response_count": 1,
                        "canonical_state": "ownership_verification_failed",
                        "ownership_verification": "failed",
                    })
                return (
                    "" if _ownership_verification_failed_entry.get("owner_notified")
                    else _ownership_verification_failed_entry.get("content", "")
                )

            if (
                _gateway_owned is not None
                and _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX")
            ):
                _lifecycle = _gateway_owned.get("lifecycle_result")
                try:
                    from core.turn_envelope import build_ownership_signal, log_ownership_signal
                    _ownership_signal = build_ownership_signal(
                        recognized_intent=getattr(route, "intent", "unknown"),
                        selected_handler=getattr(route, "handler", "unknown"),
                        tool_use_emitted=True,
                        approval_queued=True,
                        final_reply="",
                        reply_owner="gateway",
                    )
                    log_ownership_signal(
                        _ownership_signal, canonical_user_id=identity.memory_key,
                    )
                except Exception:
                    logger.debug(
                        "[TurnEnvelope] gateway ownership signal skipped due to error",
                        exc_info=True,
                    )
                try:
                    _evidence_finalizer_state = get_evidence_finalizer_state()
                    _ignored_text, _evidence_comparison = observe_shadow_finalizer(
                        "",
                        turn_evidence,
                        state=_evidence_finalizer_state,
                        approval_prompt_sent=bool(_gateway_owned.get("owner_notified")),
                    )
                    if _out_meta is not None and _evidence_comparison is not None:
                        _out_meta["evidence_finalizer_shadow"] = {
                            **_evidence_comparison.safe_record(),
                            "evidence": turn_evidence.safe_record(),
                        }
                    if _evidence_comparison is not None:
                        # TC7-B2: the exact, already-correlated WS2
                        # ActionLifecycleResult for this turn's contract is
                        # already in memory (_gateway_owned's own
                        # "action_lifecycle_result", the same object that
                        # granted reply_owner=="gateway" above) -- its
                        # .lifecycle_state, never the F52 canonical_state
                        # used for _out_meta above. No repository read.
                        _claim_authorization = observe_claim_authorization_shadow(
                            _evidence_comparison,
                            lifecycle_state=getattr(
                                _gateway_owned.get("action_lifecycle_result"),
                                "lifecycle_state", None,
                            ),
                            state=_evidence_finalizer_state,
                        )
                        # TC7-B3: capture the authorization decision on the
                        # turn's own recorded output -- previously computed
                        # and discarded here, reachable only via a log line.
                        if _out_meta is not None and _claim_authorization is not None:
                            _out_meta["claim_authorization"] = _claim_authorization.safe_record()
                except Exception:
                    logger.debug(
                        "[EvidenceFinalizerShadow] gateway-owned observation skipped",
                        exc_info=True,
                    )
                if _out_meta is not None:
                    _out_meta.update({
                        "reply_owner": "gateway",
                        "final_response_count": 1,
                        "canonical_state": getattr(_lifecycle, "canonical_state", None),
                    })
                return "" if _gateway_owned.get("owner_notified") else getattr(
                    _lifecycle, "safe_user_message", _gateway_owned.get("content", "")
                )

            tool_calls_made += 1

            # ⏳ keep typing indicator alive between tool calls
            if channel == "telegram":
                try:
                    bot.send_chat_action(chat_id, "typing")
                except Exception as exc:
                    logger.debug(
                        "[Tool] typing indicator failed error_type=%s",
                        type(exc).__name__,
                    )

            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user",      "content": tool_results})

        # A32 — final hallucination check before reply reaches user
        final_reply = sanitize_agent_response(
            final_reply, tool_results_log,
            _gateway_active=_flag_enabled("FEATURE_ACTION_GATEWAY"),
        )

        # BUG-122: pending approval queue pollution suppressing explicit new
        # actions. Live incident: Router confidently recognized a contract-
        # requiring intent (create_task, conf=0.95) with 5 pre-existing live
        # ActionContracts for this identity; the agent emitted zero tool
        # calls and queued no new approval, but its own free text happened
        # to read as action/pending-status-shaped — Single-Speaker's blanket
        # rule above (_gateway_active + pattern match) then replaced it with
        # _SINGLE_SPEAKER_FALLBACK ("לא הצלחתי לבצע את הפעולה"), which is
        # misleading here: nothing was actually attempted, so "I failed" is
        # false, and the message gives the user no path forward. Only
        # intervenes on that exact combination — a confidently-recognized,
        # contract-requiring intent with zero turn activity — never touches
        # PA-01's own flag/state (intent_requires_contract_for_success() is
        # PA-01's existing single policy source, reused, not duplicated),
        # RP5/F52, or approval execution. Text-only improvement.
        try:
            from core.router.risk_router import intent_requires_contract_for_success as _b121_contract_required
        except Exception:
            _b121_contract_required = None
        _b121_intent = getattr(route, "intent", None)
        _b121_approval_queued_this_turn = any(
            r.get("tool") == "__approval_queued__" for r in tool_results_log
        )
        _b121_stale_count = sum(
            1 for c in (_live_contracts_snapshot or [])
            if time.time() - getattr(c, "created_at", time.time()) > _LIVE_CONTRACT_STALE_SECONDS
        )
        if (
            final_reply == _SINGLE_SPEAKER_FALLBACK
            and tool_calls_made == 0
            and not _b121_approval_queued_this_turn
            and _b121_contract_required is not None
            and _b121_contract_required(_b121_intent)
            and _live_contracts_snapshot
        ):
            logger.warning(
                "[BUG-122] pending_gate_decision=ask_queue_resolution live_contracts_count=%d "
                "stale_contracts_count=%d intent=%s user=%s",
                len(_live_contracts_snapshot), _b121_stale_count, _b121_intent,
                _sanitize_id(identity.memory_key),
            )
            final_reply = (
                f"יש לך כרגע {len(_live_contracts_snapshot)} בקשות הממתינות לאישור. "
                "כדי להמשיך, שלח *מאשר*/*בטל* לגבי הבקשות הקיימות, או נסח שוב את "
                "הבקשה החדשה שלך במפורש."
            )
        # Case C2 signal (see docs/architecture/turn-coordinator/
        # CASE_C_CLARIFICATION_CONTINUITY.md) — final_reply reads as a
        # pending-approval claim but this turn ends with nothing actually
        # pending and nothing newly queued.
        #
        # Read-amplification fix: this used to re-query find_live_contracts()
        # + batch_queue.count_pending() fresh here. Reuses the turn-start
        # _live_contracts_snapshot/_batch_count_snapshot (from "1.65")
        # instead — provably equivalent, not just cheaper: this code path is
        # only reached after falling through to the Agent tool loop (every
        # confirm/disambiguation/cancellation/override route returns early,
        # before this point), so the only way contract/batch-queue state can
        # have changed since turn start is a _queue_approval() call
        # succeeding this turn — which is exactly what
        # approval_queued_this_turn (tool_results_log's __approval_queued__
        # sentinel) already detects and short-circuits on inside
        # detect_case_c2_signal(). When approval_queued_this_turn is False,
        # nothing on this path could have touched either count, so the
        # turn-start values are still accurate; deliberately does not re-read
        # session_store either (LL-11 single-read invariant) — lead-preview
        # coverage remains intentionally out of scope for this signal, see
        # the doc. Log-only: never blocks/alters final_reply.
        try:
            from core.turn_envelope import detect_case_c2_signal, log_case_c_signal
            _turn_start_queue_count = len(_live_contracts_snapshot) + _batch_count_snapshot
            _approval_queued_this_turn = any(
                r.get("tool") == "__approval_queued__" for r in tool_results_log
            )
            if detect_case_c2_signal(
                final_reply,
                queue_count=_turn_start_queue_count,
                approval_queued_this_turn=_approval_queued_this_turn,
            ):
                log_case_c_signal("C2", canonical_user_id=identity.memory_key)
        except Exception:
            logger.debug("[TurnEnvelope] case_c2 detection skipped due to error", exc_info=True)

        # Ownership signal (routine, every agent-handled turn — not just
        # anomalies): recognized_intent/selected_handler/tool_use_emitted/
        # approval_queued/agent_claimed_approval/reply_owner. Requested to
        # prove precisely where the agent takes over reply ownership without
        # a backing action — a generalization of the Case C2 check above
        # with the routing context (which intent, which handler) attached,
        # logged for every turn so the population can be measured, not only
        # the already-suspected ones. Reuses route/tool_calls_made/
        # _approval_queued_this_turn already computed this turn — no new
        # reads. Log-only: never blocks/alters final_reply. Covers Telegram
        # and WhatsApp text turns identically, since both share this same
        # run_agent() code path.
        try:
            from core.turn_envelope import build_ownership_signal, log_ownership_signal
            # TC6 (app.py integrator): reply_owner כאן נגזר מאותה
            # action_lifecycle_result מתואמת-מדויקת שגם Branch A למעלה
            # קורא — לא עוד ניבוי-נוכחות-בלבד עצמאי על אותו
            # tool_results_log (סוגר את הפער-כפול-סמכות שתועד
            # ב-BUG-162_SINGLE_SPEAKER_CLOSURE_AUDIT_20260807.md §2.4).
            # מגיע לכאן רק כשה-early-return של Branch A/Branch B למעלה לא
            # הופעל (הדגל כבוי, או שאף ענף לא תאם) — לכן לא יכול לסתור
            # אותם מבנית, ששניהם קוראים את אותה הרשומה באותו אופן.
            _signal_correlated_entry = next((
                entry for entry in reversed(tool_results_log)
                if entry.get("tool") == "__approval_queued__"
            ), None)
            _signal_action_lifecycle_result = (
                _signal_correlated_entry.get("action_lifecycle_result")
                if _signal_correlated_entry is not None else None
            )
            if _flag_enabled("FEATURE_SINGLE_SPEAKER_APPROVAL_UX"):
                _signal_reply_owner = (
                    "gateway"
                    if (
                        _signal_action_lifecycle_result is not None
                        and getattr(_signal_action_lifecycle_result, "reply_owner", None) == "gateway"
                    )
                    else "agent"
                )
            else:
                # תיקון-רולבק (סבב CodeRabbit): כשהדגל כבוי, ה-producer
                # (_queue_approval_detailed_impl) לעולם לא מצרף
                # action_lifecycle_result (ראו השערים על _flag בפונקציה
                # ההיא) — לכן ההיגד לעיל תמיד היה נופל ל-"agent" גם עבור
                # turn שבו אישור אכן נוצר, מה שהופך כל turn כזה תחת דגל
                # כבוי מ-"gateway" (ה-legacy) ל-"agent" בשקט. משמרת כאן את
                # ניבוי-הנוכחות-בלבד המדויק שהיה קיים לפני TC6, כדי
                # שהתצפית תישאר זהה-בייט כשה-producer עצמו לא השתנה.
                _signal_reply_owner = "gateway" if _approval_queued_this_turn else "agent"
            _ownership_signal = build_ownership_signal(
                recognized_intent=getattr(route, "intent", "unknown"),
                selected_handler=getattr(route, "handler", "unknown"),
                tool_use_emitted=tool_calls_made > 0,
                approval_queued=_approval_queued_this_turn,
                final_reply=final_reply,
                reply_owner=_signal_reply_owner,
            )
            log_ownership_signal(_ownership_signal, canonical_user_id=identity.memory_key)
        except Exception:
            logger.debug("[TurnEnvelope] ownership signal skipped due to error", exc_info=True)

        # ── PA-01 — Phantom Approval Prompt structural enforcement ──────
        # docs/architecture/turn-coordinator/PA-01_PLANNING_GATE.md (approved
        # commit 81676ad). State-only: never inspects final_reply's text at
        # any point. is_hijack/detect_case_c2_signal() above are
        # observability/shadow-metrics/defense-in-depth only, not read here
        # (decision 8) — this block does not consume _ownership_signal.
        try:
            from core.router.risk_router import intent_requires_contract_for_success
            _pa01_contract_required = intent_requires_contract_for_success(getattr(route, "intent", None))
        except Exception:
            # Cannot classify -> treat as non-contract-required (matrix row 1),
            # per decision 5 — never fail an ordinary turn because PA-01's own
            # classifier broke. A PA-01 coverage gap if it ever fires,
            # accepted per fail-safe-degraded policy's own asymmetry.
            _pa01_contract_required = False

        if _pa01_contract_required:
            from feature_flags import get_pa01_enforcement_state
            _pa01_state = get_pa01_enforcement_state()
            if _pa01_state in ("shadow", "enforce"):
                try:
                    from core.router.risk_router import (
                        expected_tool_for_intent, contract_capable_this_turn,
                    )
                    _pa01_expected_tool = expected_tool_for_intent(getattr(route, "intent", None))
                    _pa01_contract_created = _pa01_contract_created_for_expected_tool(
                        tool_results_log, _pa01_expected_tool,
                    )
                    _pa01_outcome = None if _pa01_contract_created else _pa01_structured_terminal_outcome(
                        tool_results_log, _pa01_expected_tool,
                    )
                    _pa01_capable = (
                        _pa01_contract_created  # row 2 short-circuits capability entirely
                        or contract_capable_this_turn(route, identity, ctx)
                    )
                except Exception as exc:
                    # Fail-safe degraded (decision 5): cannot verify state ->
                    # block, forcing the Phantom row specifically, never the
                    # capability row (a broken check must not be misreported
                    # as "your role can't do this"). Distinct log marker.
                    logger.error(
                        "[PA-01] PA01_ENFORCEMENT_ERROR error_type=%s user=%s",
                        type(exc).__name__, _sanitize_id(identity.memory_key),
                    )
                    _pa01_contract_created, _pa01_outcome, _pa01_capable = False, None, True

                # Matrix row 2 — a contract for THIS intent's own expected
                # tool genuinely exists: nothing to do, Gateway's own message
                # already stands. A contract for a different tool does not
                # satisfy this row — it falls through exactly like no contract.
                if not _pa01_contract_created:
                    _pa01_response = None
                    if not _pa01_capable:
                        # Matrix row 5 — capability/permission gap.
                        _pa01_response = _PA01_CAPABILITY_UNAVAILABLE_FALLBACK
                        _pa01_row = "capability_unavailable"
                    elif _pa01_outcome is not None:
                        # Matrix row 3 — a real, gate-authored terminal outcome exists.
                        _outcome_kind, _outcome_message = _pa01_outcome
                        _pa01_response = _outcome_message  # the gate's own text, not agent text
                        _pa01_row = _outcome_kind.lower()
                    else:
                        # Matrix row 4 — the actual Phantom Approval Prompt case.
                        _pa01_response = _PA01_PHANTOM_APPROVAL_FALLBACK
                        _pa01_row = "phantom_approval_prompt"

                    if _pa01_response is not None:
                        logger.warning(
                            "[PA-01] %s state=%s user=%s intent=%s action=%s",
                            _pa01_row, _pa01_state, _sanitize_id(identity.memory_key),
                            getattr(route, "intent", "unknown"),
                            "blocked" if _pa01_state == "enforce" else "would_block",
                        )
                        if _pa01_state == "enforce":
                            final_reply = _pa01_response

        # PR-RP4 — compare the current response with structured turn evidence.
        # This observer always returns the exact input text; RP5 owns any future
        # enforcement/footer/fallback changes.
        #
        # F52 PR6: approval_prompt_sent is proven per-entry via the
        # __approval_queued__ sentinel's own "owner_notified" key (set only
        # when app.py's _queue_approval_detailed_impl() actually sent the
        # owner a message this turn — see that key's own comment), not
        # inferred from evidence.approvals_pending alone: a deferred batch
        # item (__approval_deferred_batch__) also counts as approval_pending
        # evidence but never sends the owner a direct notification.
        _claim_authorization = None
        _evidence_finalizer_state = "off"
        try:
            _approval_prompt_sent_this_turn = any(
                r.get("tool") == "__approval_queued__" and r.get("owner_notified")
                for r in tool_results_log
            )
            _evidence_finalizer_state = get_evidence_finalizer_state()
            final_reply, _evidence_comparison = observe_shadow_finalizer(
                final_reply,
                turn_evidence,
                state=_evidence_finalizer_state,
                approval_prompt_sent=_approval_prompt_sent_this_turn,
            )
            if _out_meta is not None and _evidence_comparison is not None:
                _out_meta["evidence_finalizer_shadow"] = {
                    **_evidence_comparison.safe_record(),
                    "evidence": turn_evidence.safe_record(),
                }
            if _evidence_comparison is not None:
                # TC7-B2: this is the general Agent-loop turn path -- no
                # single ActionContract is necessarily correlated to the
                # whole turn here (it may span zero, one, or several tool
                # calls). No repository read is added to derive one;
                # lifecycle_state=None is exactly TC7-B1's designed-for
                # RP4 agent-loop-surface case.
                _claim_authorization = observe_claim_authorization_shadow(
                    _evidence_comparison,
                    lifecycle_state=None,
                    state=_evidence_finalizer_state,
                )
                # TC7-B3: capture the authorization decision on the turn's
                # own recorded output -- previously computed and discarded
                # here, reachable only via a log line.
                if _out_meta is not None and _claim_authorization is not None:
                    _out_meta["claim_authorization"] = _claim_authorization.safe_record()
        except Exception as _evidence_exc:
            logger.warning(
                "[EvidenceFinalizerShadow] observer_failed error_type=%s",
                type(_evidence_exc).__name__,
            )

        # RP5 — evidence enforcement. Gated on the SAME FEATURE_EVIDENCE_FINALIZER
        # flag PR-RP4/TC7-B already read (get_evidence_finalizer_state() docstring:
        # "enforce": RP5 additionally blocks..." -- no new flag). Only blocks the
        # one shape TC7-B is actually authoritative over: the agent's own free text
        # asserting execution success (legacy_response_claim == "success") when
        # TC7-B's evidence+lifecycle decision does not authorize a success claim.
        # Never invents evidence, never turns a failure into a success, never
        # infers success from the absence of an exception -- authorized/not comes
        # straight from the already-computed claim_authorization decision. An
        # exception above leaves _claim_authorization None, so a computation
        # failure fails OPEN here (final_reply unchanged), matching every other
        # observer in this block (PA-01, RP4) -- never blocks a reply over an
        # unrelated bug in the observer itself. Informational/non-execution
        # claims (legacy_response_claim != "success") are never touched.
        if (
            _evidence_finalizer_state == "enforce"
            and _claim_authorization is not None
            and _claim_authorization.legacy_response_claim == "success"
            and not _claim_authorization.authorized
        ):
            logger.error(
                "[RP5] blocking unauthorized success claim: canonical_claim=%s "
                "authorization_reason=%s evidence_status=%s user=%s",
                _claim_authorization.canonical_claim,
                _claim_authorization.authorization_reason,
                _claim_authorization.evidence_status,
                _sanitize_id(identity.memory_key),
            )
            final_reply = _NO_TOOL_EVIDENCE_FALLBACK

        # ── שמירת זיכרון ─────────────────────────
        memory.add(ctx.memory_key, "user",      clean_msg)
        memory.add(ctx.memory_key, "assistant", final_reply)

        # Episodic Memory Phase 1 — one "outcome" event per completed turn.
        if _flag_enabled("FEATURE_EPISODIC_CAPTURE"):
            _capture_turn_outcome_episodic(identity, turn_evidence, tool_results_log)

        # Buffer recovery + cleanup:
        # 1. recover_blocked_lead_payload — צורך buffer ומעדכן ליד
        # 2. clear_buffer — finally, גם אם recovery נכשל
        #
        # סדר חשוב:
        #   capture_inbound_lead  ← buffer ריק (רץ לפני Agent)
        #   Agent                 ← נחסם, buffer מתמלא
        #   recover (כאן)         ← consume + patch
        #   clear (כאן)           ← finally
        try:
            if identity.role == Role.LEAD:
                from core.lead_buffer import recover_blocked_lead_payload, has_buffer
                if has_buffer():
                    # resolved_route_domain — מחושב למעלה (3.5), לא route.domain
                    # הגולמי (Enum) — אחרת memory_key ב-lead_buffer יקבל ערך שגוי.
                    recover_blocked_lead_payload(identity, domain=resolved_route_domain)
        except Exception as _rec_err:
            logger.debug(f"[LeadBuffer] recovery non-critical: {_rec_err}")
        finally:
            try:
                from core.lead_buffer import clear_buffer
                clear_buffer()
            except Exception:
                pass

        return final_reply

    except anthropic.APIStatusError as e:
        logger.error(f"[Agent] Anthropic {e.status_code}: {e.message}")
        _transient = e.status_code in (429, 529) or e.status_code >= 500
        if _transient and _flag_enabled("LLM_FALLBACK"):
            logger.warning(f"[Agent] Claude transient error {e.status_code} — OpenAI fallback for {_sanitize_id(chat_id)}")
            try:
                fallback = llm_fallback.call_openai_text(
                    source="run_agent.status_error",
                    messages=[{"role": "user", "content": clean_msg}],
                    system=ctx.system_prompt,
                    max_tokens=ctx.max_tokens,
                    execution_context=execution_context,
                )
                return sanitize_agent_response(fallback, [])
            except Exception as fe:
                logger.error(f"[Agent] OpenAI fallback failed: {fe}")
        if e.status_code == 413:
            return "❗ ההודעה ארוכה מדי. נסה לשלוח קצר יותר."
        return f"מצטערים, יש תקלה זמנית ({e.status_code}). ננסה שוב בקרוב."
    except anthropic.APITimeoutError:
        logger.error(f"[Agent] Timeout for {_sanitize_id(chat_id)}")
        if _flag_enabled("LLM_FALLBACK"):
            try:
                fallback = llm_fallback.call_openai_text(
                    source="run_agent.timeout",
                    messages=[{"role": "user", "content": clean_msg}],
                    system=ctx.system_prompt,
                    max_tokens=ctx.max_tokens,
                    execution_context=execution_context,
                )
                return sanitize_agent_response(fallback, [])
            except Exception as fe:
                logger.error(f"[Agent] OpenAI fallback also failed: {fe}")
        return "מצטערים, יש תקלה זמנית. ננסה שוב בקרוב."
    except Exception as e:
        logger.error(f"[Agent] error: {e}", exc_info=True)
        return "משהו השתבש. נסה שוב."


# ══════════════════════════════════════════════════
# Endpoints
# ══════════════════════════════════════════════════

# C90 — Structured File Capture: xlsx/csv detection (routing only, not a classifier)
_STRUCTURED_FILE_EXTENSIONS = (".xlsx", ".csv")
_STRUCTURED_FILE_MIME_TYPES = frozenset({
    "text/csv",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})


def _is_structured_file(filename: str, mime_type: str) -> bool:
    if mime_type in _STRUCTURED_FILE_MIME_TYPES:
        return True
    return filename.lower().endswith(_STRUCTURED_FILE_EXTENSIONS)


# Operational safety cap only — parse_structured_file_rows() itself never
# drops rows. If a file exceeds this, only the first N are dispatched and
# the reply explicitly says so (never a silent truncation).
_MAX_FILE_ROWS_PROCESSED = 200


def _process_structured_file_upload(
    identity, chat_id: str, channel: str, domain: str,
    file_bytes: bytes, filename: str,
) -> str:
    """
    מפרסר קובץ xlsx/csv לשורות (core/file_ingress_adapter.py) ומעביר כל
    שורה, אחת בכל פעם, דרך אותו handle_lead_candidate()/classify_ingress()
    שהודעת טקסט הייתה עוברת — ללא special-casing. כל שורה יוצרת AgentObservation
    + raw_ref משלה (BUG-065). כל Tier 1-3 דורש אישור פרטני ("כן"/"לא"),
    בדיוק כמו הודעת טקסט בודדת — אין "אישור קבוצתי" (BUG-058 עדיין פתוח,
    לא נבנה resolver ל-batch כאן).

    C94 Stage ב: כל שורה עוברת קודם דרך build_file_row_envelope() ל-
    IngressEnvelope (validate() נכשל/עוצר את השורה הזו בלבד, לא את כל
    הקובץ) — ואז דרך אותו classify_ingress()/handle_lead_candidate() בדיוק
    כמו היום (ללא שינוי ב-C89/C90 עצמם). EvidenceTrace נבנה כתוצר לוואי
    אחרי classify_ingress() חוזר. classify_ingress() עצמו עטוף כעת ב-
    try/except: חריגה בשורה בודדת (למשל קלט לא צפוי) נלכדת, מתועדת כ-
    classification_error על ה-trace, וממשיכה לשורה הבאה — לפני התיקון הזה
    חריגה כזו הייתה מפילה את כל שאר שורות הקובץ בשקט.
    """
    from core.file_ingress_adapter import build_file_row_envelope, parse_structured_file_rows, FileParseError
    from core.ingress_classifier import classify_ingress
    from core.ingress_envelope import EvidenceTrace, EnvelopeValidationError
    import core.lead_candidate_handler as lch

    try:
        rows = parse_structured_file_rows(file_bytes, filename)
    except FileParseError as exc:
        logger.warning(f"[C90] file parse failed for {filename}: {exc}")
        return f"❌ לא הצלחתי לקרוא את הקובץ *{filename}*: {exc}"

    if not rows:
        return f"📊 הקובץ *{filename}* לא הכיל שורות נתונים — לא בוצעה שום פעולה."

    truncated = len(rows) > _MAX_FILE_ROWS_PROCESSED
    rows_to_process = rows[:_MAX_FILE_ROWS_PROCESSED]

    tier_counts: dict[int, int] = {}
    pending_count = 0
    written_count = 0
    failed_count = 0

    for row_index, row_text in enumerate(rows_to_process, start=1):
        envelope = build_file_row_envelope(
            identity=identity, channel=channel, filename=filename,
            row_index=row_index, row_text=row_text,
        )
        try:
            envelope.validate()
            _log_ingress_envelope_accepted(envelope)
        except EnvelopeValidationError as exc:
            logger.error(f"[C94] invalid envelope for {filename} row {row_index}: {exc}")
            failed_count += 1
            continue

        trace = EvidenceTrace(envelope_id=envelope.envelope_id)
        try:
            ic = classify_ingress(envelope.normalized_text, source_type="file")
        except Exception as exc:
            # PII-safety: never log str(exc)/row text (may embed phone/name),
            # and never exc_info=True here either — a full traceback usually
            # embeds the same exception message/args in its last frame, which
            # would leak the same PII through the back door. Only safe,
            # structured metadata goes to the log; same discipline as the
            # Trace itself (classification_error = type(exc).__name__ only).
            logger.error(
                "[C94] classify_ingress error file_row envelope_id=%s row=%s error_type=%s",
                envelope.envelope_id, row_index, type(exc).__name__,
            )
            trace.record_classification(classification_error=type(exc).__name__)
            # Sanitized INFO counterpart to the debug row-trace lines below —
            # bounded metadata only (status is a fixed enum, raw_ref_present
            # is a bool), never raw_ref itself, never exception text. Exists
            # because logger.debug() never emits at this app's default INFO
            # level (logging.basicConfig above) — without this, a recorded
            # EvidenceTrace produces zero visible runtime evidence.
            logger.info(
                "[C94] trace_marker envelope_id=%s status=%s raw_ref_present=%s",
                envelope.envelope_id, trace.status, trace.raw_ref is not None,
            )
            failed_count += 1
            continue
        trace.record_classification(
            classification_result={"tier": ic.tier, "confidence": ic.confidence, "reason": ic.reason},
            raw_ref=ic.raw_ref,
        )
        logger.debug(
            f"[C94] row trace: envelope_id={envelope.envelope_id} tier={ic.tier} raw_ref={trace.raw_ref}"
        )
        logger.info(
            "[C94] trace_marker envelope_id=%s status=%s tier=%s raw_ref_present=%s",
            envelope.envelope_id, trace.status, ic.tier, trace.raw_ref is not None,
        )

        tier_counts[ic.tier] = tier_counts.get(ic.tier, 0) + 1
        try:
            reply = lch.handle_lead_candidate(identity, envelope.normalized_text, chat_id, channel, domain=domain, ic=ic)
        except Exception as exc:
            # Same PII-safety discipline as the classify_ingress except above —
            # no str(exc), no exc_info=True.
            logger.error(
                "[C90] row dispatch error envelope_id=%s row=%s error_type=%s",
                envelope.envelope_id, row_index, type(exc).__name__,
            )
            reply = None
        if reply is None:
            continue
        if reply.startswith("📋"):
            pending_count += 1
        elif reply.startswith("✅"):
            written_count += 1
        elif reply.startswith("❌"):
            failed_count += 1

    lines = [f"📊 עיבדתי את הקובץ *{filename}* — {len(rows_to_process)} שורות נתונים."]
    tier_summary = ", ".join(f"Tier {t}: {c}" for t, c in sorted(tier_counts.items()))
    lines.append(f"פילוח: {tier_summary}")
    if pending_count:
        lines.append(f"⏳ {pending_count} שורות ממתינות לאישור פרטני — ענה *כן*/*לא* לכל אחת בנפרד.")
    if written_count:
        lines.append(f"✅ {written_count} נכתבו (FEATURE_AUTO_CAPTURE פעיל).")
    if failed_count:
        lines.append(f"❌ {failed_count} שורות נכשלו בעיבוד (סיווג או כתיבה).")
    lines.append("לא בוצעה כתיבה אוטומטית קבוצתית — כל שורה דורשת אישור נפרד.")
    if truncated:
        lines.append(f"⚠️ הקובץ הכיל {len(rows)} שורות — עובדו רק {_MAX_FILE_ROWS_PROCESSED} הראשונות (מגבלת בטיחות תפעולית).")

    return "\n".join(lines)


# F16 — Media Layer: Telegram voice/photo/document intake
def _handle_telegram_media(message) -> None:
    chat_id = str(message.chat.id)
    user_id = str(message.from_user.id)
    owner_chat_id = (
        os.environ.get("OWNER_TELEGRAM_ID", "") or
        os.environ.get("ELIYAHU_CHAT_ID", "") or
        os.environ.get("DIGEST_CHAT_ID", "")
    )

    try:
        identity = resolve_identity("telegram", user_id)
    except Exception as e:
        logger.error(f"[Media] identity resolution failed: {e}")
        return
    domain = identity.domain_id

    # ── Decision Hub Stage 0.5 — File/Voice Precedence Routing ───────
    # SPEC_File_Precedence_Fix.md, Rule 9 (MODULE_RULES.md): an active
    # Decision Inbox context wins over the default Drive/Voice flow below.
    # Flag-gated + fully additive — zero behavior change when off/inactive.
    try:
        from feature_flags import is_enabled
        if is_enabled("FEATURE_DECISION_HUB"):
            from cmd_decision import decision_context_active, route_file_to_decision_inbox
            if decision_context_active(message):
                text = message.caption or getattr(message, "text", None) or ""
                file_bytes, filename, mime_type = b"", "", ""
                try:
                    if message.content_type == "voice":
                        file_info = bot.get_file(message.voice.file_id)
                        file_bytes = bot.download_file(file_info.file_path)
                        filename = f"{message.voice.file_id}.ogg"
                        mime_type = message.voice.mime_type or "audio/ogg"
                    elif message.content_type == "photo":
                        photo = message.photo[-1]
                        file_info = bot.get_file(photo.file_id)
                        file_bytes = bot.download_file(file_info.file_path)
                        filename = f"{photo.file_id}.jpg"
                        mime_type = "image/jpeg"
                    elif message.content_type == "document":
                        doc = message.document
                        file_info = bot.get_file(doc.file_id)
                        file_bytes = bot.download_file(file_info.file_path)
                        filename = doc.file_name or f"{doc.file_id}"
                        mime_type = doc.mime_type or "application/octet-stream"

                    route_file_to_decision_inbox(
                        bot, identity, chat_id,
                        text=text, file_bytes=file_bytes, filename=filename, mime_type=mime_type,
                    )
                except Exception as e:
                    logger.error(f"[DecisionHub] precedence routing failed: {e}", exc_info=True)
                    try:
                        bot.send_message(chat_id, "❌ שגיאה בשמירה ל-Decision Inbox")
                    except Exception:
                        pass
                return
    except Exception as e:
        logger.error(f"[DecisionHub] precedence gate error: {e}", exc_info=True)
        # fall through to default Drive/Voice handling — fail-safe, not fail-closed

    # ── C90 — Structured File Capture (xlsx/csv) ──────────────────────
    # File upload is an ingress SOURCE ADAPTER only — not a new capture
    # pipeline, not a new classifier, not a new write path. Each row is
    # parsed (core/file_ingress_adapter.py) and dispatched, one at a time,
    # through the EXACT SAME classify_ingress()/handle_lead_candidate()
    # pipeline text messages use — no special-casing, no bulk auto-approve
    # (every Tier 1-3 row still requires individual "כן" approval, same as
    # FEATURE_AUTO_CAPTURE=false already enforces for text today).
    # Internal senders only, matching LCH's own is_internal gate.
    if (
        message.content_type == "document"
        and getattr(identity, "is_internal", False)
        and _flag_enabled("FEATURE_STRUCTURED_FILE_CAPTURE")
    ):
        doc = message.document
        filename = doc.file_name or ""
        mime_type = doc.mime_type or ""
        if _is_structured_file(filename, mime_type):
            try:
                bot.send_chat_action(chat_id, "typing")
            except Exception:
                pass
            try:
                file_info = bot.get_file(doc.file_id)
                file_bytes = bot.download_file(file_info.file_path)
                reply = _process_structured_file_upload(
                    identity, chat_id, "telegram", domain, file_bytes, filename,
                )
                bot.send_message(chat_id, reply, parse_mode="Markdown")
            except Exception as e:
                logger.error(f"[Media] structured file capture error: {e}", exc_info=True)
                try:
                    bot.send_message(chat_id, "❌ שגיאה בעיבוד הקובץ")
                except Exception:
                    pass
            return

    if message.content_type == "voice":
        if not _flag_enabled("FEATURE_VOICE_NOTES"):
            try:
                bot.send_message(chat_id, "🎤 בקרוב — תמלול הודעות קוליות")
            except Exception:
                pass
            return
        try:
            from media_handler import handle_voice_note, _format_media_result, _classify_size, MediaResult, MediaError

            voice_size = message.voice.file_size or 0
            if _classify_size(voice_size) == "oversized":
                logger.info(f"[Media] oversized voice note ({voice_size} bytes) from user={_sanitize_id(user_id)} — skipping download")
                bot.send_message(chat_id, _format_media_result(MediaResult(
                    ok=False, file_size_tier="oversized",
                    error=MediaError("FILE_TOO_LARGE", "הקובץ גדול מ-50MB. הגודל המרבי הוא 50MB.", False),
                )))
                return

            try:
                bot.send_chat_action(chat_id, "typing")
            except Exception:
                pass

            file_info = bot.get_file(message.voice.file_id)
            audio_bytes = bot.download_file(file_info.file_path)
            result = handle_voice_note(
                audio_bytes=audio_bytes,
                mime_type=message.voice.mime_type or "audio/ogg",
                provider_media_id=message.voice.file_id,
                user_id=user_id,
                domain=domain,
                owner_chat_id=owner_chat_id,
            )
            bot.send_message(chat_id, _format_media_result(result))
        except Exception as e:
            logger.error(f"[Media] voice handling error: {e}", exc_info=True)
            try:
                bot.send_message(chat_id, "❌ שגיאה בעיבוד ההודעה הקולית")
            except Exception:
                pass
        return

    # photo / document
    if not _flag_enabled("FEATURE_MEDIA_UPLOAD"):
        try:
            bot.send_message(chat_id, "📎 בקרוב — שמירת קבצים ל-Drive")
        except Exception:
            pass
        return

    try:
        from media_handler import handle_file_upload, _format_media_result, _classify_size, MediaResult, MediaError

        if message.content_type == "photo":
            photo = message.photo[-1]
            file_id = photo.file_id
            filename = f"{file_id}.jpg"
            mime_type = "image/jpeg"
            file_type = "image"
            file_size = photo.file_size or 0
        else:
            doc = message.document
            file_id = doc.file_id
            filename = doc.file_name or f"{file_id}"
            mime_type = doc.mime_type or "application/octet-stream"
            file_type = "document"
            file_size = doc.file_size or 0

        if _classify_size(file_size) == "oversized":
            logger.info(f"[Media] oversized {file_type} ({file_size} bytes) from user={_sanitize_id(user_id)} — skipping download")
            bot.send_message(chat_id, _format_media_result(MediaResult(
                ok=False, file_size_tier="oversized",
                error=MediaError("FILE_TOO_LARGE", "הקובץ גדול מ-50MB. הגודל המרבי הוא 50MB.", False),
            )))
            return

        try:
            bot.send_chat_action(chat_id, "upload_document")
        except Exception:
            pass

        file_info = bot.get_file(file_id)
        file_bytes = bot.download_file(file_info.file_path)
        result = handle_file_upload(
            file_bytes=file_bytes,
            filename=filename,
            mime_type=mime_type,
            file_type=file_type,
            file_id=file_id,
            user_id=user_id,
            domain=domain,
        )
        if result.ok:
            try:
                from datetime import datetime, timezone
                from session_store import lead_sessions, FileUploadResult
                lead_sessions.set_last_file(
                    user_id,
                    FileUploadResult(
                        type="drive_file",
                        url=result.drive_url,
                        file_id=result.asset_id,
                        original_filename=filename,
                        timestamp=datetime.now(timezone.utc).isoformat(),
                        conversation_id=chat_id,
                    ),
                    domain=domain,
                    channel="telegram",
                )
            except Exception as e:
                logger.warning(f"[Media] set_last_file failed: {e}")
        bot.send_message(chat_id, _format_media_result(result))
    except Exception as e:
        logger.error(f"[Media] file handling error: {e}", exc_info=True)
        try:
            bot.send_message(chat_id, "❌ שגיאה בשמירת הקובץ")
        except Exception:
            pass


@app.route("/health", methods=["GET"])
def health():
    health_status = get_health_status(globals().get("_scheduler"), memory)
    return jsonify({"status": health_status["status"]}), 200


# ══════════════════════════════════════════════════
# BUG-PENDING-APPROVAL-B — global ingress context gate
#
# Single boundary, called once per inbound webhook event (Telegram +
# WhatsApp), after authentication + junk/idempotency/duplicate filtering +
# identity resolution, but before any callback/command/wizard/media/
# Decision Hub/Agent/early-return routing. Supersedes the earlier
# run_agent()-internal hook (PR #311) — that hook only ever saw events that
# already made it into the Agent message pipeline, missing every event
# handled by a separate code path (slash commands, wizard text/media
# capture, unrelated callbacks, general media, Decision Hub attachment
# references, WhatsApp media). This is the one place that sees all of them.
#
# Only a genuine attempt to resolve one of the identity's own live
# ActionGateway contracts (ActionGateway.is_own_resolution_event — confirm/
# cancel/disambiguation free text) is exempt. Everything else — including
# callbacks belonging to app.py's own separate _pending_approvals mechanism,
# which is not an ActionGateway resolution — marks live contracts
# interrupted. Duplicate/junk-filtered updates never reach this point at
# all (filtered earlier), so they cannot interrupt anything.
# ══════════════════════════════════════════════════

from dataclasses import dataclass as _dataclass


@_dataclass
class _IngressEvent:
    channel: str          # "telegram" | "whatsapp"
    kind: str             # "text" | "callback" | "media"
    text: str | None = None
    data: str | None = None  # raw callback_data, for kind="callback" only


def _apply_ingress_context_gate(
    identity, event: _IngressEvent, live_contracts: list | None = None,
) -> None:
    """See module note above. Fail-closed: if the primary mark cannot be
    recorded, an independent fallback path (find_live_contracts + the
    ledger's own update_status, not the same internal loop) forces the same
    result — a later bare confirm must never execute as though context
    integrity were known when it isn't.

    live_contracts: an already-fetched find_live_contracts() result for this
    identity, reused instead of querying again inside is_own_resolution_event.
    None (default, unchanged from before) means "fetch internally" — every
    caller that doesn't pass this keeps its exact original behavior. The
    three text-event webhook call sites pass this (see the Case C
    read-amplification fix — TURN_OWNERSHIP_EXTENSION.md); this makes it the
    SINGLE per-turn query, also threaded into run_agent() below.
    """
    if identity is None or not getattr(identity, "memory_key", None):
        # No action without identity (project-wide rule) — nothing pending
        # can be tied to an identity that never resolved in the first place.
        return
    user = identity.memory_key
    from core.action_gateway import action_gateway as _gw
    try:
        if event.kind == "text" and _gw.is_own_resolution_event(
            user, event.text or "", live=live_contracts,
        ):
            return  # genuine confirm/cancel/disambiguation — let normal routing resolve it
        # BUG-APPROVAL-CALLBACK-CONTEXT-INTERRUPT: an approve:/reject: button
        # press IS a genuine resolution event, exactly like a "מאשר"/"לא"
        # text confirm above — it is not some unrelated inbound message that
        # happened to arrive while a contract was pending. Marking
        # context_interrupted here previously forced an unnecessary
        # reconfirmation prompt on the very contract (or an unrelated
        # sibling) the button press was itself trying to resolve.
        #
        # DIAMOND REMEDIATION D1: "commercial_completion:" is the same class
        # of genuine, expected resolution event — a button reply to a live
        # local completion/enrichment prompt (see _completion_keyboard()'s
        # own docstring), not an unrelated inbound message arriving while a
        # DIFFERENT ActionGateway contract happens to be pending. Marking
        # context_interrupted for it previously forced an unnecessary
        # reconfirmation on an unrelated live contract (the direct mechanism
        # behind a reported "יש פעולה שממתינה לאישור..." loop) purely
        # because the ingress gate had no knowledge of this callback prefix.
        # Deliberately narrow — only these named prefixes are exempt, never
        # an arbitrary/unknown callback.
        if event.kind == "callback" and (event.data or "").startswith(
            (
                "approve:", "reject:", "lead_draft_approve:", "lead_draft_cancel:",
                _COMPLETION_CALLBACK_PREFIX,
            ),
        ):
            return
        _gw.mark_context_interrupted(user)
    except Exception:
        # Fail-closed, not fail-open: the primary mark couldn't be recorded,
        # so we cannot claim to know this contract's context is intact. The
        # incoming message still proceeds to normal routing below — only a
        # later bare confirm is affected — but the contract's integrity is
        # marked explicitly "unknown" (not silently left as "not interrupted"),
        # via an independently-written fallback method so a bug specific to
        # mark_context_interrupted() doesn't also break this path.
        logger.error(
            "[ActionGateway] ingress context gate primary mark failed for user=%s "
            "— marking context integrity unknown via independent fallback",
            user, exc_info=True,
        )
        try:
            _gw.mark_context_integrity_unknown(user)
        except Exception:
            logger.critical(
                "[ActionGateway] ingress context gate fallback ALSO failed for user=%s "
                "— pending contracts may be silently stale-approvable", user, exc_info=True,
            )


@app.route("/telegram", methods=["POST"])
def webhook_telegram():
    """H1 top-level handler — דק, מעביר ל-impl ומדווח שגיאות לא-מטופלות."""
    try:
        return _webhook_telegram_impl()
    except Exception as e:
        from core.error_reporter import report_error
        report_error(e, context="webhook_telegram")
        raise


def _webhook_telegram_impl():
    # BUG-SESSION-DUP-RAM: this covers every Telegram-only path reachable
    # from here — callback-query dispatch below AND bot.process_new_updates()
    # (cmd_decision.py's registered @bot.message_handler handlers included) —
    # not just run_agent(), which also re-stamps "telegram" once it's reached.
    try:
        from session_store import set_request_channel
        set_request_channel("telegram")
    except ImportError:
        pass
    if request.headers.get("content-type") != "application/json":
        abort(403)
    if not WEBHOOK_SECRET:
        logger.error("[Webhook] TELEGRAM_WEBHOOK_SECRET not set — rejecting (fail-closed)")
        logger.error("[Webhook] WEBHOOK_SECRET not set — rejecting request (fail-closed)")
        abort(403)
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token", "") != WEBHOOK_SECRET:
        logger.warning(f"[Webhook] bad secret from {request.remote_addr}")
        abort(403)
    update = telebot.types.Update.de_json(request.get_data().decode("utf-8"))

    if update.callback_query:
        call = update.callback_query
        data = call.data or ""
        # BUG-PENDING-APPROVAL-B: no junk/idempotency filter exists for
        # callbacks today — gate right after identity resolution. A
        # non-approval callback still always interrupts (BUG-APPROVAL-
        # CALLBACK-CONTEXT-INTERRUPT: approve:/reject: itself is exempted
        # inside _apply_ingress_context_gate, same principle as the text
        # confirm/cancel exemption above it — it IS the resolution event,
        # not an unrelated message that happened to arrive).
        try:
            _cb_identity = resolve_identity("telegram", str(call.from_user.id))
            _apply_ingress_context_gate(
                _cb_identity, _IngressEvent(channel="telegram", kind="callback", data=data),
            )
        except Exception as e:
            logger.error(f"[ActionGateway] ingress gate (callback) failed: {e}", exc_info=True)
        try:
            if data.startswith(("approve:", "reject:")):
                _handle_approval_callback(call)
            elif data.startswith(("lead_draft_approve:", "lead_draft_cancel:")):
                _handle_lead_draft_callback(call)
            elif data.startswith("commercial_completion:"):
                answer = data.split(":", 1)[1]
                # DIAMOND REMEDIATION D2 (C8 — callback session identity):
                # the session key used to store/read deal_enrichment_offer/
                # commercial_completion state must be the SENDER
                # (call.from_user.id) — the exact same identity the text
                # ingress path uses (sender_user_id, see the webhook
                # message handler below). Previously this passed
                # call.message.chat.id instead: identical to sender in a
                # private chat, but the shared GROUP chat id in a group —
                # so a session a user started by typing text (keyed by
                # their own user id) was unreachable by that same user's
                # own button click, and two different users clicking
                # buttons in the same group would collide on one shared
                # session slot. Also matches _handle_approval_callback_impl's
                # own approver_chat_id, which already correctly uses
                # cq.from_user.id, not cq.message.chat.id (D1's approve:/
                # reject: path was never affected by this).
                # Reply DELIVERY still targets call.message.chat.id below,
                # unchanged — session identity and reply destination are
                # independent concerns.
                #
                # DIAMOND REMEDIATION D2 (C6 — callback dedup): a
                # redelivered callback_query (Telegram retry) or a fast
                # double-tap must never double-advance this session or
                # double-queue an approval. Reuses the SAME idempotency
                # store already trusted for the text ingress path
                # (guards/idempotency.py) rather than inventing a second
                # dedup subsystem — keyed off call.id, Telegram's own
                # unique-per-delivery identifier for this callback event.
                _cc_sender_id = str(call.from_user.id)
                if idempotency.is_duplicate(
                    "telegram", _cc_sender_id, f"commercial_completion_cb:{call.id}",
                ):
                    bot.answer_callback_query(call.id, "♻️ הבקשה הזו כבר טופלה.")
                else:
                    callback_meta = {}
                    callback_response = run_agent(
                        answer, _cc_sender_id, channel="telegram",
                        _out_meta=callback_meta,
                    )
                    if callback_response:
                        callback_kwargs = {}
                        callback_choices = callback_meta.get("commercial_completion_choices")
                        if callback_choices:
                            callback_kwargs["reply_markup"] = _completion_keyboard(
                                callback_choices,
                                callback_meta.get("commercial_completion_choice_tokens"),
                            )
                        _send_with_keyboard_fallback(
                            str(call.message.chat.id), callback_response, **callback_kwargs,
                        )
                    bot.answer_callback_query(call.id)
            else:
                # העבר ל-pyTeleBot handlers (upd_domain:, upd_type:, weekly summary וכו')
                bot.process_new_updates([update])
        except Exception as e:
            logger.error(f"[Telegram] callback error: {e}", exc_info=True)
        return "", 200

    if update.message and update.message.text:
        reply_chat_id  = str(update.message.chat.id)       # לאן לשלוח (group או private)
        sender_user_id = str(update.message.from_user.id)  # מי שלח (תמיד USER_ID)
        text           = update.message.text

        # ── junk/idempotency/duplicate filtering FIRST — moved ahead of
        # command/wizard dispatch so a duplicate slash-command or wizard
        # reply is discarded before it can reach the context gate at all
        # (BUG-PENDING-APPROVAL-B: duplicates must never interrupt anything).
        #
        # BUG-PENDING-APPROVAL-B follow-up: the dedup key must be the
        # provider's own event identity (update_id + message_id, chat-scoped
        # via sender_user_id), never the message text. Two DISTINCT Telegram
        # messages can legitimately carry identical text — e.g. the
        # reconfirmation flow's second "כן" after context_interrupted —
        # and keying on text falsely treated the second one as a duplicate
        # of the first, creating a dead end with no way to ever complete
        # the reconfirmation.
        _dedup_event_id = f"{update.update_id}:{update.message.message_id}"
        if idempotency.is_duplicate("telegram", sender_user_id, _dedup_event_id):
            try:
                bot.send_message(
                    reply_chat_id,
                    "♻️ ההודעה הזו כבר טופלה.\n"
                    "אם זו בקשה חדשה — נסח אותה אחרת."
                )
            except Exception as e:
                logger.debug(f"[Idempotency] notify failed: {e}")
            return "", 200

        # ── identity resolution + ingress context gate — before ANY
        # command/wizard/media/Decision Hub/Agent routing below.
        identity_for_gate = resolve_identity("telegram", sender_user_id)
        # Case C read-amplification fix (TURN_OWNERSHIP_EXTENSION.md): fetch
        # this identity's live contracts ONCE here — the single per-turn
        # source — and thread it into both the ingress gate (replacing its
        # own internal query) and run_agent() below (replacing its own
        # internal query at "1.65"), instead of three independent reads for
        # one incoming message. On failure, stays None: both downstream
        # callers already fall back to fetching internally on their own
        # (identical to this fetch never having existed), preserving the
        # ingress gate's original fail-open behavior — this new fetch must
        # not become a fail-closed point that wasn't one before.
        _live_contracts_for_turn = None
        try:
            from core.action_gateway import action_gateway as _gw_ingress
            _live_contracts_for_turn = _gw_ingress.find_live_contracts(identity_for_gate.memory_key)
        except Exception:
            logger.debug("[TurnEnvelope] turn-start live-contracts prefetch failed", exc_info=True)
        _apply_ingress_context_gate(
            identity_for_gate, _IngressEvent(channel="telegram", kind="text", text=text),
            live_contracts=_live_contracts_for_turn,
        )

        # Slash commands → registered @bot.message_handler(commands=[...]) handlers.
        # They authenticate via resolve_identity internally; we don't go through run_agent.
        if text.startswith("/"):
            try:
                bot.process_new_updates([update])
            except Exception as e:
                logger.error(f"[Command] dispatch error: {e} | cmd={text.split()[0]!r}", exc_info=True)
                from core.error_reporter import report_error
                report_error(e, context="command_dispatch")
            return "", 200

        # C20 — free text mid-/update never reaches capture_text (registered
        # via @bot.message_handler) because bot.process_new_updates() is only
        # called for slash commands above. Dispatch it ourselves so the
        # pending wizard claims its own text instead of falling through to
        # idempotency/run_agent. Fail-open: any error here just continues
        # to the normal flow below, it never blocks the message.
        try:
            from cmd_update import has_pending_text_capture
            if has_pending_text_capture(sender_user_id):
                bot.process_new_updates([update])
                return "", 200
        except Exception as e:
            logger.error(f"[/update] text capture routing failed: {e}", exc_info=True)

        # F23 — same reasoning as the cmd_update check above: a pending
        # /marketing_new MarketingCaptureState must claim the user's next
        # text itself, or it silently falls through to idempotency/run_agent
        # and the wizard is orphaned until its TTL expires.
        try:
            from cmd_marketing import has_pending_capture
            if has_pending_capture(sender_user_id):
                bot.process_new_updates([update])
                return "", 200
        except Exception as e:
            logger.error(f"[F23] text capture routing failed: {e}", exc_info=True)

        # Private Financial Control Center — an open FCC draft claims the owner's next text itself
        # (the SAME server-side draft the TMA shows), so answers and "אשר/ערוך/בטל" are never
        # re-interpreted by the model. Flag + canary gated inside; fail-open on any error.
        try:
            from core.financial_control import chat as _fcc_chat

            def _fcc_queue(_tool, _inputs):
                _out = _queue_approval_detailed(
                    _tool, _inputs, sender_user_id, "telegram", text, trusted_source="fcc_draft_confirmed",
                )
                return {**_out, "ok": bool(_out.get("created_this_turn") and _out.get("contract_id"))}

            _fcc_text, _fcc_out = _fcc_chat.maybe_handle(identity_for_gate, text, queue=_fcc_queue)
            if _fcc_text is not None or _fcc_out is not None:
                _fcc_reply = _fcc_text if _fcc_text is not None else _finalize_deterministic_queue_outcome(
                    _fcc_out, sender_user_id, None, "FCC", "לא הצלחתי להעביר את הפעולה לאישור.",
                )
                if _fcc_reply:
                    _send_with_keyboard_fallback(reply_chat_id, _fcc_reply)
                return "", 200
        except Exception as e:
            logger.error(f"[FCC] chat draft routing failed: {e}", exc_info=True)

        # ── Decision Hub Stage 0.6 — "זה הנספח" attachment reference ──
        # SPEC_File_Context_Reference.md, Rule 10: max one linking question.
        # Telegram-specific (inline keyboards) — handled here, not in the
        # channel-agnostic run_agent. Flag-gated + additive.
        if _flag_enabled("FEATURE_DECISION_HUB"):
            try:
                from cmd_decision import is_attachment_reference, handle_attachment_reference
                if is_attachment_reference(text):
                    if handle_attachment_reference(bot, identity_for_gate, reply_chat_id, text):
                        return "", 200
            except Exception as e:
                logger.error(f"[DecisionHub] attachment reference handling failed: {e}", exc_info=True)

        # ── Thinking Indicator ────────────────────────────────────
        thinking_msg_id = None
        try:
            thinking_msg    = bot.send_message(reply_chat_id, "⏳")
            thinking_msg_id = thinking_msg.message_id
        except Exception:
            pass

        # typing thread כגיבוי (למקרה ש-⏳ לא נשלח)
        typing_stop   = threading.Event()
        typing_thread = threading.Thread(
            target=_typing_indicator,
            args=(reply_chat_id, "telegram", typing_stop),
            daemon=True,
        )
        typing_thread.start()

        _reply_meta = {}
        try:
            reply = run_agent(
                text, sender_user_id, channel="telegram", raw_event_id=str(update.update_id),
                _out_meta=_reply_meta,
                _live_contracts_snapshot=_live_contracts_for_turn,
            )
        except Exception as e:
            from core.error_reporter import report_error
            report_error(e, context="run_agent (telegram)")
            reply = "⚠️ קרתה שגיאה בעיבוד ההודעה. נסה שוב בעוד רגע."
        finally:
            typing_stop.set()
            typing_thread.join(timeout=1.0)
            if thinking_msg_id:
                try:
                    bot.delete_message(reply_chat_id, thinking_msg_id)
                except Exception:
                    pass

        # BUG-SS-FALLBACK-CONTRADICTION: sanitize_agent_response() can return
        # "" to deliberately suppress a redundant/contradictory reply (e.g.
        # after a pending-approval message was already sent this turn) —
        # an empty reply must never be sent as a blank Telegram message.
        if reply:
            try:
                _business_tool_reply = _reply_meta.get("source_module") == "business_tool_registry"
                _send_kwargs = (
                    {"parse_mode": "Markdown", "disable_web_page_preview": True}
                    if _business_tool_reply else {}
                )
                _draft_token = _reply_meta.get("lead_draft_callback_token")
                if _draft_token:
                    _send_kwargs["reply_markup"] = _lead_draft_keyboard(_draft_token)
                _completion_choices = _reply_meta.get("commercial_completion_choices")
                if _completion_choices:
                    _send_kwargs["reply_markup"] = _completion_keyboard(
                        _completion_choices,
                        _reply_meta.get("commercial_completion_choice_tokens"),
                    )
                _send_with_keyboard_fallback(reply_chat_id, reply, **_send_kwargs)
            except Exception as e:
                logger.error(f"[Telegram] send error: {e}")
        return "", 200

    # F16 — Media Layer: voice notes / photo / document uploads
    if update.message and update.message.content_type in ("voice", "photo", "document"):
        # BUG-PENDING-APPROVAL-B: no junk/idempotency filter exists for
        # media today — gate right after identity resolution, before any
        # wizard-file-capture or generic media routing below.
        try:
            _media_identity_gate = resolve_identity("telegram", str(update.message.from_user.id))
            _apply_ingress_context_gate(
                _media_identity_gate, _IngressEvent(channel="telegram", kind="media"),
            )
        except Exception as e:
            logger.error(f"[ActionGateway] ingress gate (media) failed: {e}", exc_info=True)

        # C20 — an /update session waiting on its free-text step must claim
        # the next photo/document itself; otherwise it silently falls
        # through to the generic Drive-upload flow below and the pending
        # state is orphaned until its TTL expires (see cmd_update.py).
        if update.message.content_type in ("photo", "document"):
            try:
                from cmd_update import has_pending_file_capture, capture_photo_or_document
                if has_pending_file_capture(str(update.message.from_user.id)):
                    capture_photo_or_document(bot, update.message, resolve_identity)
                    return "", 200
            except Exception as e:
                logger.error(f"[/update] file capture routing failed: {e}", exc_info=True)
        _handle_telegram_media(update.message)
        return "", 200

    return "", 200


@app.route("/whatsapp", methods=["POST"])
def webhook_whatsapp():
    """H2 top-level handler — דק, מעביר ל-impl ומדווח שגיאות לא-מטופלות."""
    try:
        return _webhook_whatsapp_impl()
    except Exception as e:
        from core.error_reporter import report_error
        report_error(e, context="webhook_whatsapp")
        raise


def _webhook_whatsapp_impl():
    # BUG-SESSION-DUP-RAM: covers furniture_lead_funnel.py + run_agent()
    # below — see session_store.set_request_channel()'s docstring.
    try:
        from session_store import set_request_channel
        set_request_channel("whatsapp")
    except ImportError:
        pass
    if not _validate_twilio_signature():
        return Response("Forbidden", status=403)

    incoming  = request.values.get("Body", "").strip()
    sender_raw = request.values.get("From", "whatsapp:unknown")
    sender     = sender_raw.removeprefix("whatsapp:")   # "+972XXXXXXXXX"
    to_number  = request.values.get("To",   "whatsapp:unknown")
    msg_sid   = request.values.get("MessageSid", "")

    if _is_junk_inbound_text(incoming):
        logger.info("[WhatsApp] junk inbound ignored before LLM")
        return _empty_twiml()

    # domain לפי מספר היעד — Layer 1 של domain_router
    domain_from_channel = _channel_domain(to_number)

    dedup_key = msg_sid if msg_sid else incoming
    if idempotency.is_duplicate("whatsapp", sender, dedup_key):
        return _empty_twiml()

    # BUG-PENDING-APPROVAL-B: identity resolution + ingress context gate —
    # after junk/idempotency filtering above, before media/furniture-funnel/
    # Agent routing below. WhatsApp text ("כן"/"לא"/etc.) still reaches
    # run_agent() unconditionally further down, so kind="text" here lets
    # is_own_resolution_event exempt a genuine resolution the same way.
    # Case C read-amplification fix (TURN_OWNERSHIP_EXTENSION.md): fetch
    # once, thread into both the ingress gate and run_agent() below — see
    # the Telegram handler's identical comment for the full rationale.
    _live_contracts_for_turn = None
    _wa_identity_gate = None
    try:
        _wa_identity_gate = resolve_identity("whatsapp", sender)
        try:
            from core.action_gateway import action_gateway as _gw_ingress_wa
            _live_contracts_for_turn = _gw_ingress_wa.find_live_contracts(_wa_identity_gate.memory_key)
        except Exception:
            logger.debug("[TurnEnvelope] turn-start live-contracts prefetch failed (whatsapp)", exc_info=True)
        _apply_ingress_context_gate(
            _wa_identity_gate,
            _IngressEvent(channel="whatsapp", kind="text", text=incoming),
            live_contracts=_live_contracts_for_turn,
        )
    except Exception as e:
        logger.error(f"[ActionGateway] ingress gate (whatsapp) failed: {e}", exc_info=True)

    # ── BUG-071 FIX: WhatsApp Media Support ─────────────────────────────
    # Extract and process media (voice/file) from Twilio webhook.
    # Per F13 architecture: metadata extraction + byte download from signed URL,
    # routed through unified media_handler pipeline (same as Telegram C90).
    media_processing = None
    media_meta = None
    media_present = request.values.get("NumMedia", "0") not in ("", "0")
    try:
        from whatsapp_media_adapter import (
            extract_whatsapp_media, download_whatsapp_media, infer_file_type, infer_filename
        )
        from media_handler import (
            handle_voice_note, handle_file_upload, MediaError, MediaResult,
            media_processing_status,
        )

        media_meta = extract_whatsapp_media(request.values.to_dict())
        if media_meta:
            try:
                _media_identity = resolve_identity("whatsapp", sender)
                owner_chat_id = os.environ.get("OWNER_TELEGRAM_ID", "") or \
                                os.environ.get("ELIYAHU_CHAT_ID", "") or \
                                os.environ.get("DIGEST_CHAT_ID", "")

                file_bytes = download_whatsapp_media(media_meta["media_url"])
                if file_bytes:
                    mime_type = media_meta["mime_type"]
                    file_type = infer_file_type(mime_type)
                    filename = infer_filename(media_meta["media_url"], mime_type, media_meta["file_id"])

                    if file_type == "audio":
                        # Voice note → transcription pipeline
                        result = handle_voice_note(
                            file_bytes, mime_type, media_meta["file_id"],
                            sender, domain_from_channel, owner_chat_id, source="whatsapp"
                        )
                    else:
                        # File/image/video → Drive upload + Media Files record
                        result = handle_file_upload(
                            file_bytes, filename, mime_type, file_type,
                            media_meta["file_id"], sender, domain_from_channel,
                            source="whatsapp", linked_lead_id=""
                        )
                    media_processing = media_processing_status(result)
                else:
                    media_processing = media_processing_status(
                        MediaResult(
                            ok=False,
                            error=MediaError("MEDIA_DOWNLOAD_FAILED", "media download returned no bytes", True),
                        )
                    )
            except Exception as e:
                media_processing = media_processing_status(
                    MediaResult(
                        ok=False,
                        error=MediaError(type(e).__name__, "media handler failed", True),
                    )
                )
                logger.warning("[WhatsApp] media handler error error_type=%s", type(e).__name__)
        elif request.values.get("NumMedia", "0") not in ("", "0"):
            media_processing = media_processing_status(
                MediaResult(
                    ok=False,
                    error=MediaError("MEDIA_METADATA_INVALID", "media metadata unavailable", False),
                )
            )
    except ImportError:
        if media_present:
            from media_handler import MediaError, MediaResult, media_processing_status
            media_processing = media_processing_status(
                MediaResult(
                    ok=False,
                    error=MediaError("MEDIA_ADAPTER_UNAVAILABLE", "media adapter unavailable", True),
                )
            )
        logger.debug("[WhatsApp] media adapter not available, skipping media handling")
    except Exception as e:
        if media_present:
            media_processing = media_processing_status(
                MediaResult(
                    ok=False,
                    error=MediaError(type(e).__name__, "media extraction failed", True),
                )
            )
        logger.warning("[WhatsApp] media extraction error error_type=%s", type(e).__name__)

    if media_processing is not None:
        _log_whatsapp_media_status("Twilio", media_meta.get("file_id", "") if media_meta else "", media_processing)

    if _inject_utm and _flag_enabled("AD_ATTRIBUTION"):
        try:
            # תיקון: memory_key קנוני — boss_hq:+972... (כמו ש-identity.memory_key
            # מחזיר), לא whatsapp:+972... — אחרת _inject_utm מחפש/כותב ב-Airtable
            # עם key שלעולם לא תואם את הרשומה האמיתית שנוצרת ע"י lead_capture,
            # וגורם לחיפוש כפול (whatsapp:... נכשל, אח"כ boss_hq:... מצליח).
            _early_identity = resolve_identity("whatsapp", sender)
            _inject_utm(
                memory_key   = _early_identity.memory_key,
                request_args = request.values.to_dict(),
                channel      = "whatsapp",
                identity     = _early_identity,
            )
        except Exception as _utm_err:
            # BUG-057 FIX: היה logger.debug — הסתיר כשל שקט בכל הודעה
            # נכנסת (utm_source/medium/campaign/platform לא קיימים ב-schema_cache.json)
            logger.warning(f"[UTM] whatsapp inject failed: {_utm_err}")

    _skip_legacy_lead_capture = False
    if (
        _flag_enabled("WHATSAPP_CANONICAL_LEAD_WRITE")
        and domain_from_channel != "furniture_import"
    ):
        _skip_legacy_lead_capture = True
        try:
            if _wa_identity_gate is None:
                raise RuntimeError("whatsapp identity resolution unavailable")
            from core.whatsapp_lead_cutover import create_whatsapp_inbound_lead
            _canonical_result = create_whatsapp_inbound_lead(
                _wa_identity_gate,
                incoming,
                to_number,
                domain_from_channel,
            )
            if _canonical_result.ok:
                logger.info(
                    "[WhatsAppCanonicalLead] action=%s record_id=%s owner_user_id=%s",
                    _canonical_result.action,
                    _canonical_result.record_id,
                    _canonical_result.owner_user_id,
                )
            else:
                logger.error(
                    "[WhatsAppCanonicalLead] blocked action=%s reason=%s",
                    _canonical_result.action,
                    _canonical_result.reason,
                )
        except Exception as _canonical_error:
            logger.error(
                "[WhatsAppCanonicalLead] failed error_type=%s",
                type(_canonical_error).__name__,
            )

    # furniture funnel pre-agent intercept — only when domain == "furniture_import"
    # if FURNITURE_TWILIO_WHATSAPP_NUMBER is unset, get_domain() returns "general" → skipped
    try:
        from furniture_lead_funnel import handle_furniture_lead_message
        funnel_reply = handle_furniture_lead_message(
            sender, incoming, domain_from_channel, destination=to_number,
        )
        if funnel_reply:
            gated_reply = _gateway_whatsapp_reply(sender, funnel_reply, domain_from_channel, msg_sid or sender)
            resp = MessagingResponse()
            if gated_reply is not None:
                resp.message(gated_reply)
            return Response(str(resp), mimetype="application/xml")
    except Exception as e:
        logger.warning("[FurnitureFunnel] fallback to agent: %s", e)

    _resolved = {}
    _run_meta = {}
    agent_reply = run_agent(
        incoming, sender,
        channel             = "whatsapp",
        domain_from_channel = domain_from_channel,
        _resolved_domain    = _resolved,
        _out_meta           = _run_meta,
        raw_event_id        = msg_sid,
        _live_contracts_snapshot = _live_contracts_for_turn,
        _skip_legacy_lead_capture = _skip_legacy_lead_capture,
    )
    # תיקון: COG מקבל את הדומיין הסופי (אחרי Router), לא domain_from_channel
    # הישן שנקבע לפני שה-Router רץ — אחרת domain=general נרשם ב-COG גם
    # כששה-Router/Context זיהו דומיין אחר (למשל real_estate).
    final_domain = _resolved.get("domain") or domain_from_channel
    # BUG-SB-01: propagate source_module from gateway replies to avoid Single Speaker false-block
    _reply_source = _run_meta.get("source_module", "app.webhook_whatsapp")
    gated_reply = _gateway_whatsapp_reply(sender, agent_reply, final_domain, msg_sid or sender,
                                          source_module=_reply_source)
    resp = MessagingResponse()
    # BUG-SS-FALLBACK-CONTRADICTION: agent_reply (and therefore gated_reply)
    # can be "" — a deliberate suppression signal from
    # sanitize_agent_response(), not just "no reply computed" (None). Treat
    # both as "send nothing" rather than sending a blank WhatsApp message.
    if gated_reply:
        resp.message(gated_reply)
    return Response(str(resp), mimetype="application/xml")


# ════════════════════════════════════════════════════════════════
# F05a — Meta WhatsApp Cloud API (Phase 1 — inbound only)
# ════════════════════════════════════════════════════════════════

@app.route("/webhooks/meta/whatsapp", methods=["GET", "POST"])
def webhook_meta_whatsapp():
    if request.method == "GET":
        mode      = request.args.get("hub.mode")
        token     = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge", "")
        expected_token = os.environ.get("META_VERIFY_TOKEN", "")
        if mode == "subscribe" and expected_token and token == expected_token:
            return challenge, 200
        logger.warning("[Meta WhatsApp] אימות GET נכשל")
        return "Forbidden", 403

    # ── POST ──────────────────────────────────────────────────────
    # BUG-SESSION-DUP-RAM — see session_store.set_request_channel()'s docstring.
    try:
        from session_store import set_request_channel
        set_request_channel("whatsapp")
    except ImportError:
        pass
    if _flag_enabled("EMERGENCY_STOP_WHATSAPP"):
        logger.warning("[Meta WhatsApp] EMERGENCY_STOP_WHATSAPP פעיל — מתעלם")
        return jsonify({"status": "stopped"}), 200

    if not _validate_meta_signature():
        return Response("Forbidden", status=403)

    payload    = request.get_json(silent=True) or {}
    normalized = _normalize_meta_payload(payload)
    if normalized is None:
        return jsonify({"status": "ignored"}), 200

    incoming      = normalized["text"]
    sender        = normalized["from"]
    to_number     = normalized["to"]
    msg_id        = normalized["msg_id"]

    if _is_junk_inbound_text(incoming):
        logger.info("[Meta WhatsApp] junk inbound — מתעלם לפני LLM")
        return jsonify({"status": "ignored"}), 200

    if idempotency.is_duplicate("whatsapp_meta", sender, msg_id):
        return jsonify({"status": "duplicate"}), 200

    # BUG-PENDING-APPROVAL-B: identity resolution + ingress context gate —
    # after junk/idempotency filtering above, before media/outbound-stub/
    # Agent routing below.
    # Case C read-amplification fix (TURN_OWNERSHIP_EXTENSION.md): fetch
    # once, thread into both the ingress gate and run_agent() below — see
    # the Telegram handler's identical comment for the full rationale.
    _live_contracts_for_turn = None
    try:
        _meta_identity_gate = resolve_identity("whatsapp", sender)
        try:
            from core.action_gateway import action_gateway as _gw_ingress_meta
            _live_contracts_for_turn = _gw_ingress_meta.find_live_contracts(_meta_identity_gate.memory_key)
        except Exception:
            logger.debug("[TurnEnvelope] turn-start live-contracts prefetch failed (meta whatsapp)", exc_info=True)
        _apply_ingress_context_gate(
            _meta_identity_gate,
            _IngressEvent(channel="whatsapp", kind="text", text=incoming),
            live_contracts=_live_contracts_for_turn,
        )
    except Exception as e:
        logger.error(f"[ActionGateway] ingress gate (meta whatsapp) failed: {e}", exc_info=True)

    domain_from_channel = _channel_domain(to_number)

    # ── BUG-071 FIX: Meta WhatsApp Media Support ───────────────────────────
    # Extract media (image/video/audio/document), fetch download URL from Meta API,
    # and route through unified media_handler pipeline.
    media_processing = None
    try:
        media_meta = normalized.get("media")
        media_error = normalized.get("media_error")
        if media_error:
            from media_handler import MediaError, MediaResult, media_processing_status
            media_processing = media_processing_status(
                MediaResult(
                    ok=False,
                    error=MediaError(
                        media_error.get("error_code", "MEDIA_METADATA_INVALID"),
                        "media metadata unavailable",
                        bool(media_error.get("retryable", False)),
                    ),
                )
            )
        elif media_meta:
            try:
                from meta_whatsapp_media_adapter import (
                    get_meta_media_download_url, infer_mime_type_from_meta_type
                )
                from media_handler import (
                    handle_voice_note, handle_file_upload, MediaError, MediaResult,
                    media_processing_status,
                )

                # Fetch download URL from Meta API
                access_token = os.environ.get("META_BUSINESS_TOKEN", "")
                if not access_token:
                    logger.warning("[Meta WhatsApp] no META_BUSINESS_TOKEN — skipping media download")
                    media_processing = media_processing_status(
                        MediaResult(
                            ok=False,
                            error=MediaError("META_BUSINESS_TOKEN_MISSING", "media download not attempted", True),
                        )
                    )
                else:
                    media_url = get_meta_media_download_url(media_meta["media_id"], access_token)
                    if media_url:
                        # Download bytes from Meta-signed URL
                        try:
                            import requests
                            resp = requests.get(media_url, timeout=30)
                            resp.raise_for_status()

                            file_bytes = resp.content
                            if len(file_bytes) > 50 * 1024 * 1024:  # 50MB limit
                                logger.warning("[Meta WhatsApp] media too large: %d bytes", len(file_bytes))
                                media_processing = media_processing_status(
                                    MediaResult(
                                        ok=False,
                                        error=MediaError("FILE_TOO_LARGE", "media exceeds size limit", False),
                                    )
                                )
                            else:
                                _media_identity = resolve_identity("whatsapp", sender)
                                owner_chat_id = os.environ.get("OWNER_TELEGRAM_ID", "") or \
                                                os.environ.get("ELIYAHU_CHAT_ID", "") or \
                                                os.environ.get("DIGEST_CHAT_ID", "")

                                mime_type = infer_mime_type_from_meta_type(
                                    media_meta["media_type"], media_meta.get("filename", "")
                                )
                                filename = media_meta.get("filename") or f"meta_{media_meta['message_id']}"

                                if media_meta["media_type"] == "audio":
                                    result = handle_voice_note(
                                        file_bytes, mime_type, media_meta["message_id"],
                                        sender, domain_from_channel, owner_chat_id, source="whatsapp_meta"
                                    )
                                else:
                                    result = handle_file_upload(
                                        file_bytes, filename, mime_type, media_meta["media_type"],
                                        media_meta["media_id"], sender, domain_from_channel,
                                        source="whatsapp_meta", linked_lead_id=""
                                    )
                                media_processing = media_processing_status(result)
                        except Exception as e:
                            media_processing = media_processing_status(
                                MediaResult(
                                    ok=False,
                                    error=MediaError(type(e).__name__, "media download or processing failed", True),
                                )
                            )
                            logger.warning("[Meta WhatsApp] media download/process failed error_type=%s", type(e).__name__)
                    else:
                        media_processing = media_processing_status(
                            MediaResult(
                                ok=False,
                                error=MediaError("MEDIA_URL_UNAVAILABLE", "media URL unavailable", True),
                            )
                        )
            except ImportError:
                if media_meta:
                    from media_handler import MediaError, MediaResult, media_processing_status
                    media_processing = media_processing_status(
                        MediaResult(
                            ok=False,
                            error=MediaError("MEDIA_ADAPTER_UNAVAILABLE", "media adapter unavailable", True),
                        )
                    )
                logger.debug("[Meta WhatsApp] media adapter not available")
            except Exception as e:
                logger.warning("[Meta WhatsApp] media handler error error_type=%s", type(e).__name__)
                media_processing = media_processing_status(
                    MediaResult(
                        ok=False,
                        error=MediaError(type(e).__name__, "media handler failed", True),
                    )
                )
    except Exception as e:
        logger.warning("[Meta WhatsApp] media extraction error error_type=%s", type(e).__name__)

    if media_processing is not None:
        _log_whatsapp_media_status(
            "Meta", normalized.get("msg_id", ""), media_processing,
        )

    if not _flag_enabled("META_OUTBOUND_ENABLED"):
        logger.info(
            "[Meta WhatsApp] inbound received — outbound stub, skipping run_agent. "
            "META_OUTBOUND_ENABLED only enables reply computation; outbound delivery requires a real Meta adapter and is not implemented."
        )
        response = {"status": "received_no_outbound"}
        if media_processing is not None:
            response["media_processing"] = media_processing.as_dict()
        return jsonify(response), 200

    reply = run_agent(
        incoming, sender,
        channel             = "whatsapp",
        domain_from_channel = domain_from_channel,
        _live_contracts_snapshot = _live_contracts_for_turn,
    )

    # Outbound — stub כנה: מחשב תשובה, לא שולח (Phase 1)
    logger.info(
        "[Meta WhatsApp] תשובה נוצרה (stub — לא נשלחה): result_type=%s reply_length=%d",
        type(reply).__name__,
        len(reply or ""),
    )
    response = {"status": "received"}
    if media_processing is not None:
        response["media_processing"] = media_processing.as_dict()
    return jsonify(response), 200


WORKER_SECRET = os.environ.get("WORKER_SECRET", "")

@app.route("/worker/trigger", methods=["POST"])
def worker_trigger():
    auth_header = request.headers.get("Authorization", "")
    if not WORKER_SECRET or auth_header != f"Bearer {WORKER_SECRET}":
        logger.warning(f"[Worker] unauthorized attempt from {request.remote_addr}")
        return jsonify({"error": "unauthorized"}), 401
    try:
        # chat_id is never accepted from the caller — always derived from server config
        # to prevent impersonation even if WORKER_SECRET leaks.
        owner_chat_id = os.environ.get("ELIYAHU_CHAT_ID", "").strip()
        if not owner_chat_id:
            logger.error("[Worker] ELIYAHU_CHAT_ID not configured")
            return jsonify({"error": "server misconfiguration"}), 503
        payload = request.get_json(force=True) or {}
        event   = payload.get("event", "")
        if not event:
            return jsonify({"error": "event required"}), 400
        reply = run_agent(f"[system event]: {event}", owner_chat_id)
        if reply:
            try:
                bot.send_message(owner_chat_id, reply)
            except Exception as e:
                logger.error(f"[Worker] telegram: {e}")
        return jsonify({"status": "ok", "reply": reply[:200]}), 200
    except Exception as e:
        logger.error(f"[Worker] trigger error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500

@app.route("/")
def home():
    return "The Boss is Live v3.0 — CORE_02.6 Router ✅"


# Public pages for the Google OAuth consent screen. Google asks for an
# application home page and a privacy policy link on an authorized domain
# before the OAuth app can be published to production. Static HTML, no
# personal data, no sign-in.
_PUBLIC_PAGE_STYLE = (
    "body{font-family:system-ui,-apple-system,Segoe UI,Arial,sans-serif;"
    "max-width:720px;margin:40px auto;padding:0 20px;line-height:1.6;color:#222}"
    "h1{font-size:1.6em}h2{font-size:1.15em;margin-top:1.6em}"
    "a{color:#1a5fb4}footer{margin-top:3em;font-size:.9em;color:#666}"
)

_PUBLIC_PAGE_UPDATED = "December 21, 2026"


def _public_page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title><style>{_PUBLIC_PAGE_STYLE}</style></head><body>"
        f"{body}"
        '<footer><a href="/about">Home</a> · <a href="/privacy">Privacy policy</a></footer>'
        "</body></html>\n"
    )


def _public_home_html() -> str:
    return _public_page(
        "Boss Bot",
        "<h1>Boss Bot</h1>"
        "<p>Boss Bot is a private business assistant run by its owner for their own "
        "businesses. It works through Telegram and helps the owner manage tasks, "
        "leads, finances and documents.</p>"
        "<p>It is not offered to the public, and there is no sign-up. When the owner "
        "connects their own Google account, the assistant can read and organize their "
        "Gmail, Google Drive and Google Calendar on their instructions.</p>"
        '<p>Read the <a href="/privacy">privacy policy</a>.</p>',
    )


def _public_privacy_html() -> str:
    return _public_page(
        "Boss Bot · Privacy policy",
        "<h1>Privacy policy</h1>"
        f"<p>Last updated: {_PUBLIC_PAGE_UPDATED}</p>"
        "<p>Boss Bot is a private assistant used only by its owner. This page explains "
        "what it does with data from the owner's Google account.</p>"
        "<h2>What the app accesses</h2>"
        "<p>With the owner's permission, the app uses the Google account that the owner "
        "connected, and no one else's:</p>"
        "<ul>"
        "<li>Gmail: to read, label and draft or send mail when the owner asks.</li>"
        "<li>Google Drive: to save and read the owner's files, including backups of the "
        "app's own database.</li>"
        "<li>Google Calendar: to read and add events in the owner's calendar.</li>"
        "</ul>"
        "<h2>How the data is used</h2>"
        "<p>Data is used only to carry out the owner's requests and to run the assistant "
        "for the owner. It is not sold, not used for advertising, and not shared with anyone "
        "else, apart from the service providers the app runs on (hosting, database and "
        "AI model providers), which process it only to provide their service.</p>"
        "<p>The app's use of information received from Google APIs adheres to the "
        '<a href="https://developers.google.com/terms/api-services-user-data-policy">'
        "Google API Services User Data Policy</a>, including the Limited Use "
        "requirements.</p>"
        "<h2>Storage and deletion</h2>"
        "<p>Records the app keeps are stored in its own database and in the owner's "
        "Google Drive. The owner can disconnect the app at any time from their Google "
        "account's security settings, and can delete the stored records.</p>"
        "<h2>Contact</h2>"
        "<p>For questions about this policy, write to the support email shown on this "
        "app's Google sign-in screen.</p>",
    )


@app.route("/about")
def public_about():
    return Response(_public_home_html(), mimetype="text/html")


@app.route("/privacy")
def public_privacy():
    return Response(_public_privacy_html(), mimetype="text/html")


# ══════════════════════════════════════════════════
# F07 — Voice IVR (Twilio)
# ══════════════════════════════════════════════════

@app.route("/voice/incoming", methods=["POST"])
def voice_incoming():
    if not _validate_twilio_signature():
        from_num = request.form.get("From", "unknown")
        logger.warning("[Voice] invalid Twilio signature from %s — possible spoofing", from_num)
        return Response("Forbidden", status=403)
    from feature_flags import is_enabled
    from voice_adapter import build_twiml, _say, _hangup, process_voice_step
    if not is_enabled("VOICE_IVR"):
        return Response(build_twiml(_say("השירות לא פעיל.") + _hangup()), mimetype="text/xml")
    call_sid = request.form.get("CallSid", "")
    from_num = request.form.get("From", "").replace("whatsapp:", "")
    to_num = request.form.get("To", "")
    return Response(process_voice_step(call_sid, from_num, to_num=to_num), mimetype="text/xml")


@app.route("/voice/step", methods=["POST"])
def voice_step():
    if not _validate_twilio_signature():
        from_num = request.form.get("From", "unknown")
        logger.warning("[Voice] invalid Twilio signature from %s — possible spoofing", from_num)
        return Response("Forbidden", status=403)
    from feature_flags import is_enabled
    from voice_adapter import build_twiml, _say, _hangup, process_voice_step
    if not is_enabled("VOICE_IVR"):
        return Response(build_twiml(_say("השירות לא פעיל.") + _hangup()), mimetype="text/xml")
    call_sid = request.form.get("CallSid", "")
    from_num = request.form.get("From", "").replace("whatsapp:", "")
    digits   = request.form.get("Digits", "")
    to_num   = request.form.get("To", "")
    return Response(process_voice_step(call_sid, from_num, digits, to_num), mimetype="text/xml")


if __name__ == "__main__":
    run_startup_sequence()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
