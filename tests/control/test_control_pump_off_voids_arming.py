"""A pump-off (a pump-off command, ``pump_off()`` from the interlock or the watchdog) or a
protection write that comes while an accepted irrigation still waits for the edge to arm its
pump-off ends that run: once armed, it is voided, never switches the pump on, and the edge's
pump-off is dropped again. An arm the edge refuses is still refused with no intent and no write.

The arm is held on an event, so the stop lands while the run waits for it; the tests synchronise
on events, never on sleeps. The same case on an edge session is in test_control_edge_guard.py.
"""

import asyncio

import pytest
from test_control_pump_off_voids_waiting import (
    LONG,
    pump_writes,
    stop_by_interlock,
    stop_by_protection,
    stop_by_pump_off_command,
    stop_by_watchdog,
)
from test_control_pump_off_voids_waiting import (
    long_runs_allowed as long_runs_allowed,  # noqa: F401  (autouse fixture)
)

from growbridge.archive.models import ActionState, Channel, RuleAction
from growbridge.control import refusals
from growbridge.ports import Denied
from growbridge.sim.fixtures import make_safety


def hold_arm(rig, refuse=False):
    """``guard.arm`` waits for the returned ``release`` once ``arming`` is set, then arms (or,
    with ``refuse``, the first arm is refused as by the edge); ``ended`` lists each
    ``guard.end`` as ``keep``."""
    arming, release, ended = asyncio.Event(), asyncio.Event(), []
    arm, end = rig.service.guard.arm, rig.service.guard.end
    refusing = [refuse]

    async def held(request_id, device_id):
        arming.set()
        await release.wait()
        if refusing.pop() if refusing else False:
            raise refusals.edge_guard_unavailable()
        await arm(request_id, device_id)

    async def spied(request_id, keep):
        ended.append(keep)
        await end(request_id, keep=keep)

    rig.service.guard.arm, rig.service.guard.end = held, spied
    return arming, release, ended


def start_run(rig, number, request_id="pump", seconds=LONG):
    request = rig.request(number, Channel.PUMP, 1, request_id)
    return asyncio.create_task(rig.service.irrigate(request, seconds))


async def stop_by_pump_protection(rig, number):
    """A protection write on the pump itself: with no intent yet there is nothing for it to
    supersede, so the run ends as for any other protection write."""
    pump_off = RuleAction(channel=Channel.PUMP, level=0)
    rule = make_safety().rules[0].model_copy(update={"action": pump_off})
    rig.service.approve_safety(make_safety(rules=(rule,)), "alice")
    protection = rig.service.protection_right()
    request = rig.request(protection, Channel.PUMP, 0, "protect")
    return asyncio.create_task(rig.service.submit(request))


@pytest.mark.parametrize(
    ("stop", "end_code"),
    [
        (stop_by_pump_off_command, "pump_off_command"),
        (stop_by_interlock, "pump_off_interlock"),
        (stop_by_watchdog, "pump_off_watchdog"),
        (stop_by_protection, "protection_write"),
        (stop_by_pump_protection, "protection_write"),
    ],
)
async def test_a_pump_off_while_the_edge_arms_voids_the_run(rig, stop, end_code):
    number = rig.manual_right()
    arming, release, ended = hold_arm(rig)
    caller = start_run(rig, number)
    await arming.wait()
    assert rig.service.receipt("pump") is None  # no intent before the arm

    await (await stop(rig, number))  # the pump-off does not wait for the arm
    release.set()
    record = await caller
    await rig.service.irrigation_ended()

    assert record.state is ActionState.VOID
    assert (record.error_code, record.error_params) == ("void_cycle_ended", {"end_code": end_code})
    assert 1 not in pump_writes(rig)  # the pump was never switched on
    assert ended == [False]  # the edge's pump-off is dropped
    assert rig.service.irrigating() is False and rig.service.interlocked() is False


async def retry_runs(rig, number, ended):
    """The failed attempt left nothing behind: the same request id now runs in full."""
    record = await start_run(rig, number, seconds=0.02)
    assert record.state is ActionState.CONFIRMED
    assert ended == [False]  # only the retry's own guard was ended


async def test_an_arm_refused_after_a_pump_off_leaves_nothing_behind(rig):
    number = rig.manual_right()
    arming, release, ended = hold_arm(rig, refuse=True)
    caller = start_run(rig, number)
    await arming.wait()

    await (await stop_by_pump_off_command(rig, number))
    release.set()
    with pytest.raises(Denied) as refused:
        await caller

    assert refused.value.reason == "edge_guard_unavailable"
    assert rig.service.receipt("pump") is None and pump_writes(rig) == [0]  # no intent
    assert ended == []  # no guard end for an arm that failed
    await retry_runs(rig, number, ended)
    assert pump_writes(rig) == [0, 1, 0]


async def test_a_caller_cancelled_while_the_edge_arms_leaves_nothing_behind(rig):
    number = rig.manual_right()
    arming, release, ended = hold_arm(rig)
    caller = start_run(rig, number)
    await arming.wait()

    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert rig.service.receipt("pump") is None and pump_writes(rig) == []  # no intent
    assert ended == []  # no guard end for an arm that never finished
    release.set()
    await retry_runs(rig, number, ended)
    assert pump_writes(rig) == [1, 0]


async def test_the_same_request_sent_again_while_the_edge_arms_is_refused(rig):
    """The second call must not replace the first run, or a pump-off could no longer end it."""
    number = rig.manual_right()
    arming, release, _ = hold_arm(rig)
    first = start_run(rig, number)
    await arming.wait()

    with pytest.raises(Denied) as refused:
        await start_run(rig, number)
    await (await stop_by_pump_off_command(rig, number))
    release.set()
    record = await first

    assert refused.value.reason == "irrigation_running"
    assert (record.state, record.error_code) == (ActionState.VOID, "void_cycle_ended")
    assert pump_writes(rig) == [0]


async def test_a_run_armed_after_an_earlier_pump_off_still_runs(rig):
    """Only a pump-off that comes during the arm ends the run; one before it does not."""
    number = rig.manual_right()
    await (await stop_by_pump_off_command(rig, number))
    arming, release, _ = hold_arm(rig)
    caller = start_run(rig, number, seconds=0.02)
    await arming.wait()
    release.set()

    record = await caller

    assert record.state is ActionState.CONFIRMED
    assert pump_writes(rig) == [0, 1, 0]
