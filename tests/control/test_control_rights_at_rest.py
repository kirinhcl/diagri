"""``rights_at_rest``: the valid write rights, or None while an operation may be between two of its
writes (the start-up, a hand-over that has not returned, a pump run)."""

import asyncio
import sqlite3

import pytest

from growbridge.archive.models import Channel, RightKind
from growbridge.control.priority_gate import NORMAL
from growbridge.ports import Denied, RightScope
from growbridge.sim.control import FakeControl, WritingFakeControl
from growbridge.sim.fixtures import DEVICE, make_safety

LIMIT = 5.0


def numbers(control) -> list[int] | None:
    rights = control.rights_at_rest()
    return None if rights is None else [right.number for right in rights]


async def test_nothing_is_told_before_the_start_up_is_done(build):
    rig = await build(start=False)
    assert rig.service.rights_at_rest() is None

    await rig.service.startup()

    assert rig.service.rights_at_rest() == ()


async def test_the_valid_rights_without_the_protection_right(rig):
    protection = rig.service.approve_safety(make_safety(), "alice")
    first, second = rig.manual_right(), rig.manual_right()
    await rig.service.handover(first, "test")

    assert numbers(rig.service) == [second]
    assert rig.service.protection_right() == protection

    rig.service.bump_recovery("restored")
    assert numbers(rig.service) == []


async def test_a_hand_over_that_waits_counts_until_it_returns(rig):
    first, second = rig.manual_right(), rig.manual_right()
    async with rig.service.gate.acquire(NORMAL):  # a write is on its way
        waiting = asyncio.create_task(rig.service.handover(first, "test"))
        await asyncio.sleep(0)
        assert rig.service.right(first).revoked_at is not None
        assert rig.service.rights_at_rest() is None
    async with asyncio.timeout(LIMIT):
        await waiting

    assert numbers(rig.service) == [second]


async def test_a_cancelled_and_a_refused_hand_over_no_longer_count(rig):
    first, second = rig.manual_right(), rig.manual_right()
    async with rig.service.gate.acquire(NORMAL):
        waiting = asyncio.create_task(rig.service.handover(first, "test"))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert numbers(rig.service) == [second]

    rig.db.never_wait(rig.clock.monotonic)
    other = sqlite3.connect(rig.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(Denied) as refused:
            await rig.service.handover(second, "test")
        assert refused.value.reason == "ledger_locked"
        assert numbers(rig.service) == [second]  # still valid, and readable during the lock
    finally:
        other.close()


async def test_a_pump_run_counts_until_it_is_over(rig):
    right = rig.manual_right()
    run = asyncio.create_task(rig.service.irrigate(rig.request(right, Channel.PUMP, 1), 0.2))
    async with asyncio.timeout(LIMIT):
        while not rig.service.irrigating():
            assert run.done() is False
            await asyncio.sleep(0)
        assert rig.service.rights_at_rest() is None
        await run
        await rig.service.irrigation_ended()

    assert numbers(rig.service) == [right]


async def test_the_simulated_control_answers_alike():
    control = FakeControl()
    scope = RightScope(device_id=DEVICE, channels=(Channel.LIGHT,))
    first, second = (control.grant(RightKind.MANUAL, scope, "alice") for _ in range(2))
    control.approve_safety(make_safety(), "alice")
    await control.handover(first, "test")
    assert numbers(control) == [second]

    writing = WritingFakeControl()
    held = writing.grant(RightKind.MANUAL, scope, "alice")
    writing.handover_gate = asyncio.Event()
    waiting = asyncio.create_task(writing.handover(held, "test"))
    await asyncio.sleep(0)
    assert writing.rights_at_rest() is None
    writing.handover_gate.set()
    await waiting
    assert numbers(writing) == []
