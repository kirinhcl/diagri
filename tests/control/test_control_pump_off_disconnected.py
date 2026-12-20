"""``pump_off()`` from the interlock or the watchdog that finds the bridge disconnected still
ends every accepted irrigation: a run waiting for the gate and a run waiting for the edge to arm
its pump-off are voided and never switch the pump on. Nothing is written to the device and the
call still reports that the pump-off was not done.

The tests synchronise on events, never on sleeps, and each wait is bounded.
"""

import asyncio

import pytest
from test_control_pump_off_voids_arming import hold_arm, start_run
from test_control_pump_off_voids_waiting import hold_gate, pump_writes, waiting_run
from test_control_pump_off_voids_waiting import (
    long_runs_allowed as long_runs_allowed,  # noqa: F401  (autouse fixture)
)

from growbridge.archive.models import ActionState

BOUND = 5.0  # no step here should take this long; a hang fails the test instead


def disconnect(rig):
    rig.sim.drop(refuse_connect=True)
    assert rig.service.connected() is False


@pytest.mark.parametrize("trigger", ["interlock", "watchdog"])
async def test_a_disconnected_pump_off_voids_a_run_waiting_for_the_gate(rig, trigger):
    number = rig.manual_right()
    async with asyncio.timeout(BOUND):
        free, holder = await hold_gate(rig)
        caller = await waiting_run(rig, number)
        disconnect(rig)
        writes = len(rig.writes())

        assert await rig.service.pump_off(trigger) is False
        free.set()
        await holder
        record = await caller
        await rig.service.irrigation_ended()

    assert record.state is ActionState.VOID
    assert (record.error_code, record.error_params) == (
        "void_cycle_ended",
        {"end_code": f"pump_off_{trigger}"},
    )
    assert len(rig.writes()) == writes  # nothing was written to the device
    assert 1 not in pump_writes(rig)
    assert rig.service.irrigating() is False


@pytest.mark.parametrize("trigger", ["interlock", "watchdog"])
async def test_a_disconnected_pump_off_voids_a_run_waiting_for_the_edge_arm(rig, trigger):
    number = rig.manual_right()
    async with asyncio.timeout(BOUND):
        arming, release, ended = hold_arm(rig)
        caller = start_run(rig, number)
        await arming.wait()
        disconnect(rig)
        writes = len(rig.writes())

        assert await rig.service.pump_off(trigger) is False
        release.set()
        record = await caller
        await rig.service.irrigation_ended()

    assert record.state is ActionState.VOID
    assert (record.error_code, record.error_params) == (
        "void_cycle_ended",
        {"end_code": f"pump_off_{trigger}"},
    )
    assert len(rig.writes()) == writes
    assert 1 not in pump_writes(rig)
    assert ended == [False]  # the edge's pump-off is dropped again
    assert rig.service.irrigating() is False


def hold_entered(rig):
    """Set once the run holds the pump on: its pump-on was written and read back."""
    holding, hold = asyncio.Event(), rig.service._hold

    async def spied(cycle, seconds):
        holding.set()
        return await hold(cycle, seconds)

    rig.service._hold = spied
    return holding


@pytest.mark.parametrize("trigger", ["interlock", "watchdog"])
async def test_a_disconnected_pump_off_ends_a_run_whose_pump_is_on(rig, trigger):
    """The run ends at once; its own pump-off cannot reach the device, so the run is recorded
    unconfirmed, the interlock is set and the edge keeps its pump-off."""
    number = rig.manual_right()
    async with asyncio.timeout(BOUND):
        holding = hold_entered(rig)
        _, release, ended = hold_arm(rig)
        release.set()  # arm at once; only the spy on guard.end is wanted
        caller = start_run(rig, number)
        await holding.wait()
        assert pump_writes(rig) == [1]
        disconnect(rig)
        writes = len(rig.writes())

        assert await rig.service.pump_off(trigger) is False
        record = await caller
        await rig.service.irrigation_ended()

    assert record.state is ActionState.UNKNOWN
    assert record.error_code == "pump_off_unconfirmed"
    assert record.ended_early_code == f"pump_off_{trigger}"
    assert len(rig.writes()) == writes  # the pump-off never reached the device
    assert pump_writes(rig) == [1]
    assert rig.service.interlocked() is True
    assert [e["request_id"] for e in rig.service.ledger.events("interlock")] == ["pump"]
    assert rig.service.ledger.events("pump_off") == []  # pump_off() itself recorded nothing
    assert ended == [True]  # the edge keeps its pump-off
    assert rig.service.irrigating() is False
