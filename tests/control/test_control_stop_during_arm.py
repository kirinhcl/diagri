"""A stop or a cancel that meets an irrigation while the edge arms its pump-off.

``irrigation_ended()`` counts a run that is still arming the edge: after ``close_for_stop()`` it
returns only once that run's edge pump-off is put away, so the bridge never closes under it. A
caller cancelled while the edge takes the pump-off (or while it is told to drop it) leaves that
pump-off known to the guard, so the next confirmed pump-off drops it from the edge.

The edge is the transport double of test_control_edge_guard.py; every wait is on an event and
bounded by ``asyncio.timeout``.
"""

import asyncio

import pytest
from test_control_edge_guard import EdgeSession, build, edge  # noqa: F401
from test_control_interlock import PUMP_SECONDS

from growbridge.ports import Denied

LIMIT = 2.0  # seconds any single wait in these tests may take


def gate_disarm(session: EdgeSession):
    """The edge answers a disarm only once the returned ``release`` is set; ``disarming`` is
    set when the request reaches it, and ``order`` gets "disarmed" once it has dropped it."""
    disarming, release, order = asyncio.Event(), asyncio.Event(), []
    disarm = session.disarm

    async def gated():
        disarming.set()
        await release.wait()
        result = await disarm()
        order.append("disarmed")
        return result

    session.disarm = gated
    return disarming, release, order


async def ended_in_order(service, order: list) -> None:
    await service.irrigation_ended()
    order.append("irrigation ended")


async def arming(edge) -> None:  # noqa: F811
    async with asyncio.timeout(LIMIT):
        while edge.calls != [("arm", "run-1")]:
            await asyncio.sleep(0)


async def test_a_stop_while_the_edge_arms_waits_for_the_pump_off_to_be_put_away(
    edge,  # noqa: F811
):
    edge.session.arm_gate = asyncio.Event()
    disarming, release, order = gate_disarm(edge.session)
    caller = asyncio.create_task(edge.service.irrigate(edge.pump(edge.manual_right()), 1))
    await arming(edge)

    edge.service.close_for_stop()
    waiter = asyncio.create_task(ended_in_order(edge.service, order))
    edge.session.arm_gate.set()
    async with asyncio.timeout(LIMIT):
        await disarming.wait()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not waiter.done()  # the run still arming holds the stop until its guard is ended

    release.set()
    async with asyncio.timeout(LIMIT):
        await waiter
        with pytest.raises(Denied) as refused:
            await caller

    assert refused.value.reason == "serve_stopping"
    assert order == ["disarmed", "irrigation ended"]
    assert edge.session.armed is None  # the edge holds no pump-off when the bridge closes
    assert edge.calls == [("arm", "run-1"), ("disarm",)]
    assert edge.service.receipt("run-1") is None and edge.service.irrigating() is False


async def test_a_cancel_while_the_edge_takes_the_pump_off_leaves_it_known(
    edge,  # noqa: F811
):
    """The edge stored the pump-off but its answer never came back to the cancelled caller."""
    stored, never = asyncio.Event(), asyncio.Event()

    async def arm_and_hang(command, request_id):
        edge.calls.append(("arm", request_id))
        edge.session.armed = (command, request_id)
        stored.set()
        await never.wait()

    edge.session.arm = arm_and_hang
    right = edge.manual_right()
    caller = asyncio.create_task(edge.service.irrigate(edge.pump(right), PUMP_SECONDS))
    async with asyncio.timeout(LIMIT):
        await stored.wait()

    caller.cancel()
    async with asyncio.timeout(LIMIT):
        with pytest.raises(asyncio.CancelledError):
            await caller
        await edge.service.irrigation_ended()  # nothing left that holds the stop
        assert edge.service.receipt("run-1") is None and edge.pump_writes() == []
        assert await edge.service.pump_off() is True

    assert edge.calls[-1] == ("disarm",)  # the confirmed pump-off dropped the stray one
    assert edge.session.armed is None


async def test_a_cancel_while_the_edge_drops_the_pump_off_leaves_it_known(
    edge,  # noqa: F811
):
    edge.session.arm_gate = asyncio.Event()
    disarming, release, _ = gate_disarm(edge.session)
    right = edge.manual_right()
    caller = asyncio.create_task(edge.service.irrigate(edge.pump(right), PUMP_SECONDS))
    await arming(edge)
    edge.service.close_for_stop()
    edge.session.arm_gate.set()
    async with asyncio.timeout(LIMIT):
        await disarming.wait()

    caller.cancel()  # the disarm's answer never reaches the cancelled caller
    async with asyncio.timeout(LIMIT):
        with pytest.raises(asyncio.CancelledError):
            await caller
        await edge.service.irrigation_ended()
    assert edge.session.armed is not None  # the edge still holds it

    release.set()
    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True

    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None
