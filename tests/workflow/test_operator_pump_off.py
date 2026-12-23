"""An operator's pump-off in every state: who may press, what its record says, and that nothing but
the pump changes (design 2026-12-22-operator-pump-off-always)."""

import asyncio

import pytest
from device_test_support import calls
from hand_support import make_hand_rig

from growbridge.archive.models import Channel
from growbridge.ports import Actor, Denied, StageEventKind
from growbridge.sim.control import WritingFakeControl
from growbridge.sim.fixtures import DEVICE
from growbridge.workflow.operator_pump_off import OperatorPumpOff


@pytest.fixture
def control(clock):
    return WritingFakeControl(clock)


@pytest.fixture
def rig(world):
    rig = make_hand_rig(world)
    world.svc.hand_control = rig.people.locks.hand = rig.tests.hand = rig.hand
    store, access = world.svc.store, rig.people.access
    rig.off = OperatorPumpOff(world.control, store, world.clock, DEVICE, access, rig.hand)
    return rig


def sent(rig) -> list[str]:
    return [entry[1] for entry in calls(rig, "operator_pump_off")]


def facts(rig) -> tuple:
    """What a press must leave alone: the stage, the rights, and the hand session."""
    stage = rig.world.svc.store.last_started_on(DEVICE)
    granted = (tuple(rig.control.grants), tuple(rig.control.handovers))
    return stage, granted, rig.hand.open_session(DEVICE)


# --- every state ---------------------------------------------------------------------------------


async def idle(rig) -> None:
    pass


async def waiting_for_review(rig) -> None:
    rig.people.pending()


async def running(rig) -> None:
    await rig.people.running()


async def paused(rig) -> None:
    await rig.people.running()
    await rig.world.svc.pause_stage("stage-1", rig.people.alice, "test")


async def taken_over(rig) -> None:
    await rig.people.running()
    await rig.world.svc.takeover("stage-1", rig.people.alice)


async def recovering(rig) -> None:
    await rig.people.running()
    await rig.world.report(StageEventKind.PUMP_OFF_UNCONFIRMED)
    assert rig.world.state() == "recovery_check"


async def recovering_from_takeover(rig) -> None:
    await taken_over(rig)
    await rig.world.report(StageEventKind.PUMP_OFF_UNCONFIRMED)
    assert rig.world.state() == "recovery_check"


async def stopped(rig) -> None:
    await rig.people.running()
    await rig.world.svc.stop_stage("stage-1", rig.people.alice)


@pytest.mark.parametrize(
    ("state", "trigger", "stage_id"),
    [
        (idle, "operator", None),
        (waiting_for_review, "operator", None),
        (running, "operator", "stage-1"),
        (paused, "operator", "stage-1"),
        (taken_over, "manual", "stage-1"),
        (recovering, "operator", "stage-1"),
        (recovering_from_takeover, "operator", "stage-1"),
        (stopped, "operator", None),
    ],
)
async def test_it_is_sent_in_every_state_and_changes_none(rig, state, trigger, stage_id):
    await state(rig)
    before = facts(rig)

    record = await rig.off.press("off-1", rig.people.alice)

    assert sent(rig) == ["off-1"] and calls(rig, "submit") == []
    assert (record.channel, record.planned_level) == (Channel.PUMP, 0)
    assert (record.right_number, record.operator) == (0, "alice")
    assert (record.trigger, record.stage_id) == (trigger, stage_id)
    assert record.experiment_id == (None if stage_id is None else "experiment-stage-1")
    assert facts(rig) == before


@pytest.mark.parametrize("state", [idle, running, paused, recovering])
async def test_one_that_is_not_confirmed_changes_no_state_either(rig, state):
    await state(rig)
    rig.control.not_taken = True
    before = facts(rig)

    record = await rig.off.press("off-1", rig.people.alice)

    assert record.state.value == "failed" and rig.control.interlocked()
    assert facts(rig) == before


async def test_a_running_device_test_does_not_hold_it_back(rig):
    rig.sleeper.gate = asyncio.Event()
    test = asyncio.create_task(rig.tests.run("gh-01", Channel.LIGHT, rig.people.alice))
    while not rig.sleeper.calls:
        await asyncio.sleep(0)

    record = await rig.off.press("off-1", rig.people.alice)
    rig.sleeper.gate.set()
    await test

    assert record.trigger == "operator" and sent(rig) == ["off-1"]
    assert rig.tests.running(DEVICE) is None and rig.tests.unsettled(DEVICE) is None


# --- a hand session ------------------------------------------------------------------------------


async def test_in_a_hand_session_it_is_listed_among_its_writes(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    record = await rig.off.press("off-1", rig.people.alice)

    assert record.trigger == f"hand:{session.session_id}" and record.right_number == 0
    listed = rig.hand.recent_actions(session.session_id)
    assert [action.request_id for action in listed] == ["off-1"]
    assert rig.hand.open_session(DEVICE) == session


async def test_an_administrators_press_is_not_listed_in_the_holders_session(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    record = await rig.off.press("off-1", rig.people.root)

    assert (record.trigger, record.operator) == ("operator", "root")
    assert rig.hand.recent_actions(session.session_id) == []


async def test_a_refused_one_is_not_listed(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)
    rig.control.refuse["operator_pump_off"] = Denied(
        "controls_disabled", "simulated", reason="controls_disabled"
    )

    with pytest.raises(Denied):
        await rig.off.press("off-1", rig.people.alice)

    assert rig.hand.recent_actions(session.session_id) == []
    assert rig.world.db.query("SELECT request_id FROM hand_control_actions") == []


# --- who -----------------------------------------------------------------------------------------


async def test_another_operator_is_refused(rig):
    with pytest.raises(Denied) as error:
        await rig.off.press("off-1", rig.people.bob)

    assert (error.value.code, error.value.reason) == (
        "not_lock_holder",
        "local_greenhouse_not_held",
    )
    assert sent(rig) == []


async def test_an_administrator_may(rig):
    await rig.people.running()

    record = await rig.off.press("off-1", rig.people.root)

    assert (record.operator, record.stage_id) == ("root", "stage-1")


@pytest.mark.parametrize("kind", ["model", "workflow", "observer", "probe"])
async def test_no_identity_but_an_operator_may(rig, kind):
    actor = Actor(kind=kind, id="alice", role="admin", reauth_at=rig.world.clock.now())

    for press in (rig.off.press("off-1", actor), rig.off.press_in("gh-01", "off-2", actor)):
        with pytest.raises(Denied) as error:
            await press
        expected = "model_role" if kind == "model" else "not_operator"
        assert error.value.code == expected
    assert sent(rig) == []


async def test_with_one_operator_any_signed_in_operator_may(world):
    off = OperatorPumpOff(world.control, world.svc.store, world.clock, DEVICE, None, None)
    await world.running()

    record = await off.press("off-1", world.op)

    assert (record.operator, record.trigger, record.stage_id) == ("op-1", "operator", "stage-1")


async def test_no_recent_authentication_is_asked_for(rig):
    alice = rig.people.alice.model_copy(update={"reauth_at": None})

    assert (await rig.off.press("off-1", alice)).operator == "alice"


# --- by greenhouse -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["alice", "root"])
async def test_by_greenhouse_the_holder_and_an_administrator_may(rig, name):
    actor = getattr(rig.people, name)

    assert (await rig.off.press_in("gh-01", "off-1", actor)).operator == name


async def test_by_greenhouse_another_operator_is_refused(rig):
    with pytest.raises(Denied) as error:
        await rig.off.press_in("gh-01", "off-1", rig.people.bob)

    assert error.value.reason == "greenhouse_not_held" and sent(rig) == []


@pytest.mark.parametrize("name", ["alice", "root"])
async def test_a_greenhouse_another_installation_drives_is_refused(rig, name):
    with pytest.raises(Denied) as error:
        await rig.off.press_in("gh-02", "off-1", getattr(rig.people, name))

    assert error.value.reason == "devices_not_local" and sent(rig) == []


# --- the context cannot be read ------------------------------------------------------------------


async def test_it_is_sent_without_context_when_that_cannot_be_read(rig, monkeypatch, caplog):
    await rig.hand.take("gh-01", rig.people.alice)

    def broken(device_id):
        raise RuntimeError("disk full")

    monkeypatch.setattr(rig.world.svc.store, "last_started_on", broken)
    monkeypatch.setattr(rig.hand, "open_session", broken)

    record = await rig.off.press("off-1", rig.people.alice)

    assert (record.trigger, record.stage_id, record.operator) == ("operator", None, "alice")
    assert "disk full" in caplog.text


async def test_it_is_sent_when_it_cannot_be_listed_in_the_session(rig, monkeypatch, caplog):
    session = await rig.hand.take("gh-01", rig.people.alice)

    def broken(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(rig.hand, "link", broken)

    record = await rig.off.press("off-1", rig.people.alice)

    assert record.trigger == f"hand:{session.session_id}" and sent(rig) == ["off-1"]
    assert "disk full" in caplog.text
