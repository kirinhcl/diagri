"""A pump run ends through the control service when ``serve`` stops, and a caller's cancel ends
it the same way: the pump-off runs in the run's own task, which no request cancel reaches.

The simulated AC5 holds the pump-off write on an event, so the tests can cancel callers and stop
the service while the pump-off is on its way; they synchronise on events, never on sleeps.
"""

import asyncio
import logging

import pytest

from growbridge.archive.models import ActionState, Channel
from growbridge.control.priority_gate import NORMAL
from growbridge.ports import Denied

LONG = 60.0  # a run's requested seconds: every test ends it long before


@pytest.fixture(autouse=True)
def long_runs_allowed(rig):
    rig.bridge.settings = rig.bridge.settings.model_copy(update={"max_pump_seconds": LONG})


async def wait_until(predicate, attempts=400):
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


def pump_writes(rig):
    return [c["params"]["O4"]["mOnOff"] for c in rig.writes() if "O4" in c["params"]]


def hold_pump_off(rig):
    """The pump-off write waits for the returned event; ``held`` is set once it waits."""
    release, held = asyncio.Event(), asyncio.Event()
    original = rig.sim.send

    async def send(command):
        params = command.get("params", {})
        if command["method"] == "setConfigField" and params.get("O4", {}).get("mOnOff") == 0:
            held.set()
            await release.wait()
        await original(command)

    rig.sim.send = send
    return release, held


def spy_guard_end(rig):
    kept: list[bool] = []
    end = rig.service.guard.end

    async def spied(request_id, keep):
        kept.append(keep)
        await end(request_id, keep=keep)

    rig.service.guard.end = spied
    return kept


async def start_run(rig, request_id="pump", seconds=LONG):
    number = rig.manual_right()
    request = rig.request(number, Channel.PUMP, 1, request_id)
    return asyncio.create_task(rig.service.irrigate(request, seconds))


async def pump_is_on(rig, request_id="pump"):
    await wait_until(lambda: rig.service.irrigating() and pump_writes(rig) == [1])
    await wait_until(lambda: rig.service.receipt(request_id).state is ActionState.MAYBE_SENT)


async def test_close_for_stop_ends_a_running_irrigation_and_its_pump_off_is_confirmed(rig):
    caller = await start_run(rig)
    await pump_is_on(rig)
    release, held = hold_pump_off(rig)

    rig.service.close_for_stop()
    await held.wait()

    assert rig.service.irrigating() is True  # until the pump-off is confirmed
    release.set()
    record = await caller
    assert record.state is ActionState.CONFIRMED
    assert record.ended_early_code == "serve_stopping"
    assert record.ran_seconds < LONG
    assert pump_writes(rig) == [1, 0]
    assert rig.service.irrigating() is False and rig.service.interlocked() is False


async def test_repeated_cancels_of_the_caller_never_reach_the_pump_off(rig):
    caller = await start_run(rig)
    await pump_is_on(rig)
    release, held = hold_pump_off(rig)

    caller.cancel()  # the request is cancelled; anyio then cancels the endpoint again and again
    await held.wait()
    for _ in range(3):
        caller.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert rig.service.irrigating() is True  # the pump-off is still on its way
    release.set()
    await rig.service.irrigation_ended()
    record = rig.service.receipt("pump")
    assert record.state is ActionState.CONFIRMED
    assert record.ended_early_code == "request_cancelled"
    assert pump_writes(rig) == [1, 0]
    assert rig.service.irrigating() is False and rig.service.interlocked() is False


@pytest.mark.parametrize("how", ["stop", "cancel"])
async def test_a_run_ended_before_the_pump_on_is_voided(rig, how):
    kept = spy_guard_end(rig)
    gate_free, holding = asyncio.Event(), asyncio.Event()

    async def hold_the_gate():
        async with rig.service.gate.acquire(NORMAL):
            holding.set()
            await gate_free.wait()

    holder = asyncio.create_task(hold_the_gate())
    await holding.wait()
    caller = await start_run(rig)
    await wait_until(lambda: rig.service.receipt("pump") is not None)

    if how == "stop":
        rig.service.close_for_stop()
    else:
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
    gate_free.set()
    await holder
    await rig.service.irrigation_ended()

    record = rig.service.receipt("pump")
    end_code = "serve_stopping" if how == "stop" else "request_cancelled"
    assert record.state is ActionState.VOID
    assert (record.error_code, record.error_params) == ("void_cycle_ended", {"end_code": end_code})
    if how == "stop":
        assert (await caller).state is ActionState.VOID
    assert pump_writes(rig) == []  # the pump was never switched on
    assert kept == [False]  # the edge's pump-off is released
    assert rig.service.irrigating() is False and rig.service.interlocked() is False


async def test_irrigate_is_refused_after_close_for_stop_until_startup(rig):
    number = rig.manual_right()
    rig.service.close_for_stop()

    with pytest.raises(Denied) as refused:
        await rig.service.irrigate(rig.request(number, Channel.PUMP, 1, "late"), LONG)

    assert (refused.value.code, refused.value.reason) == ("unsettled", "serve_stopping")
    assert refused.value.params == {}
    assert rig.service.receipt("late") is None and pump_writes(rig) == []

    await rig.service.startup()
    number = rig.manual_right()
    record = await rig.service.irrigate(rig.request(number, Channel.PUMP, 1, "after"), 0.02)
    assert record.state is ActionState.CONFIRMED and pump_writes(rig) == [1, 0]


async def test_a_stop_while_the_edge_is_armed_refuses_the_run(rig):
    kept = spy_guard_end(rig)
    arm = rig.service.guard.arm

    async def stopped_while_arming(request_id, device_id):
        await arm(request_id, device_id)
        rig.service.close_for_stop()  # a stop signal is handled while the edge answers

    rig.service.guard.arm = stopped_while_arming
    number = rig.manual_right()

    with pytest.raises(Denied) as refused:
        await rig.service.irrigate(rig.request(number, Channel.PUMP, 1, "armed"), LONG)

    assert refused.value.reason == "serve_stopping"
    assert rig.service.receipt("armed") is None and pump_writes(rig) == []
    assert kept == [False]


async def test_a_cancelled_waiter_of_irrigation_ended_leaves_the_run_alone(rig):
    caller = await start_run(rig)
    await pump_is_on(rig)

    waiter = asyncio.create_task(rig.service.irrigation_ended())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert rig.service.irrigating() is True and not caller.done()
    rig.service.close_for_stop()
    await rig.service.irrigation_ended()
    record = await caller
    assert record.ended_early_code == "serve_stopping" and pump_writes(rig) == [1, 0]


async def test_irrigation_ended_returns_at_once_with_no_run(rig):
    await rig.service.irrigation_ended()

    assert rig.service.irrigating() is False


async def test_a_run_that_fails_after_its_caller_left_is_logged(rig, caplog):
    caller = await start_run(rig)
    await pump_is_on(rig)
    release, held = hold_pump_off(rig)
    caller.cancel()
    await held.wait()
    with pytest.raises(asyncio.CancelledError):
        await caller

    def broken(record, outcome):
        raise RuntimeError("record store broke")

    rig.service._settle = broken  # the run's last step fails, with nobody awaiting it
    with caplog.at_level(logging.ERROR, logger="growbridge.control"):
        release.set()
        await rig.service.irrigation_ended()
        await asyncio.sleep(0)

    # asyncio 3.12+ also reports an exception in a shielded future; 3.11 does not
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR and r.name != "asyncio"]
    assert len(errors) == 1 and "record store broke" in str(errors[0].exc_info[1])
    assert "never retrieved" not in caplog.text
    assert pump_writes(rig) == [1, 0] and rig.service.interlocked() is False
