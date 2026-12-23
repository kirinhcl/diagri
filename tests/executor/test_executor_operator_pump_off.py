"""After a person's pump-off that is not confirmed, the executor repeats the pump-off until its own
is confirmed, with or without a stage (design 2026-12-22-operator-pump-off-always)."""

import asyncio

import pytest
from executor_helpers import STAGE

from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.ports import ActionRequest, RightScope
from growbridge.workflow.operator_pump_off import OperatorPumpOff


async def by_hand(rig, request_id: str) -> ActionRecord:
    """A pump-off under a hand right."""
    scope = RightScope(device_id="SIMULATED", channels=(Channel.PUMP,))
    request = ActionRequest(
        request_id=request_id,
        right_number=rig.control.grant(RightKind.HAND, scope, operator="alice"),
        channel=Channel.PUMP,
        level=0,
        trigger="test",
        operator="alice",
    )
    return await rig.control.submit(request)


async def by_button(rig, request_id: str) -> ActionRecord:
    """The operator's pump-off, which needs no write right."""
    off = OperatorPumpOff(rig.control, rig.svc.store, rig.clock, "SIMULATED", None, None)
    return await off.press(request_id, rig.op)


PRESSES = pytest.mark.parametrize("press", [by_hand, by_button])


def executors(rig) -> list[bool]:
    """Whether each pump-off the executor sent was confirmed, in order."""
    events = rig.control.ledger.events("pump_off")
    return [event["confirmed"] for event in events if event["trigger"] == "interlock"]


def pump_on(rig) -> None:
    rig.sim.external_change("outlet", "O4", mOnOff=1)


async def failed_press(rig, press, request_id: str = "off") -> None:
    rig.sim.fail_off = True
    record = await press(rig, request_id)
    assert record.state is ActionState.UNKNOWN and rig.control.interlocked()


async def second(rig) -> None:
    await rig.pass_time(1)
    await rig.tick()


# --- no stage ------------------------------------------------------------------------------------


@PRESSES
async def test_without_a_stage_the_next_tick_repeats_it_and_clears(rig, press):
    pump_on(rig)
    await failed_press(rig, press)
    rig.sim.fail_off = False

    await second(rig)

    assert executors(rig) == [True]
    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0
    assert not rig.control.interlocked() and rig.control.unsettled_actions() == ()


@PRESSES
async def test_without_a_stage_it_is_repeated_until_one_is_confirmed(rig, press):
    await failed_press(rig, press)

    for _ in range(3):
        await second(rig)
    assert executors(rig) == [False, False, False] and rig.control.interlocked()
    rig.sim.fail_off = False
    await second(rig)
    await second(rig)

    assert executors(rig) == [False, False, False, True]
    assert not rig.control.interlocked()


@PRESSES
async def test_the_interlock_stays_while_the_old_path_is_not_confirmed_stopped(rig, press):
    rig.sim.halt_confirmed = False
    assert await rig.control.confirm_transport_stopped() is False
    await failed_press(rig, press)
    rig.sim.fail_off = False

    await second(rig)

    assert executors(rig) == [True]
    assert rig.control.interlocked()
    assert [record.request_id for record in rig.control.unsettled_actions()] == ["off"]


async def test_without_a_link_it_waits_and_goes_on_once_connected(rig):
    await failed_press(rig, by_button)
    rig.sim.fail_off = False
    rig.sim.drop(refuse_connect=True)
    await rig.tick()
    assert executors(rig) == [] and rig.control.interlocked()

    rig.sim.restore()
    async with asyncio.timeout(10):
        while not (rig.control.connected() and rig.control.pump_reading().mono):
            await asyncio.sleep(0.01)
    await rig.tick()

    assert executors(rig) == [True] and not rig.control.interlocked()


# --- a running stage -----------------------------------------------------------------------------


async def test_a_confirmed_press_leaves_the_stage_running(rig):
    await rig.start()
    await second(rig)
    pump_on(rig)

    record = await by_button(rig, "off")
    await second(rig)

    assert record.state is ActionState.CONFIRMED and record.stage_id == STAGE
    assert rig.state() == "running" and executors(rig) == []


async def test_a_failed_press_the_executor_makes_good_leaves_the_schedule_running(rig):
    await rig.start()
    await second(rig)
    right = rig.svc.stage(STAGE).right_number
    await failed_press(rig, by_button)
    assert rig.state() == "running"  # the press alone moves no stage
    rig.sim.fail_off = False

    await second(rig)
    assert executors(rig) == [True] and not rig.control.interlocked()
    assert rig.state() == "running" and rig.svc.stage(STAGE).right_number == right
    rig.sim.external_change("device", "light", mLevel=5)
    await second(rig)  # the schedule is looked after again: the change on the panel is seen

    assert rig.state() == "paused"


async def test_when_the_executors_fails_too_the_stage_goes_to_recovery_check(rig):
    await rig.start()
    await second(rig)
    await failed_press(rig, by_button)

    await second(rig)
    assert executors(rig) == [False] and rig.state() == "recovery_check"
    pump_on(rig)
    rig.sim.fail_off = False
    record = await by_button(rig, "off-2")  # a person can still switch it off here
    assert record.state is ActionState.CONFIRMED and record.stage_id == STAGE
    assert rig.state() == "recovery_check" and rig.control.interlocked()
    assert (await rig.svc.try_exit_recovery(STAGE)).state.value == "recovery_check"

    await second(rig)
    assert executors(rig) == [False, True] and not rig.control.interlocked()
    assert (await rig.svc.try_exit_recovery(STAGE)).state.value == "paused"  # a person resumes it
    assert not rig.svc.pump_off_cleared({"at": rig.clock.now()})
