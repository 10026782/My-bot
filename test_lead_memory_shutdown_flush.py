"""lead_memory: שמירה אחרונה כשהשרת נכבה (Render free spin-down → SIGTERM → worker_exit).

כיסוי:
  • בלי שינויים — לא קוראים דגלים ולא נוגעים ברשת (כדי לא להעיר את מסד הנתונים).
  • LEAD_MEMORY כבוי / EMERGENCY_STOP_AUTOMATION פעיל / קריאת הדגל נכשלה — לא שומרים.
  • מצב רגיל — שומר דרך אותו writer קיים (update_lead_fields עם system identity).
  • כשל בשמירה לעולם לא זורק, כדי לא לחסום כיבוי.
  • gunicorn.conf.py מחבר את worker_exit ובולע חריגות.
"""
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import lead_memory as lm_module
from core.lead_service import LeadCreateResult
from lead_memory import LeadMemory, flush_lead_memory_on_shutdown


def _flags(lead_memory_on=True, stop_active=False, stop_raises=False):
    calls = []

    def is_enabled(name):
        calls.append(name)
        if name == "LEAD_MEMORY":
            return lead_memory_on
        if name == "EMERGENCY_STOP_AUTOMATION":
            if stop_raises:
                raise RuntimeError("store unavailable")
            return stop_active
        return False

    return is_enabled, calls


def _dirty_memory(key="tenant-a:lead-9", record_id="recLEAD9"):
    memory = LeadMemory(save_every=99)
    memory.update(key, record_id=record_id, score=7, last_message="hi")
    return memory


def test_no_dirty_leads_reads_no_flags_and_writes_nothing():
    is_enabled, calls = _flags()
    with patch.object(lm_module, "lead_memory", LeadMemory()), \
         patch("feature_flags.is_enabled", side_effect=is_enabled), \
         patch("core.lead_service.update_lead_fields") as update:
        assert flush_lead_memory_on_shutdown() == 0
    assert calls == []
    update.assert_not_called()


def test_lead_memory_flag_off_skips_the_flush():
    memory = _dirty_memory()
    is_enabled, _ = _flags(lead_memory_on=False)
    with patch.object(lm_module, "lead_memory", memory), \
         patch("feature_flags.is_enabled", side_effect=is_enabled), \
         patch("core.lead_service.update_lead_fields") as update:
        assert flush_lead_memory_on_shutdown() == 0
    update.assert_not_called()
    assert memory.has_dirty() is True


def test_emergency_stop_automation_active_skips_the_flush():
    memory = _dirty_memory()
    is_enabled, _ = _flags(stop_active=True)
    with patch.object(lm_module, "lead_memory", memory), \
         patch("feature_flags.is_enabled", side_effect=is_enabled), \
         patch("core.lead_service.update_lead_fields") as update:
        assert flush_lead_memory_on_shutdown() == 0
    update.assert_not_called()


def test_unreadable_stop_flag_fails_closed():
    memory = _dirty_memory()
    is_enabled, _ = _flags(stop_raises=True)
    with patch.object(lm_module, "lead_memory", memory), \
         patch("feature_flags.is_enabled", side_effect=is_enabled), \
         patch("core.lead_service.update_lead_fields") as update:
        assert flush_lead_memory_on_shutdown() == 0
    update.assert_not_called()


def test_dirty_leads_are_saved_through_the_existing_writer():
    memory = _dirty_memory()
    is_enabled, calls = _flags()
    ok = LeadCreateResult(ok=True, action="updated", record_id="recLEAD9")
    with patch.object(lm_module, "lead_memory", memory), \
         patch("feature_flags.is_enabled", side_effect=is_enabled), \
         patch("core.lead_service.update_lead_fields", return_value=ok) as update:
        assert flush_lead_memory_on_shutdown() == 1
    assert calls == ["LEAD_MEMORY", "EMERGENCY_STOP_AUTOMATION"]
    identity, record_id, fields = update.call_args.args
    assert identity.user_id == "lead_memory_scheduler"
    assert record_id == "recLEAD9"
    assert fields["Score"] == 7
    assert update.call_args.kwargs["source_module"] == "lead_memory_scheduler"
    assert memory.has_dirty() is False


def test_a_failing_flush_never_raises():
    memory = _dirty_memory()
    memory.flush_all = MagicMock(side_effect=RuntimeError("airtable down"))
    is_enabled, _ = _flags()
    with patch.object(lm_module, "lead_memory", memory), \
         patch("feature_flags.is_enabled", side_effect=is_enabled):
        assert flush_lead_memory_on_shutdown() == 0


def _load_gunicorn_conf():
    path = Path(__file__).with_name("gunicorn.conf.py")
    spec = importlib.util.spec_from_file_location("gunicorn_conf_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gunicorn_worker_exit_hook_runs_the_shutdown_flush():
    conf = _load_gunicorn_conf()
    assert conf.workers == 1
    with patch("lead_memory.flush_lead_memory_on_shutdown") as flush:
        conf.worker_exit(MagicMock(), MagicMock())
    flush.assert_called_once_with()


def test_gunicorn_worker_exit_hook_swallows_errors():
    conf = _load_gunicorn_conf()
    server = MagicMock()
    with patch("lead_memory.flush_lead_memory_on_shutdown", side_effect=RuntimeError("boom")):
        conf.worker_exit(server, MagicMock())
    server.log.error.assert_called_once()
