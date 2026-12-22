"""After a person's pump-off that is not confirmed, the executor repeats the pump-off until its own
is confirmed, with or without a stage (design 2026-12-22-operator-pump-off-always)."""

import pytest

from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.ports import ActionRequest, RightScope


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


PRESSES = pytest.mark.parametrize("press", [by_hand])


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
