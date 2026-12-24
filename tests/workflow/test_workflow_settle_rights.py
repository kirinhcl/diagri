"""The rights step on the simulated control port: which rights somebody names, what happens to a
stage that names a dead one, and when care comes back. It never grants anything itself.

What the device receives is tested on the real runtime in ``tests/test_runtime_settle_rights.py``.
"""

import asyncio
import sqlite3

import pytest
from device_test_support import calls
from hand_support import make_hand_rig

from growbridge.archive.models import Channel, RightKind
from growbridge.ports import Denied, RightScope
from growbridge.ports import StageEventKind as Kind
from growbridge.sim.control import WritingFakeControl
from growbridge.sim.fixtures import DEVICE
from growbridge.workflow.settle_rights import SettleRights

SCOPE = RightScope(device_id=DEVICE, channels=(Channel.LIGHT,))


@pytest.fixture
def control(clock) -> WritingFakeControl:
    return WritingFakeControl(clock)


@pytest.fixture
def settle(world):
    """``settle(times)`` runs the step; no call of it may grant a right."""
    step = SettleRights()

    async def run(times: int = 1) -> None:
        for _ in range(times):
            granted = len(world.control.grants)
            await step.step(world.svc)
            assert len(world.control.grants) == granted

    return run


@pytest.fixture
def rig(world):
    made = make_hand_rig(world)
    world.svc.hand_control = made.hand
    return made


def stage(world, stage_id="stage-1"):
    return world.svc.store.stage(stage_id)


def last_event(world) -> str:
    return world.svc.history("stage-1")[-1]["event"]


# --- a right nobody names ----------------------------------------------------------------------


@pytest.mark.parametrize("kind", [k for k in RightKind if k is not RightKind.PROTECTION])
async def test_a_right_nobody_names_is_handed_back(world, settle, kind):
    left = world.control.grant(kind, SCOPE, "alice")

    await settle()

    assert world.control.right(left) is None


async def test_the_protection_right_is_never_handed_back(world, settle):
    right = world.control.grant(RightKind.PROTECTION, SCOPE)

    await settle(3)

    assert world.control.right(right) is not None and world.control.handovers == []


async def test_the_rights_of_a_stage_stay(world, settle):
    await world.running()
    await settle(3)
    row = stage(world)
    assert world.control.right(row.right_number) and world.control.right(row.care_right)
    await world.svc.takeover("stage-1", world.op)
    await settle(3)

    assert world.control.right(stage(world).manual_right) is not None
    assert {reason for _number, reason in world.control.handovers} == {"operator takeover"}


async def test_the_rights_of_idle_care_a_hand_session_and_a_running_test_stay(world, settle, rig):
    rig.idle.restore()
    await settle(3)
    assert world.control.right(rig.idle.right) is not None and world.control.handovers == []
    session = await rig.hand.take("gh-01", rig.people.alice)
    await settle(3)
    assert world.control.right(session.right_number) is not None
    await rig.hand.back("gh-01", rig.people.alice)

    rig.sleeper.gate = asyncio.Event()
    running = asyncio.create_task(rig.tests.run("gh-01", Channel.LIGHT, rig.people.alice))
    while not rig.sleeper.calls:
        await asyncio.sleep(0)
    await settle(3)
    [right] = world.control.live(RightKind.TEST)
    rig.sleeper.gate.set()
    reply = await running

    assert reply["result"] == "restored"
    assert [entry[2] for entry in calls(rig, "submit") + calls(rig, "restore")] == [100, 0]
    assert world.control.right(right) is None


async def test_a_release_that_waits_in_its_hand_over_is_left_alone(world, settle, rig):
    await rig.people.running()
    await world.svc.stop_stage("stage-1", rig.people.alice)
    care = stage(world).care_right
    world.control.handover_gate = asyncio.Event()
    releasing = asyncio.create_task(rig.people.locks.release("gh-01", "alice", plants_removed=True))
    while not calls(rig, "handover_waiting"):
        await asyncio.sleep(0)
    await settle(3)
    await world.svc.restore_care()
    assert stage(world).care_right == care and not releasing.done()
    world.control.handover_gate.set()
    await releasing

    row = stage(world)
    assert row.care_released and row.care_right is None and world.control.right(care) is None


async def test_a_test_another_process_left_running_names_no_right(world, settle, rig):
    left = world.control.grant(RightKind.TEST, SCOPE, "alice")
    world.db.execute(
        "INSERT INTO device_tests(test_id, greenhouse_id, device_id, channel, operator, state,"
        " right_number, started_at) VALUES ('t', 'gh-01', ?, 'light', 'alice', 'running', ?, 0)",
        (DEVICE, left),
    )
    assert rig.tests.rights_in_use() == ()

    await settle()

    assert world.control.right(left) is None


async def test_a_lock_leaves_it_to_a_later_tick_and_another_refusal_fails_the_step(
    world, settle, monkeypatch
):
    left = world.control.grant(RightKind.CARE, SCOPE)
    refusals = [Denied("unsettled", "", reason="ledger_locked"), Denied("state", "")]

    async def refused(number, reason):
        raise refusals.pop(0)

    with monkeypatch.context() as patch:
        patch.setattr(world.control, "handover", refused)
        await settle()
        with pytest.raises(Denied):
            await settle()
    assert world.control.right(left) is not None

    await settle()
    assert world.control.right(left) is None


async def test_it_looks_again_before_each_hand_over(world, settle, monkeypatch):
    """An operation that began during the first hand-over is left alone."""
    first, second = (world.control.grant(RightKind.CARE, SCOPE) for _ in range(2))
    handover = world.control.handover

    async def then_busy(number, reason):
        await handover(number, reason)
        world.control.handing = 1

    monkeypatch.setattr(world.control, "handover", then_busy)
    await settle()

    assert world.control.right(first) is None and world.control.right(second) is not None


@pytest.mark.parametrize("source", ["stages", "hand", "tests", "control"])
async def test_what_cannot_be_read_hands_nothing_back(world, settle, monkeypatch, rig, source):
    left = world.control.grant(RightKind.CARE, SCOPE)
    owner, name = {
        "stages": (world.svc.store, "stages_naming_rights"),
        "hand": (rig.hand, "rights_in_use"),
        "tests": (rig.tests, "rights_in_use"),
        "control": (world.control, "rights_at_rest"),
    }[source]

    def fails():
        raise sqlite3.OperationalError("unreadable")

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, fails)
        with pytest.raises(sqlite3.OperationalError):
            await settle()
    assert world.control.handovers == []

    await settle()
    assert world.control.right(left) is None


# --- a stage that names a dead right -------------------------------------------------------------


async def test_a_running_stage_pauses_after_two_ticks_and_waits_for_a_person(world, settle):
    await world.running()
    world.control.revoked.add(stage(world).right_number)

    await settle()
    assert world.state() == "running"
    await settle()

    row = stage(world)
    assert (row.state.value, row.right_number) == ("paused", None)
    assert last_event(world) == "right_lost" and world.control.right(row.care_right)
    assert world.control.handovers == []
    assert world.svc.auto_resume_reason_for("stage-1") is None
    assert world.svc.pause_cause_for("stage-1") is None
    assert (await world.svc.resume_stage("stage-1", world.op)).state.value == "running"


async def test_a_change_of_the_stage_or_a_busy_tick_starts_the_count_again(world, settle):
    await world.running()
    world.control.revoked.add(stage(world).right_number)

    await settle()
    world.svc.store.update_stage(stage(world), end_pending=False)  # its revision moves on
    await settle()
    assert world.state() == "running"
    world.control.handing = 1
    await settle()
    world.control.handing = 0
    await settle()
    assert world.state() == "running"
    await settle()

    assert world.state() == "paused"


async def test_an_event_reported_again_keeps_its_own_reason(world, settle):
    """The save of an outage's pause failed after its hand-over; the next tick reports it again."""
    await world.running()
    world.control.revoked.add(stage(world).right_number)
    await settle()

    await world.report(Kind.DISCONNECT_AFFECTS)
    await settle(3)

    assert last_event(world) == "disconnect_affects"
    assert world.svc.auto_resume_reason_for("stage-1") == "disconnect_affects"


async def test_both_dead_rights_go_in_one_save(world, settle):
    await world.running()
    row = stage(world)
    world.control.revoked |= {row.right_number, row.care_right}

    await settle(2)

    after = stage(world)
    assert (after.state.value, after.right_number, after.care_right) == ("paused", None, None)
    assert after.rev == row.rev + 1


async def test_a_manual_stage_goes_through_the_recovery_check_to_the_same_operator(world, settle):
    await world.running()
    await world.svc.takeover("stage-1", world.op)
    world.control.revoked.add(stage(world).manual_right)

    await settle(2)
    assert world.state() == "recovery_check" and last_event(world) == "right_lost"
    await world.svc.try_exit_recovery("stage-1")

    row = stage(world)
    assert (row.state.value, row.manual_operator) == ("manual", "op-1")
    assert world.control.right(row.manual_right).operator == "op-1"


# --- care comes back ----------------------------------------------------------------------------


async def without_care(world, settle, state: str) -> None:
    await world.running()
    if state == "paused":
        await world.svc.pause_stage("stage-1", world.op, "look")
    world.control.revoked.add(stage(world).care_right)
    await settle(2)
    assert stage(world).care_right is None and stage(world).state.value == state


@pytest.mark.parametrize("state", ["running", "paused"])
async def test_care_comes_back_to_a_running_and_a_paused_stage(world, settle, state):
    await without_care(world, settle, state)

    await world.svc.restore_care()

    row = stage(world)
    assert row.state.value == state
    levels = world.control.right(row.care_right).levels
    assert {(level.channel, level.level) for level in levels} == {
        (Channel.LIGHT, 60),
        (Channel.LIGHT, 0),
    }


@pytest.mark.parametrize("state", ["running", "paused"])
@pytest.mark.parametrize("why", ["interlock", "old writes", "recovery number", "hand-over"])
async def test_care_waits_for_the_same_conditions_as_before(world, settle, state, why):
    await without_care(world, settle, state)
    if why == "recovery number":
        world.svc.store.update_stage(stage(world), recovery_number=0)
    world.control.interlock = why == "interlock"
    world.control.stopped = why != "old writes"
    world.control.handing = int(why == "hand-over")
    granted = len(world.control.grants)

    await world.svc.restore_care()

    assert stage(world).care_right is None and len(world.control.grants) == granted


@pytest.mark.parametrize("state", ["running", "paused", "manual"])
async def test_a_run_sheet_without_care_and_a_manual_stage_get_none(world, state):
    await world.running(**({} if state == "manual" else {"care_rules": ()}))
    if state == "paused":
        await world.svc.pause_stage("stage-1", world.op, "look")
    elif state == "manual":
        await world.svc.takeover("stage-1", world.op)
    granted = len(world.control.grants)

    await world.svc.restore_care()

    assert stage(world).care_right is None and len(world.control.grants) == granted
