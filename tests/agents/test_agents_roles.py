from __future__ import annotations

import json
import re

import pytest
from pydantic import ValidationError

from growbridge.agents.roles import (
    AUDITOR,
    INTENTS,
    LITERATURE,
    ORCHESTRATOR,
    PLANNER,
    RESEARCHER,
    Handoff,
)
from growbridge.agents.tools import CONTROL_TOOLS, ROLE_TOOLS
from growbridge.archive.models import Budget


def handoff(**over) -> Handoff:
    fields = dict(
        goal="compare blue light fractions",
        constraints=("no new hardware",),
        evidence_refs=("artifact:a1",),
        expected_artifacts=("plan_draft",),
        budget=Budget(max_calls=10, max_cost=2.0),
        parent_task_id="task-1",
        trigger_event_id="evt-1",
        correlation_id="corr-1",
    )
    return Handoff(**{**fields, **over})


def test_five_roles_named_after_their_tool_sets():
    roles = (ORCHESTRATOR, PLANNER, RESEARCHER, AUDITOR, LITERATURE)
    assert {r.name for r in roles} == set(ROLE_TOOLS)


@pytest.mark.parametrize("role", [ORCHESTRATOR, PLANNER, RESEARCHER, AUDITOR, LITERATURE])
def test_prompt_states_duties_limits_and_data_rule(role):
    prompt = role.system.lower()
    assert "data" in prompt and "instruction" in prompt
    assert "approv" in prompt  # chat messages never count as approval
    assert not any(name in role.system for name in CONTROL_TOOLS)


def test_intents_are_the_five_from_the_spec():
    assert set(INTENTS) == {
        "new_goal",
        "design_change",
        "run_query",
        "anomaly",
        "result_analysis",
    }


def test_handoff_is_frozen_and_closed():
    item = handoff()
    with pytest.raises(ValidationError):
        item.goal = "other"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        handoff(unknown_field=1)


def test_handoff_requires_trigger_and_correlation_ids():
    with pytest.raises(ValidationError):
        Handoff(goal="g", budget=Budget(max_calls=1, max_cost=1.0))  # type: ignore[call-arg]


def test_handoff_renders_as_json_user_message_with_every_field():
    payload = json.loads(handoff().as_user_message())
    assert payload["trigger_event_id"] == "evt-1" and payload["correlation_id"] == "corr-1"
    assert payload["budget"]["max_calls"] == 10
    assert payload["parent_task_id"] == "task-1"


def test_the_auditor_prompt_points_to_the_tools_that_hold_history_and_interventions():
    lines = " ".join(AUDITOR.system.split())

    assert "get_run_status for the stage's history" in lines
    assert "inspect_stage_data for the data's coverage, gaps and intervention counts" in lines
    assert "get_stage_records for the run sheet, the manual tasks and their records" in lines


def test_the_planner_plans_a_minimum_channel_off_or_at_its_minimum():
    lines = " ".join(PLANNER.system.split())

    assert "min_running_levels" in lines
    assert "plan 0 (off) or a level at or above it" in lines


def test_the_planner_keeps_a_pump_run_within_the_device_limit():
    lines = " ".join(PLANNER.system.split())

    assert "max_pump_seconds" in lines
    assert "irrigation_too_long" in lines


@pytest.mark.parametrize("role", [ORCHESTRATOR, PLANNER, RESEARCHER, AUDITOR, LITERATURE])
def test_every_role_carries_the_writing_rules(role):
    for phrase in ("language", "epoch seconds", "what the operator should do", "in your own words"):
        assert phrase in role.system


def test_publish_and_finding_fields_describe_operator_text():
    from growbridge.agents.handlers_auditor import FindingInput
    from growbridge.agents.handlers_report import PublishInput

    publish = PublishInput.model_json_schema()["properties"]
    finding = FindingInput.model_json_schema()["properties"]
    for name in ("limitations", "unresolved", "next_round"):
        assert "operator" in publish[name].get("description", "")
    for name in ("summary", "evidence"):
        assert "operator" in finding[name].get("description", "")


@pytest.mark.parametrize("role", [ORCHESTRATOR, PLANNER, RESEARCHER, AUDITOR, LITERATURE])
def test_a_protocol_is_called_by_the_name_its_record_gives(role):
    lines = " ".join(role.system.split())

    # an example name in the prompt was copied as the name of a real protocol
    assert re.search(r"protocol ['\u2018\u201c\"][A-Z]", lines) is None
    assert 'a protocol by the "protocol_name" its round carries' in lines


def test_the_planner_records_a_hand_measured_variable_with_a_measurement_task():
    lines = " ".join(PLANNER.system.split())

    assert 'context "variables"' in lines and 'kind "manual"' in lines
    assert 'needs a manual task of kind "measurement"' in lines
    assert "even when the value is worked out from images" in lines
    assert "a photo task records no value" in lines


@pytest.mark.parametrize("tool", ["validate_run_sheet", "save_plan_draft"])
def test_the_run_sheet_schema_says_what_each_manual_task_kind_records(tool):
    from growbridge.agents.handlers_common import DraftInput
    from growbridge.agents.handlers_planner import ValidateInput
    from growbridge.agents.tools import input_schema

    model = {"validate_run_sheet": ValidateInput, "save_plan_draft": DraftInput}[tool]
    sheet = input_schema(model)["properties"]["run_sheet"]
    kind = sheet["properties"]["manual_tasks"]["items"]["properties"]["kind"]
    text = " ".join(kind["description"].split())

    assert kind["enum"] == ["irrigation", "measurement", "photo"]
    assert '"measurement"' in text and "protocol variable" in text
    assert '"photo"' in text and "records no value" in text


def test_the_planner_cites_cards_and_names_what_is_missing():
    """Design 2026-12-10, §6.8: the planner proposes no card; a value no card covers stays
    uncited, and its final answer lists the cards that are missing."""
    lines = " ".join(PLANNER.system.split())

    assert "query_evidence" in lines and "no_evidence" in lines
    assert "leave it uncited" in lines and "which cards are missing" in lines
    assert "propose_evidence_card" not in lines and "propose_evidence_relation" not in lines


def test_the_literature_agent_proposes_quoted_cards_or_reports_finding_nothing():
    lines = " ".join(LITERATURE.system.split())

    assert "propose_evidence_card" in lines and "word for word" in lines
    assert "conditions_note" in lines and "growth_stage" in lines
    assert "report_no_sources" in lines
    assert "finished only when" in lines
    assert "propose_evidence_relation" in lines
    assert "until your first search or fetch in a run returns" in lines
