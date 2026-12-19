"""The runtime's run sheet check reads the live device settings, and a refused renewal changes
nothing.

Renewing an approval after a device change has no safety check of its own: it relies on the
check ``build_runtime`` hands to the workflow reading the device capabilities and the approved
safety configuration again on every call. These tests pin that through the real wiring, and
that a handback asking for a renewal the checks refuse leaves the stage as it was.
"""

import pytest
import pytest_asyncio

from growbridge.archive.models import (
    Channel,
    Condition,
    RuleAction,
    SamplingPlan,
    TimedAction,
)
from growbridge.config import Settings
from growbridge.ports import Actor, Denied
from growbridge.runtime import Runtime, build_runtime
from growbridge.runtime_auto import stop_auto
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import humidity_rule, make_protocol, make_run_sheet, make_safety

STAGE = "stage-renew"
EXPERIMENT = f"experiment-{STAGE}"
OPERATOR = "op-1"
RENEWED = "approval_renewed"
# make_protocol's round 1 is "high": light 70 %; exhaust 30 % all day
SCHEDULE = (
    TimedAction(id="light-on", channel=Channel.LIGHT, at="06:00", level=70),
    TimedAction(id="light-off", channel=Channel.LIGHT, at="22:00", level=0),
    TimedAction(id="exhaust-base", channel=Channel.EXHAUST, at="00:00", level=30),
)


def warm_light():
    """Light 80 above 30 C: meets make_safety's overheat protection (above 35 C, light 0)."""
    return humidity_rule(
        id="warm-light",
        sensor="temp",
        unit="C",
        trigger=Condition(op=">", value=30),
        recover=Condition(op="<", value=20),
        action=RuleAction(channel=Channel.LIGHT, level=80),
        release=None,
    )


@pytest_asyncio.fixture
async def runtime(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        pump_cooldown_seconds=0,
    )
    built = build_runtime(settings, lambda _: SimulatedTransport(), FakeClock(), channels={})
    built.bridge.request_timeout = 0.2
    built.bridge.readback_interval = 0.01
    built.control.register_host()
    await built.start()
    yield built
    await stop_auto(built)
    await built.stop()


def operator(runtime: Runtime) -> Actor:
    return Actor(kind="operator", id=OPERATOR, reauth_at=runtime.clock.now())


def change_capabilities(runtime: Runtime, **fields) -> None:
    """The device settings the capabilities are derived from, changed in place."""
    before = runtime.control.capabilities().version
    runtime.bridge.settings = runtime.bridge.settings.model_copy(update=fields)
    assert runtime.control.capabilities().version != before


def blocking(runtime: Runtime, sheet) -> set[str]:
    return {finding.code for finding in runtime.workflow.validate(sheet) if finding.blocking}


# --- the check reads the live settings on every call ---------------------------------------------


async def test_the_check_finds_a_safety_conflict_once_a_contradicting_config_is_approved(runtime):
    sheet = make_run_sheet(feedback_rules=(warm_light(),))
    assert runtime.control.safety() is None
    assert "safety_conflict" not in blocking(runtime, sheet)

    runtime.control.approve_safety(make_safety(), OPERATOR)

    assert "safety_conflict" in blocking(runtime, sheet)


async def test_the_check_finds_a_level_finding_once_the_capabilities_change(runtime):
    sheet = make_run_sheet()  # exhaust 30 % all day
    assert "level_below_minimum" not in blocking(runtime, sheet)

    change_capabilities(runtime, exhaust_min_level=40)

    found = [f for f in runtime.workflow.validate(sheet) if f.code == "level_below_minimum"]
    assert found and all(f.blocking for f in found)
    assert {f.params["channel"] for f in found} == {"exhaust"}


# --- a refused renewing handback changes nothing -------------------------------------------------


async def manual_stage(runtime: Runtime, **fields) -> None:
    """Designed, approved, started and taken over by the operator."""
    flow = runtime.workflow
    project = flow.create_project("lettuce light series", operator(runtime))
    protocol = make_protocol(project_id=project)
    flow.save_protocol(protocol, operator(runtime))
    round_id = flow.create_round(project, protocol.id, operator(runtime))
    defaults = {
        "id": f"sheet-{STAGE}",
        "project_id": project,
        "experiment_id": EXPERIMENT,
        "stage_id": STAGE,
        "protocol_id": protocol.id,
        "protocol_version": protocol.version,
        "timed_actions": SCHEDULE,
        "duration_seconds": 600,
        "sampling": SamplingPlan(interval_seconds=60, max_gap_seconds=120),
    }
    sheet = make_run_sheet(**{**defaults, **fields})
    findings = flow.submit_run_sheet(round_id, sheet, Actor(kind="model", id="planner"))
    assert not [f for f in findings if f.blocking], findings
    flow.approve(STAGE, operator(runtime))
    await flow.start_stage(STAGE, operator(runtime))
    await runtime.bridge.request("getDevSta")
    await flow.takeover(STAGE, operator(runtime))
    assert flow.stage(STAGE).state.value == "manual"


def snapshot(runtime: Runtime) -> dict:
    flow = runtime.workflow
    stage = flow.stage(STAGE)
    return {
        "state": stage.state.value,
        "manual_right": stage.manual_right,
        "history": [row["event"] for row in flow.history(STAGE)],
        "interventions": [row["kind"] for row in flow.interventions(EXPERIMENT)],
        "archived": [item["kind"] for item in runtime.archive.interventions(EXPERIMENT)],
    }


async def refused_renewal(runtime: Runtime, before: dict, new_version: str) -> Denied:
    with pytest.raises(Denied) as caught:
        await runtime.workflow.handback(
            STAGE, operator(runtime), accept_as_intervention=True, renew_approval=True
        )
    assert snapshot(runtime) == before
    approvals = runtime.workflow.approvals(STAGE)
    assert [a for a in approvals if a.capability_version == new_version] == []
    assert runtime.workflow.current_approval(STAGE) is None
    return caught.value


async def test_a_renewal_refused_by_a_level_finding_changes_nothing(runtime):
    runtime.control.approve_safety(make_safety(), OPERATOR)
    await manual_stage(runtime)
    before = snapshot(runtime)
    assert before["interventions"] == ["takeover"]

    change_capabilities(runtime, exhaust_min_level=40)  # the sheet's exhaust 30 is now too low
    assert runtime.workflow.renewable_approval(STAGE) is None

    refused = await refused_renewal(runtime, before, runtime.control.capabilities().version)

    assert refused.reason == "capabilities_changed"
    assert refused.params.get("renewable") is False


async def test_a_renewal_refused_by_a_safety_conflict_changes_nothing(runtime):
    """The sheet passed under the configuration in force when it started; one approved later
    contradicts it, and the device change alone would have been renewable."""
    runtime.control.approve_safety(make_safety(rules=()), OPERATOR)
    quick = SamplingPlan(interval_seconds=10, max_gap_seconds=120)  # within the rule's validity
    await manual_stage(runtime, feedback_rules=(warm_light(),), sampling=quick)
    before = snapshot(runtime)

    change_capabilities(runtime, max_pump_seconds=120)  # no step of the sheet is affected
    assert runtime.workflow.renewable_approval(STAGE) is not None

    runtime.control.approve_safety(make_safety(version=2), OPERATOR)
    assert "safety_conflict" in blocking(runtime, runtime.workflow.stage(STAGE).run_sheet)
    assert runtime.workflow.renewable_approval(STAGE) is None

    refused = await refused_renewal(runtime, before, runtime.control.capabilities().version)

    assert refused.reason == "capabilities_changed"
    assert refused.params.get("renewable") is False
    assert RENEWED not in before["interventions"]
