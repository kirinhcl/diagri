"""A device channel takes whole-number levels only. A treatment level such as 70.5 is refused when
the protocol is saved; under a protocol stored earlier it is compared as 70.5, never as 70: a
finding on the run sheet and a deviation in the report, but nothing that newly holds up a stage."""

import math
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from photoperiod_support import HEL, photoperiod_catalog

from growbridge.agents import handlers_report
from growbridge.archive.models import (
    CareRule,
    Channel,
    Ownership,
    RuleAction,
    TimedAction,
    Treatment,
)
from growbridge.planning.treatment import check_treatment, delivered, unread
from growbridge.ports import Actor, Denied
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.workflow.service import WorkflowService

CATALOG = photoperiod_catalog()
INFORMS = [("treatment_not_applied", "", False)]
BLOCKS = [("treatment_not_applied", "", True)]


def day(*levels):
    """Light at each of ``levels`` from 06:00, one an hour, and off at 22:00."""
    on = [
        TimedAction(id=f"on-{i}", channel=Channel.LIGHT, at=f"{6 + i:02d}:00", level=level)
        for i, level in enumerate(levels)
    ]
    return (*on, TimedAction(id="off", channel=Channel.LIGHT, at="22:00", level=0))


def protocol(factors, control=None, **fields):
    """Rounds 1 and 4 are allocated "high", which has ``factors``; 2 and 3 are the control."""
    treatments = (
        Treatment(id="control", name="c", factors=control or {"light": 40}),
        Treatment(id="high", name="h", factors=factors),
    )
    return make_protocol(treatments=treatments, **fields)


def check(factors, *levels, number=1, control=None):
    sheet = make_run_sheet(timed_actions=day(*levels))
    return check_treatment(sheet, protocol(factors, control), number, CATALOG)


def found(*args, **kwargs):
    return [(f.code, f.variant, f.blocking) for f in check(*args, **kwargs)]


# --- the run sheet ------------------------------------------------------------------------------


def test_a_sheet_at_the_whole_level_below_is_a_finding_that_does_not_block():
    (finding,) = check({"light": 70.5}, 70)

    assert not finding.blocking
    assert finding.params["problems"] == [
        {"kind": "no_action", "channel": "light", "level": 70.5, "other": None}
    ]
    assert "high (light 70.5)" in finding.message
    assert "no timed action sets light to 70.5, which is not a whole number" in finding.message


@pytest.mark.parametrize("levels", [(60,), (71,), (70, 60)])
def test_a_sheet_at_another_level_still_blocks(levels):
    (finding,) = check({"light": 70.5}, *levels)

    assert finding.blocking
    kinds = [(p["kind"], p["level"]) for p in finding.params["problems"]]
    assert ("no_action", 70.5) in kinds
    assert len(kinds) == len(levels)  # nothing is said twice
    assert {level for _, level in kinds} == {70.5}


def test_a_channel_the_host_does_not_control_is_one_blocking_problem():
    sheet = make_run_sheet(timed_actions=day(70))
    plans = tuple(
        plan.model_copy(update={"ownership": Ownership.DEVICE})
        if plan.channel is Channel.FAN
        else plan
        for plan in sheet.channels
    )
    sheet = sheet.model_copy(update={"channels": plans})
    (finding,) = check_treatment(sheet, protocol({"fan": 3.5}), 1, CATALOG)
    assert finding.blocking
    assert [p["kind"] for p in finding.params["problems"]] == ["not_host"]


def test_a_whole_number_written_as_a_float_is_met_and_shown_whole():
    assert found({"light": 70.0}, 70) == []
    (finding,) = check({"light": 70.0}, 60)
    (problem,) = finding.params["problems"]
    assert finding.blocking and type(problem["level"]) is int
    assert "high (light 70)" in finding.message
    assert "whole number" not in finding.message


def test_another_factor_that_is_not_met_still_blocks():
    assert found({"light": 70.5, "photoperiod": 16}, 70) == INFORMS
    assert found({"light": 70.5, "photoperiod": 9}, 70) == BLOCKS


def test_fractional_hours_are_compared_as_they_are():
    assert found({"light": 70, "photoperiod": 15.95}, 70) == []
    assert found({"light": 70, "photoperiod": 15.5}, 70) == BLOCKS


def test_a_round_without_an_allocation_does_not_pass_on_a_fractional_level():
    assert found({"light": 70.5}, 70, number=None) == [("treatment_not_applied", "none", False)]
    assert found({"light": 70.5}, 60, number=None) == [("treatment_not_applied", "none", True)]
    assert found({"light": 70.5}, 70, number=None, control={"light": 70}) == []


# --- from saving the protocol to the end of the stage -------------------------------------------


@pytest.fixture
def control(clock):
    return FakeControl(clock)


@pytest.fixture
def flow(db, clock, control):
    return WorkflowService(db, clock, control)


@pytest.fixture
def operator(clock):
    return Actor(kind="operator", id="op-1", reauth_at=clock.now())


def test_a_new_protocol_with_a_fractional_level_is_refused(flow, operator):
    project = flow.create_project("light", operator)

    with pytest.raises(Denied) as denied:
        flow.save_protocol(protocol({"light": 70.5}, project_id=project), operator)

    assert denied.value.reason == "protocol_variables_invalid"
    assert "factor light" in str(denied.value) and "70.5" in str(denied.value)
    whole = protocol({"light": 70.0}, project_id=project)
    assert flow.save_protocol(whole, operator) == whole


async def test_a_stage_under_a_stored_protocol_can_go_on(flow, operator, clock, control):
    project = flow.create_project("light", operator)
    old = protocol({"light": 70.5}, project_id=project)
    flow.store.put_protocol(old, clock.now())
    assert flow.save_protocol(old, operator) == old  # it loads, and saving it again is no change
    sheet = make_run_sheet(
        project_id=project,
        stage_id="stage-1",
        timed_actions=day(70),
        care_rules=(CareRule(id="care", channel=Channel.LIGHT, schedule=day(70)),),
        end_actions=(RuleAction(channel=Channel.LIGHT, level=0),),
    )
    findings = flow.submit_run_sheet(flow.create_round(project, old.id, operator), sheet, operator)
    assert ("treatment_not_applied", False) in [(f.code, f.blocking) for f in findings]

    flow.approve("stage-1", operator)
    await flow.start_stage("stage-1", operator)
    await flow.pause_stage("stage-1", operator, "look")
    await flow.resume_stage("stage-1", operator)
    await flow.pause_stage("stage-1", operator, "look")
    control.capability_version = "caps-2"
    assert flow.renewable_approval("stage-1") is not None
    await flow.resume_stage("stage-1", operator, renew_approval=True)
    assert flow.stage("stage-1").state.value == "running"

    await flow.stop_stage("stage-1", operator)
    assert flow.stage("stage-1").state.value != "running"


# --- the report ---------------------------------------------------------------------------------


def _rows(level):
    return [{"light": {"level": level}}] * 10


def light(level):
    return Treatment(id="t", name="t", factors={"light": level})


@pytest.mark.parametrize("catalog", [None, CATALOG])
def test_a_reading_at_the_whole_level_does_not_show_a_fractional_one(catalog):
    (problem,) = delivered(_rows(70), light(70.5), catalog=catalog)

    assert (problem["kind"], problem["level"], problem["recorded"]) == ("never_at", 70.5, [70])
    assert delivered([{}], light(70.5), catalog=catalog) == []
    assert unread([{}], light(70.5), catalog=catalog) == ["light"]


def test_a_reading_is_not_cut_to_a_whole_level_either():
    (problem,) = delivered(_rows(70.5), light(70))
    assert (problem["kind"], problem["recorded"]) == ("never_at", [70.5])
    assert delivered(_rows(70.0), light(70)) == []


@pytest.mark.parametrize("level", [math.nan, math.inf])
def test_a_reading_that_is_no_finite_number_is_not_recorded(level):
    assert delivered(_rows(level), light(70)) == []
    assert unread(_rows(level), light(70)) == ["light"]


def test_the_report_counts_the_round_as_a_deviation(monkeypatch):
    samples = [(float(i * 600), row) for i, row in enumerate(_rows(70))]
    monkeypatch.setattr(handlers_report, "_samples", lambda *args: samples)
    context = handlers_report.CheckContext(Path("snapshots"), CATALOG, None, {"e1": HEL})
    frozen = SimpleNamespace(snaps=[SimpleNamespace(experiment_id="e1")], round_of={"e1": 1})

    check = handlers_report._treatment_check(context, protocol({"light": 70.5}), frozen, Event())

    deps = SimpleNamespace(archive=SimpleNamespace(interventions=lambda experiment: []))
    manual = handlers_report.ManualCheck(frozenset(), ())
    assert handlers_report._deviation(deps, frozen, check, manual) == 1.0
    (note,) = check.notes()
    assert "light was never at 70.5 (recorded 70)" in note.texts()["en"]
    assert "从未达到计划的 70.5（记录到 70）" in note.texts()["zh"]
