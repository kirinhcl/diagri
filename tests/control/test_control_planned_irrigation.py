"""A planned irrigation: a run sheet's irrigation task, started by the operator under the stage
right while the stage keeps running. Every other irrigation check still applies."""

import asyncio
import time

import pytest
from test_control_interlock import PUMP_SECONDS

from growbridge.archive.models import ActionState, Channel
from growbridge.ports import Denied

HOSTED = (Channel.LIGHT, Channel.PUMP)  # the workflow grants every host-controlled channel


def planned(rig, number, stage_id="stage-1", request_id=None):
    return rig.request(number, Channel.PUMP, 1, request_id, stage_id=stage_id, operator="alice")


async def test_a_planned_irrigation_runs_under_the_stage_right_and_switches_off(rig):
    stage = rig.stage_right(channels=HOSTED)

    record = await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS, planned=True)

    assert record.state is ActionState.CONFIRMED and record.right_number == stage
    assert [c["params"]["O4"]["mOnOff"] for c in rig.writes()] == [1, 0]
    assert rig.service.interlocked() is False and rig.service.irrigating() is False


async def test_the_stage_right_still_cannot_irrigate_unless_it_is_planned(rig):
    stage = rig.stage_right(channels=HOSTED)

    with pytest.raises(Denied) as error:
        await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS)

    assert error.value.code == "right_invalid" and rig.writes() == []


async def test_a_planned_irrigation_must_name_the_rights_own_stage(rig):
    stage = rig.stage_right(channels=HOSTED)

    for request in (planned(rig, stage, stage_id="stage-2"), planned(rig, stage, stage_id=None)):
        with pytest.raises(Denied):
            await rig.service.irrigate(request, PUMP_SECONDS, planned=True)

    assert rig.writes() == []


async def test_a_planned_irrigation_keeps_the_time_limit_and_the_cooldown(rig, settings):
    stage = rig.stage_right(channels=HOSTED)
    too_long = settings.max_pump_seconds + 1

    with pytest.raises(Denied) as error:
        await rig.service.irrigate(planned(rig, stage), too_long, planned=True)
    assert error.value.code == "scope"

    await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS, planned=True)
    if settings.pump_cooldown_seconds > 0:
        with pytest.raises(Denied) as error:
            await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS, planned=True)
        assert error.value.code == "cooldown"


async def test_a_planned_request_id_cannot_be_replayed_as_another_kind_of_run(rig):
    stage = rig.stage_right(channels=HOSTED)
    request = planned(rig, stage, request_id="planned-1")
    await rig.service.irrigate(request, PUMP_SECONDS, planned=True)

    with pytest.raises(Denied) as error:
        await rig.service.irrigate(request, PUMP_SECONDS)

    assert error.value.code == "request_id_reused"


async def test_a_full_run_records_the_seconds_it_ran(rig):
    stage = rig.stage_right(channels=HOSTED)

    record = await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS, planned=True)

    assert PUMP_SECONDS <= record.ran_seconds < PUMP_SECONDS + 1.0  # measured, not assumed
    assert record.ended_early is None


async def _cut_short(rig, stage, end):
    """Start a 2 s planned run, end it once the pump is on, and return the settled record."""
    run = asyncio.create_task(rig.service.irrigate(planned(rig, stage), 2.0, planned=True))
    for _ in range(400):
        await asyncio.sleep(0.005)
        if rig.service.irrigating() and rig.writes():
            break
    await end()
    return await asyncio.wait_for(run, 5)


async def test_a_run_cut_short_by_a_hand_over_says_so_and_how_long_it_ran(rig):
    stage = rig.stage_right(channels=HOSTED)

    record = await _cut_short(rig, stage, lambda: rig.service.handover(stage, "stage paused"))

    assert record.state is ActionState.CONFIRMED  # both writes were confirmed
    assert record.ended_early == "hand-over: stage paused"
    assert 0 <= record.ran_seconds < 2.0


async def test_a_run_cut_short_by_the_pump_off_path_says_so(rig):
    stage = rig.stage_right(channels=HOSTED)

    record = await _cut_short(rig, stage, lambda: rig.service.pump_off(trigger="watchdog"))

    assert record.ended_early == "pump switched off (watchdog)"
    assert 0 <= record.ran_seconds < 2.0


STALL_SECONDS = 0.3


async def test_a_hold_delayed_by_a_stalled_loop_records_the_longer_time(rig):
    stage = rig.stage_right(channels=HOSTED)
    loop = asyncio.get_running_loop()
    write = rig.service.device.write

    async def stalling_write(channel, level):
        outcome = await write(channel, level)
        if channel is Channel.PUMP and level == 1:  # halfway through the hold, the loop stalls
            loop.call_later(PUMP_SECONDS / 2, time.sleep, STALL_SECONDS)
        return outcome

    rig.service.device.write = stalling_write
    record = await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS, planned=True)

    assert record.ran_seconds >= STALL_SECONDS  # the pump stayed on until the loop woke up
    assert record.ended_early is None
    assert [c["params"]["O4"]["mOnOff"] for c in rig.writes()] == [1, 0]
    assert rig.service.interlocked() is False


LATE_POLL_SECONDS = 0.025  # longer than the hold: a runner slow between loop iterations


@pytest.mark.parametrize("late_poll", [0.0, LATE_POLL_SECONDS])
async def test_an_early_end_after_a_stalled_loop_records_the_longer_time(rig, late_poll):
    stage = rig.stage_right(channels=HOSTED)
    loop = asyncio.get_running_loop()
    hold = rig.service._hold
    select = loop._selector.select

    def late_select(timeout=None):
        time.sleep(late_poll)  # every loop iteration starts late
        return select(timeout)

    async def stalling_hold(cycle, seconds):
        wait = cycle.wait

        async def stalled_wait():
            # The hold's timeout is set and has not run: in this same task step the loop
            # stalls past it and the cycle ends, so the wait returns without suspending and
            # the hold leaves as an early end, cancelling its timer, however slow the loop.
            time.sleep(STALL_SECONDS)  # longer than the whole hold
            rig.service._end_cycle("ended after a stall")
            return await wait()

        cycle.wait = stalled_wait
        return await hold(cycle, seconds)

    rig.service._hold = stalling_hold
    loop._selector.select = late_select
    try:
        record = await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS, planned=True)
    finally:
        loop._selector.select = select

    assert record.ended_early == "ended after a stall"
    assert record.ran_seconds >= STALL_SECONDS  # measured, not capped at the requested seconds
    assert [c["params"]["O4"]["mOnOff"] for c in rig.writes()] == [1, 0]
    assert rig.service.interlocked() is False


DEADLINE_MARGIN = 0.005  # puts the end's timer strictly after the hold's own deadline


@pytest.mark.parametrize("late_poll", [0.0, LATE_POLL_SECONDS])
@pytest.mark.parametrize("end_first", [True, False], ids=["end-first", "timeout-first"])
async def test_an_end_handled_at_the_holds_deadline_records_a_full_run(rig, end_first, late_poll):
    stage = rig.stage_right(channels=HOSTED)
    loop = asyncio.get_running_loop()
    hold = rig.service._hold
    select = loop._selector.select
    reason = "ended at the deadline"

    def late_select(timeout=None):
        time.sleep(late_poll)  # every loop iteration starts late
        return select(timeout)

    def end():
        rig.service._end_cycle(reason)

    async def deadline_hold(cycle, seconds):
        wait = cycle.wait

        async def wait_at_the_deadline():
            # The hold's timeout is set. Queue the end so that the next loop pass handles it
            # together with the expired timeout: either as ready work ahead of the timers
            # (end first) or as a timer due just after the hold's deadline (timeout first).
            # Then block past both, so neither runs before the task suspends.
            if end_first:
                loop.call_soon(end)
            else:
                loop.call_at(loop.time() + seconds + DEADLINE_MARGIN, end)
            time.sleep(seconds + 2 * DEADLINE_MARGIN + STALL_SECONDS)
            return await wait()

        cycle.wait = wait_at_the_deadline
        return await hold(cycle, seconds)

    rig.service._hold = deadline_hold
    loop._selector.select = late_select
    try:
        record = await rig.service.irrigate(planned(rig, stage), PUMP_SECONDS, planned=True)
    finally:
        loop._selector.select = select

    assert rig.service._cycle_ended is not None and rig.service._cycle_ended[0] == reason
    assert record.state is ActionState.CONFIRMED
    assert record.ended_early is None  # the timeout won: the pump ran the full time
    assert record.ran_seconds >= PUMP_SECONDS + STALL_SECONDS
    assert [c["params"]["O4"]["mOnOff"] for c in rig.writes()] == [1, 0]
    assert rig.service.interlocked() is False and rig.service.irrigating() is False
