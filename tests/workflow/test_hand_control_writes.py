"""Hand writes: under the caller's hand session, or under the stage the caller took over."""

import pytest
from device_test_support import calls
from hand_support import make_hand_rig

from growbridge.archive.models import Channel, RightKind
from growbridge.control import refusals
from growbridge.ports import ActionRequest, Denied, RightScope
from growbridge.sim.control import WritingFakeControl
from growbridge.sim.fixtures import DEVICE
from growbridge.workflow.operator_pump_off import OperatorPumpOff


@pytest.fixture
def control(clock):
    return WritingFakeControl(clock)


@pytest.fixture
def rig(world):
    return make_hand_rig(world)


@pytest.fixture
async def session(rig):
    return await rig.hand.take("gh-01", rig.people.alice)


def pump_off(rig) -> OperatorPumpOff:
    world, access = rig.world, rig.people.access
    return OperatorPumpOff(rig.control, world.svc.store, world.clock, DEVICE, access, rig.hand)


async def refused(write) -> Denied:
    with pytest.raises(Denied) as error:
        await write
    return error.value


async def test_a_level_write_carries_the_session(rig, session):
    alice = rig.people.alice

    record = await rig.hand.set_level("gh-01", Channel.LIGHT, 40, "r-1", " dim ", alice)

    assert record.trigger == f"hand:{session.session_id}: dim"
    assert (record.right_number, record.right_kind) == (session.right_number, RightKind.HAND)
    assert (record.operator, record.stage_id, record.experiment_id) == ("alice", None, None)
    assert rig.control.levels[Channel.LIGHT] == 40
    assert [action.request_id for action in rig.hand.recent_actions(session.session_id)] == ["r-1"]


async def test_a_write_without_a_note_names_only_the_session(rig, session):
    record = await rig.hand.set_level("gh-01", Channel.FAN, 3, "r-1", "", rig.people.alice)

    assert record.trigger == f"hand:{session.session_id}"


async def test_an_outlet_write_names_the_outlet(rig, session):
    record = await rig.hand.switch_outlet("gh-01", 2, True, "r-2", "", rig.people.alice)

    assert (record.outlet, record.channel, record.planned_level) == (2, Channel.EXHAUST, 1)
    assert rig.control.outlet_states == {2: True}


@pytest.mark.parametrize(("number", "role"), [(1, "with_light"), (4, "pump"), (5, "none")])
async def test_outlets_not_switched_by_hand_are_refused(rig, session, number, role):
    write = rig.hand.switch_outlet("gh-01", number, False, "r-3", "", rig.people.alice)

    error = await refused(write)

    assert error.reason == "outlet_not_switchable"
    assert error.params == {"outlet": number, "role": role}
    assert calls(rig, "submit") == []


async def test_a_protected_channel_is_refused(rig, session):
    alice = rig.people.alice
    rig.hand.protected = lambda: frozenset({Channel.EXHAUST, Channel.PUMP})

    errors = [
        await refused(rig.hand.set_level("gh-01", Channel.EXHAUST, 50, "r-4", "", alice)),
        await refused(rig.hand.switch_outlet("gh-01", 2, False, "r-5", "", alice)),
        await refused(rig.hand.run_pump("gh-01", 2, "r-6", "", alice)),
    ]

    assert [(error.reason, error.params["channel"]) for error in errors] == [
        ("devices_protected", "exhaust"),
        ("devices_protected", "exhaust"),
        ("devices_protected", "pump"),
    ]
    assert calls(rig, "submit") == [] and calls(rig, "irrigate") == []
    await rig.hand.set_level("gh-01", Channel.LIGHT, 10, "r-7", "", alice)  # light is free


async def test_pump_off_is_never_refused_for_protection(rig, session):
    rig.hand.protected = lambda: frozenset({Channel.PUMP})

    await pump_off(rig).press("r-8", rig.people.alice)

    assert [entry[1] for entry in calls(rig, "operator_pump_off")] == ["r-8"]


async def test_without_a_session_writes_are_refused(rig):
    alice = rig.people.alice

    error = await refused(rig.hand.set_level("gh-01", Channel.LIGHT, 40, "r-1", "", alice))

    assert (error.reason, error.params) == ("hand_not_taken", {"greenhouse_id": "gh-01"})
    assert rig.hand.refusal("gh-01", alice).reason == "hand_not_taken"


async def test_a_write_after_hand_back_is_refused(rig, session):
    alice = rig.people.alice
    await rig.hand.back("gh-01", alice)

    error = await refused(rig.hand.switch_outlet("gh-01", 2, True, "r-1", "", alice))

    assert error.reason == "hand_not_taken"
    assert calls(rig, "submit") == []


async def test_a_takeover_writes_under_the_stage(rig):
    alice = rig.people.alice
    await rig.people.running()
    await rig.world.svc.takeover("stage-1", alice)
    stage = rig.world.svc.store.stage("stage-1")

    record = await rig.hand.set_level("gh-01", Channel.FAN, 5, "r-9", "check fan", alice)

    assert record.right_number == stage.manual_right
    assert (record.stage_id, record.experiment_id) == ("stage-1", stage.experiment_id)
    assert record.trigger == "manual: check fan"
    assert rig.hand.context("gh-01", alice).session_id is None
    assert rig.hand.refusal("gh-01", alice) is None


async def test_a_running_stage_refuses_with_its_id(rig):
    alice = rig.people.alice
    await rig.people.running()

    error = await refused(rig.hand.set_level("gh-01", Channel.LIGHT, 40, "r-1", "", alice))

    assert error.reason == "devices_stage_running"
    assert error.params == {"greenhouse_id": "gh-01", "stage_id": "stage-1"}


async def test_pump_run_uses_irrigate_with_the_seconds(rig, session):
    record = await rig.hand.run_pump("gh-01", 2.5, "r-10", "", rig.people.alice)

    assert [entry[1] for entry in calls(rig, "irrigate")] == [2.5]
    assert (record.channel, record.planned_level) == (Channel.PUMP, 1)
    assert record.trigger == f"hand:{session.session_id}"


async def test_pump_off_writes_level_0(rig, session):
    record = await pump_off(rig).press("r-11", rig.people.alice)

    assert (record.channel, record.planned_level) == (Channel.PUMP, 0)
    assert record.trigger == f"hand:{session.session_id}"


async def test_a_refused_write_leaves_no_trace_in_the_session(rig, session):
    rig.control.refuse["submit"] = Denied(
        "controls_disabled", "simulated", reason="controls_disabled"
    )

    await refused(rig.hand.set_level("gh-01", Channel.LIGHT, 40, "r-12", "", rig.people.alice))

    assert rig.hand.recent_actions(session.session_id) == []


async def another_write(rig, request_id: str) -> None:
    """A write that is not the session's: bob's device test, under its own right."""
    scope = RightScope(device_id=DEVICE, channels=(Channel.LIGHT,))
    right = rig.control.grant(RightKind.TEST, scope, "bob")
    request = ActionRequest(
        request_id=request_id, right_number=right, channel=Channel.LIGHT, level=5, trigger="t"
    )
    await rig.control.submit(request)


async def test_another_writes_request_id_is_not_linked_to_the_session(rig, session):
    await another_write(rig, "theirs")
    rig.control.refuse["submit"] = refusals.request_id_reused("theirs")

    await refused(rig.hand.set_level("gh-01", Channel.LIGHT, 40, "theirs", "", rig.people.alice))

    linked = rig.world.db.query("SELECT request_id FROM hand_control_actions")
    assert [row["request_id"] for row in linked] == []
    assert rig.hand.recent_actions(session.session_id) == []


async def test_recent_actions_show_only_the_sessions_own_writes(rig, session):
    await another_write(rig, "theirs")
    rig.world.db.execute(
        "INSERT INTO hand_control_actions(session_id, request_id, at) VALUES (?, 'theirs', 0)",
        (session.session_id,),
    )

    await rig.hand.set_level("gh-01", Channel.LIGHT, 40, "mine", "", rig.people.alice)

    assert [action.request_id for action in rig.hand.recent_actions(session.session_id)] == ["mine"]
