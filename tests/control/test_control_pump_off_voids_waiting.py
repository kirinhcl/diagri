"""A pump-off (a pump-off command, ``pump_off()`` from the interlock or the watchdog) or a
protection write that comes while an accepted irrigation still waits for the gate ends that run:
it is voided and never switches the pump on afterwards.

The gate is held by a test task, so the run waits before its pump-on; the tests synchronise on
events, never on sleeps.
"""

import asyncio

import pytest

from growbridge.archive.models import ActionState, Channel
from growbridge.control.priority_gate import NORMAL
from growbridge.sim.fixtures import make_safety

LONG = 5.0  # a failing run would hold the pump this long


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


async def hold_gate(rig):
    free, holding = asyncio.Event(), asyncio.Event()

    async def holder():
        async with rig.service.gate.acquire(NORMAL):
            holding.set()
            await free.wait()

    task = asyncio.create_task(holder())
    await holding.wait()
    return free, task


async def waiting_run(rig, number):
    request = rig.request(number, Channel.PUMP, 1, "pump")
    caller = asyncio.create_task(rig.service.irrigate(request, LONG))
    await wait_until(lambda: rig.service.receipt("pump") is not None)
    assert pump_writes(rig) == []  # accepted, still waiting for the gate
    return caller


async def stop_by_pump_off_command(rig, number):
    request = rig.request(number, Channel.PUMP, 0, "off")
    return asyncio.create_task(rig.service.submit(request))


async def stop_by_interlock(rig, number):
    return asyncio.create_task(rig.service.pump_off("interlock"))


async def stop_by_watchdog(rig, number):
    return asyncio.create_task(rig.service.pump_off("watchdog"))


async def stop_by_protection(rig, number):
    rig.service.approve_safety(make_safety(), "alice")
    protection = rig.service.protection_right()
    request = rig.request(protection, Channel.LIGHT, 0, "protect")
    return asyncio.create_task(rig.service.submit(request))


@pytest.mark.parametrize(
    ("stop", "end_code"),
    [
        (stop_by_pump_off_command, "pump_off_command"),
        (stop_by_interlock, "pump_off_interlock"),
        (stop_by_watchdog, "pump_off_watchdog"),
        (stop_by_protection, "protection_write"),
    ],
)
async def test_a_pump_off_while_the_run_waits_for_the_gate_voids_it(rig, stop, end_code):
    number = rig.manual_right()
    free, holder = await hold_gate(rig)
    caller = await waiting_run(rig, number)

    stopper = await stop(rig, number)
    await asyncio.sleep(0)
    free.set()
    await holder
    await stopper
    record = await caller
    await rig.service.irrigation_ended()

    assert record.state is ActionState.VOID
    assert (record.error_code, record.error_params) == ("void_cycle_ended", {"end_code": end_code})
    assert 1 not in pump_writes(rig)  # the pump was never switched on
    assert rig.service.irrigating() is False and rig.service.interlocked() is False
