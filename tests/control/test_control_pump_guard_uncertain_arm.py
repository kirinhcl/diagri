"""An edge arm whose answer is lost (a timeout or an OS error) may still have stored the pump-off.

The run is refused ``edge_guard_unavailable`` and never switches the pump on, but the guard keeps
the pump-off on record, as it does for a cancelled arm: the next confirmed pump-off, or the end
of the next run, tells the edge to drop it. A failure before the edge was asked (the live
configuration could not be read) leaves nothing on record.

The edge is the transport double of test_control_edge_guard.py.
"""

import asyncio

import pytest
from test_control_edge_guard import build, edge  # noqa: F401
from test_control_interlock import PUMP_SECONDS

from growbridge.archive.models import ActionState
from growbridge.control.pump_guard import LEFT_ARMED
from growbridge.ports import Denied
from growbridge.service import BridgeError

LIMIT = 2.0  # seconds any single wait in these tests may take
LOST = [TimeoutError("no answer from the edge"), OSError("the link broke")]


def store_then_fail(edge, error: Exception) -> None:  # noqa: F811
    """The edge stores the pump-off, but its answer is lost on the way back."""

    async def arm(command, request_id):
        edge.calls.append(("arm", request_id))
        edge.session.armed = (command, request_id)
        raise error

    edge.session.arm = arm


async def refused(edge, request_id: str = "run-1") -> None:  # noqa: F811
    right = edge.manual_right()
    async with asyncio.timeout(LIMIT):
        with pytest.raises(Denied) as error:
            await edge.service.irrigate(edge.pump(right, request_id), PUMP_SECONDS)
    assert (error.value.code, error.value.reason) == ("edge_guard", "edge_guard_unavailable")
    assert edge.pump_writes() == [] and edge.service.receipt(request_id) is None
    assert edge.service.guard.holds(request_id) is False  # it may never switch the pump on


@pytest.mark.parametrize("error", LOST, ids=["timeout", "os_error"])
async def test_a_lost_arm_answer_keeps_the_pump_off_for_the_next_confirmed_pump_off(
    edge,  # noqa: F811
    error,
):
    store_then_fail(edge, error)
    await refused(edge)
    assert edge.session.armed is not None  # the edge holds it although the arm "failed"

    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True

    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None
    assert edge.control_events(LEFT_ARMED) == []


@pytest.mark.parametrize("error", LOST, ids=["timeout", "os_error"])
async def test_a_lost_arm_answer_is_dropped_when_the_next_run_ends(edge, error):  # noqa: F811
    arm = edge.session.arm
    store_then_fail(edge, error)
    await refused(edge)

    edge.session.arm = arm
    right = edge.manual_right()
    async with asyncio.timeout(LIMIT):
        record = await edge.service.irrigate(edge.pump(right, "run-2"), PUMP_SECONDS)

    assert record.state is ActionState.CONFIRMED
    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None
    assert edge.control_events(LEFT_ARMED) == []


async def test_a_cancelled_arm_keeps_the_pump_off_but_never_holds_it(edge):  # noqa: F811
    stored, never = asyncio.Event(), asyncio.Event()

    async def arm_and_hang(command, request_id):
        edge.calls.append(("arm", request_id))
        edge.session.armed = (command, request_id)
        stored.set()
        await never.wait()

    edge.session.arm = arm_and_hang
    caller = asyncio.create_task(edge.service.irrigate(edge.pump(edge.manual_right()), 1))
    async with asyncio.timeout(LIMIT):
        await stored.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

    assert edge.service.guard.holds("run-1") is False
    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True
    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None


async def test_a_failure_before_the_edge_is_asked_leaves_nothing_on_record(edge):  # noqa: F811
    configuration = edge.bridge.configuration

    async def unreadable():
        edge.bridge.configuration = configuration  # only this one read fails
        raise BridgeError("the live configuration could not be read")

    edge.bridge.configuration = unreadable
    await refused(edge)
    assert edge.calls == []  # the edge was never asked

    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True
    assert ("disarm",) not in edge.calls
