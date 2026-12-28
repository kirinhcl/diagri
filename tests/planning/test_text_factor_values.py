"""A factor the device applies whose value is no number: refused when the protocol is saved; under
a protocol stored earlier, a finding on the run sheet and a deviation in the report, never a
silent pass, and never a reason to hold up a stage that already runs."""

import math
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from photoperiod_support import HEL, light_points, photoperiod_catalog, timed

from growbridge.agents import handlers_report
from growbridge.archive.models import CareRule, Channel, RuleAction, TimedAction, Treatment
from growbridge.planning.treatment import (
    check_treatment,
    delivered,
    delivered_hours,
    unread,
    unread_hours,
)
from growbridge.ports import Actor, Denied
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.workflow.service import WorkflowService

CATALOG = photoperiod_catalog()
TEXTS = ("high", "70.0", "")
DAY = (
    TimedAction(id="on", channel=Channel.LIGHT, at="06:00", level=70),
    TimedAction(id="off", channel=Channel.LIGHT, at="22:00", level=0),
)


def protocol(factors, control=None, **fields):
    """Rounds 1 and 4 are allocated "high", which has ``factors``; 2 and 3 are the control."""
    treatments = (
        Treatment(id="control", name="c", factors=control or {"light": 40}),
        Treatment(id="high", name="h", factors=factors),
    )
    return make_protocol(treatments=treatments, **fields)


def found(factors, number=1, control=None, actions=DAY):
    sheet = make_run_sheet(timed_actions=actions)
    findings = check_treatment(sheet, protocol(factors, control), number, CATALOG)
    return [(f.code, f.variant, f.blocking) for f in findings]


# --- the run sheet ------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [*TEXTS, math.nan])
@pytest.mark.parametrize("factor", ["light", "photoperiod"])
def test_a_value_the_sheet_cannot_be_compared_with_is_a_finding(factor, value):
    assert found({factor: value}) == [("treatment_not_applied", "", False)]


def test_the_finding_names_the_channel_and_the_text():
    sheet = make_run_sheet(timed_actions=DAY)

    (level,) = check_treatment(sheet, protocol({"light": "high"}), 1, CATALOG)
    (hours,) = check_treatment(sheet, protocol({"photoperiod": "long"}), 1, CATALOG)

    assert level.params["problems"] == [
        {"kind": "no_action", "channel": "light", "level": '"high"', "other": None}
    ]
    assert 'light should be at "high"' in level.message and "not a number" in level.message
    (problem,) = hours.params["problems"]
    assert (problem["kind"], problem["wanted"]) == ("daily_hours", '"long"')
    assert 'light should be on "long" h a day' in hours.message


def test_a_number_beside_the_text_still_blocks():
    assert found({"light": 70, "fan": "high"}) == [("treatment_not_applied", "", False)]
    assert found({"light": 55, "fan": "high"}) == [("treatment_not_applied", "", True)]


def test_a_text_on_a_channel_the_host_does_not_control_only_informs():
    assert found({"fan": "high"}) == [("treatment_not_applied", "", False)]


def test_a_round_without_an_allocation_does_not_pass_on_a_text_treatment():
    none = ("treatment_not_applied", "none", False)
    assert found({"light": "high"}, None, {"light": "low"}) == [none]
    assert found({"light": 70, "fan": "high"}, None) == [none]
    # the control's number is met, or no number is: as before
    assert found({"light": "high"}, None, {"light": 70}) == []
    assert found({"light": "high"}, None) == [("treatment_not_applied", "none", True)]


@pytest.mark.parametrize("factors", [{"light": 150}, {"light": -1}, {"photoperiod": 30}])
def test_a_number_outside_the_channels_range_never_passes_a_sheet(factors):
    assert found(factors) == [("treatment_not_applied", "", True)]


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


@pytest.mark.parametrize("value", [*TEXTS, math.nan])
def test_a_new_protocol_with_such_a_value_is_refused(flow, operator, value):
    project = flow.create_project("light", operator)

    with pytest.raises(Denied) as denied:
        flow.save_protocol(protocol({"light": value}, project_id=project), operator)

    assert denied.value.reason == "protocol_variables_invalid"
    assert "factor light" in str(denied.value)


def _stored(flow, operator, clock):
    """A protocol an earlier version saved, with a sheet filed for its round 1."""
    project = flow.create_project("light", operator)
    old = protocol({"light": "high"}, project_id=project)
    flow.store.put_protocol(old, clock.now())
    assert flow.save_protocol(old, operator) == old  # it loads, and saving it again is no change
    round_id = flow.create_round(project, old.id, operator)
    care = CareRule(id="care", channel=Channel.LIGHT, schedule=DAY)
    sheet = make_run_sheet(
        project_id=project,
        stage_id="stage-1",
        timed_actions=DAY,
        care_rules=(care,),
        end_actions=(RuleAction(channel=Channel.LIGHT, level=0),),
    )
    return flow.submit_run_sheet(round_id, sheet, operator)


async def test_a_stage_under_a_stored_protocol_is_told_and_can_go_on(
    flow, operator, clock, control
):
    findings = _stored(flow, operator, clock)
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


@pytest.mark.parametrize("value", [*TEXTS, math.nan])
@pytest.mark.parametrize("catalog", [None, CATALOG])
def test_no_recorded_level_shows_a_text(value, catalog):
    treatment = Treatment(id="t", name="t", factors={"light": value})

    (problem,) = delivered(_rows(70), treatment, catalog=catalog)

    assert (problem["kind"], problem["level"]) == ("never_at", f'"{value}"')
    assert delivered([{}], treatment, catalog=catalog) == []
    assert unread([{}], treatment, catalog=catalog) == ["light"]


@pytest.mark.parametrize("value", ["long", "9.0", "", math.nan])
def test_no_recorded_day_shows_hours_written_as_text(value):
    treatment = Treatment(id="t", name="t", factors={"photoperiod": value})
    samples = timed(light_points("2026-05-01T00:00", "2026-05-03T00:10"))

    (problem,) = delivered_hours(samples, treatment, CATALOG, None, HEL)

    assert (problem["hours"], len(problem["days"])) == (f'"{value}"', 2)
    assert delivered_hours([], treatment, CATALOG, None, HEL) == []
    assert unread_hours([], treatment, CATALOG, None, HEL) == ["light"]


def test_the_report_counts_the_round_as_a_deviation(monkeypatch):
    samples = [(float(i * 600), row) for i, row in enumerate(_rows(70))]
    monkeypatch.setattr(handlers_report, "_samples", lambda *args: samples)
    context = handlers_report.CheckContext(Path("snapshots"), CATALOG, None, {"e1": HEL})
    frozen = SimpleNamespace(snaps=[SimpleNamespace(experiment_id="e1")], round_of={"e1": 1})

    check = handlers_report._treatment_check(context, protocol({"light": "high"}), frozen, Event())

    deps = SimpleNamespace(archive=SimpleNamespace(interventions=lambda experiment: []))
    manual = handlers_report.ManualCheck(frozenset(), ())
    assert handlers_report._deviation(deps, frozen, check, manual) == 1.0
    (note,) = check.notes()
    assert 'light was never at "high" (recorded 70)' in note.texts()["en"]
