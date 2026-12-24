"""A hand take-over that does not happen (the control ledger is locked, the request is cancelled,
the session cannot be stored) leaves the greenhouse its idle levels: the device receives them."""

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from e2e_support import World, local

from growbridge.config import Greenhouse, Settings
from growbridge.control.priority_gate import NORMAL
from growbridge.ports import Actor, Denied
from growbridge.sim.clock import FakeClock

HOUSE = "gh-01"
EXHAUST = 10
WAIT_LIMIT = 5.0


@pytest_asyncio.fixture
async def world(tmp_path):
    house = Greenhouse(id=HOUSE, name="One", device_id="SIMULATED", idle={"exhaust": EXHAUST})
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        auto_research=True,
        multi_user=True,
        greenhouses=[house],
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    """The start granted the idle right; its level is not written yet: the first tick writes it."""
    instance = await world.boot(channels={})
    instance.access_parts.locks.lock("alice", [HOUSE])
    assert instance.workflow.idle_runtime() is not None and exhaust_writes(world) == []
    return instance


@pytest.fixture
def lock(runtime):
    """``lock()`` holds the control ledger as another program would; returns the release."""
    held = []

    def take():
        held.append(sqlite3.connect(runtime.control.db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


def exhaust_writes(world) -> list[int]:
    """The exhaust levels the simulated device was sent."""
    sent = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    return [params["blower"]["mLevel"] for params in sent if "blower" in params]


def alice(world) -> Actor:
    return Actor(kind="operator", id="alice", role="user", reauth_at=world.clock.now())


async def test_a_take_over_refused_during_a_lock_keeps_the_idle_levels(world, runtime, lock):
    hand = runtime.access_parts.hand
    release = lock()

    with pytest.raises(Denied) as refused:
        await hand.take(HOUSE, alice(world))

    assert refused.value.reason == "ledger_locked"
    release()
    await world.beat(runtime)
    assert exhaust_writes(world) == [EXHAUST]


async def test_an_idle_right_that_is_due_waits_for_the_lock_without_an_alert(world, runtime, lock):
    await runtime.control.handover(runtime.workflow.idle_care.right, "test")
    release = lock()

    for _ in range(2):
        await world.beat(runtime)

    assert runtime.failing == set() and exhaust_writes(world) == []
    assert [a for a in runtime.book.open() if a.kind == "tick_step"] == []
    release()
    for _ in range(2):  # one tick grants the right, the next writes
        await world.beat(runtime)
    assert exhaust_writes(world) == [EXHAUST]


async def test_a_cancelled_take_over_keeps_the_idle_levels(world, runtime):
    hand, control = runtime.access_parts.hand, runtime.control
    async with control.gate.acquire(NORMAL):  # the hand-over waits for the write on its way
        taking = asyncio.create_task(hand.take(HOUSE, alice(world)))
        async with asyncio.timeout(WAIT_LIMIT):
            while runtime.workflow.idle_runtime() is not None:
                await asyncio.sleep(0)
        taking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await taking

    for _ in range(2):  # the right was handed back: one tick grants a new one, the next writes
        await world.beat(runtime)

    assert exhaust_writes(world) == [EXHAUST]


async def test_a_session_that_cannot_be_stored_or_handed_back_keeps_the_idle_levels(
    world, runtime, lock, monkeypatch
):
    hand, releases = runtime.access_parts.hand, []

    def fails(_session):
        releases.append(lock())  # the hand session's own right cannot be handed back either
        raise RuntimeError("the session was not stored")

    with monkeypatch.context() as patch:
        patch.setattr(hand, "_store", fails)
        with pytest.raises(RuntimeError, match="not stored"):
            await hand.take(HOUSE, alice(world))
    releases[0]()

    for _ in range(2):
        await world.beat(runtime)

    assert exhaust_writes(world) == [EXHAUST]
