"""AIRTABLE-EXIT stage 4: the Airtable "Create Task on Business Outcome Change"
automation, in code (core/lead_event_writer.py, behind LEAD_OUTCOME_TASK).

A Task is created only when a lead STARTS to match Business Outcome =
needs_followup / meeting_scheduled, the same as the automation's
"record matches conditions" trigger.
"""
import pytest

import feature_flags
import tools.airtable_gateway as airtable_gateway
import tools.airtable_read_adapter as airtable_read_adapter
from airtable_schema import LeadFields, Tables, TaskFields
from core import lead_event_writer as w

LEAD = "recLEAD0000000001"


@pytest.fixture
def created(monkeypatch):
    calls = []

    def fake_create(table, fields, source="unknown"):
        calls.append((table, dict(fields), source))
        return {"id": "recTASK0000000001", "fields": fields}

    monkeypatch.setattr(airtable_gateway, "airtable_create", fake_create)
    return calls


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv(w.LEAD_OUTCOME_TASK_FLAG, "true")
    feature_flags._RUNTIME.pop(w.LEAD_OUTCOME_TASK_FLAG, None)


def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv(w.LEAD_OUTCOME_TASK_FLAG, raising=False)
    feature_flags._RUNTIME.pop(w.LEAD_OUTCOME_TASK_FLAG, None)
    assert not w.lead_outcome_task_wanted({LeadFields.OUTCOME: "needs_followup"})


def test_wanted_only_for_trigger_outcomes(flag_on):
    assert w.lead_outcome_task_wanted({LeadFields.OUTCOME: "needs_followup"})
    assert w.lead_outcome_task_wanted({LeadFields.OUTCOME: "meeting_scheduled "})
    assert not w.lead_outcome_task_wanted({LeadFields.OUTCOME: "converted"})
    assert not w.lead_outcome_task_wanted({LeadFields.STATUS: "active"})


def test_creates_task_when_lead_starts_to_match(flag_on, created):
    before = {LeadFields.NAME: "דני כהן", LeadFields.OUTCOME: "open", LeadFields.OWNER: ["recPROFILE0000001"]}
    task_id = w.create_lead_outcome_task(LEAD, before, {LeadFields.OUTCOME: "needs_followup"})
    assert task_id == "recTASK0000000001"
    assert len(created) == 1
    table, fields, source = created[0]
    assert table == Tables.TASKS and source == "lead_outcome_task"
    assert fields[TaskFields.NAME] == "דני כהן"
    assert fields[TaskFields.LEAD_LINK] == [LEAD]
    assert fields[TaskFields.STATUS] == "ממתין"
    assert fields[TaskFields.OWNER] == ["recPROFILE0000001"]


def test_no_task_when_already_matching(flag_on, created):
    before = {LeadFields.NAME: "x", LeadFields.OUTCOME: "needs_followup"}
    assert w.create_lead_outcome_task(LEAD, before, {LeadFields.OUTCOME: "meeting_scheduled"}) is None
    assert created == []


def test_no_task_when_previous_outcome_unknown(flag_on, created):
    assert w.create_lead_outcome_task(LEAD, None, {LeadFields.OUTCOME: "needs_followup"}) is None
    assert created == []


def test_no_task_for_other_outcomes(flag_on, created):
    assert w.create_lead_outcome_task(LEAD, {LeadFields.OUTCOME: "open"}, {LeadFields.OUTCOME: "lost"}) is None
    assert created == []


def test_title_falls_back_to_lead_id(flag_on, created):
    w.create_lead_outcome_task(LEAD, {LeadFields.OUTCOME: ""}, {LeadFields.OUTCOME: "meeting_scheduled"})
    assert created[0][1][TaskFields.NAME] == LEAD


def test_unknown_domain_is_left_out(flag_on, created):
    before = {LeadFields.NAME: "x", LeadFields.DOMAIN: "not-a-real-domain"}
    w.create_lead_outcome_task(LEAD, before, {LeadFields.OUTCOME: "needs_followup"})
    assert TaskFields.DOMAIN not in created[0][1]


def test_create_failure_never_raises(flag_on, monkeypatch):
    monkeypatch.setattr(airtable_gateway, "airtable_create", lambda *a, **k: None)
    assert w.create_lead_outcome_task(LEAD, {}, {LeadFields.OUTCOME: "needs_followup"}) is None

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(airtable_gateway, "airtable_create", boom)
    assert w.create_lead_outcome_task(LEAD, {}, {LeadFields.OUTCOME: "needs_followup"}) is None


def test_read_before_patch_returns_none_on_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(airtable_read_adapter, "get_record_fields", boom)
    assert w.read_lead_before_patch(LEAD) is None
    monkeypatch.setattr(airtable_read_adapter, "get_record_fields", lambda t, r: {LeadFields.OUTCOME: "open"})
    assert w.read_lead_before_patch(LEAD) == {LeadFields.OUTCOME: "open"}


def test_tma_write_wires_the_rule():
    src = open("tools/approval_actions.py", encoding="utf-8").read()
    assert "read_lead_before_patch(result_record_id)" in src
    assert "create_lead_outcome_task(result_record_id, lead_before, cleaned_fields)" in src


def test_worlds_reads_use_a_query_not_a_formula():
    for path in ("scheduler.py", "app.py"):
        src = open(path, encoding="utf-8").read()
        assert "{{{WorldsFields.STATUS}}}" not in src, path
        assert "equals(WorldsFields.STATUS, WorldStatus.ACTIVE)" in src, path
