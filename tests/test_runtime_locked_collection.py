"""The real runtime while another program holds the collection database's write lock: the tick, the
pump-offs and the protection writes go on, and every reading is archived afterwards."""

import asyncio
import json
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge.archive.db import is_busy
from growbridge.archive.models import ActionState, Channel
from growbridge.config import Settings
from growbridge.control.ledger import FLAG_INTERLOCK
from growbridge.ports import ActionRequest, PumpOffRequest
from growbridge.sim.clock import FakeClock
from growbridge.store import BUSY_SECONDS, Store

FULL_WAIT = BUSY_SECONDS  # the least a wait for the lock takes; without one, milliseconds
TEST_SECONDS = 30.0
PUMP_SECONDS = 1.5
LATE_SECONDS = 4.0  # room for a slow machine, yet less than a single wait for the lock


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        auto_research=True,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    _disconnect_when_a_packet_fails(instance.sim)
    yield instance
    await instance.shutdown()


def _disconnect_when_a_packet_fails(sim) -> None:
    """As ``SSHTransport`` does: an error of the packet callback ends the session."""
    emit = sim.emit

    def guarded(message):
        try:
            emit(message)
        except Exception:
            sim.connected = False

    sim.emit = guarded


@pytest_asyncio.fixture
async def runtime(world):
    instance = await world.boot(channels={"email": RecordingChannel()})
    await world.beat(instance)
    await instance.backups.task
    await world.approved_stage(instance)
    await world.beat(instance)
    return instance


@pytest.fixture
def lock(runtime):
    """``lock()`` takes the write lock as another program would; what it returns commits."""
    held = []

    def take():
        other = sqlite3.connect(runtime.bridge.store.path, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        held.append(other)

        def commit():
            other.execute(
                "INSERT INTO operations VALUES ('theirs', 'x', '{}', 'complete', NULL, 1.0)"
            )
            other.execute("COMMIT")

        return commit

    yield take
    for other in held:
        other.close()


@pytest.fixture
def waits(monkeypatch) -> list[int]:
    """How long (ms) each write that met the lock was allowed to wait for it: 0 for one that gave
    up at once. Unlike a measured time, it does not depend on the machine's speed."""
    allowed, transaction = [], Store._transaction

    @contextmanager
    def noted(store):
        try:
            with transaction(store):
                yield
        except sqlite3.Error as error:
            if is_busy(error):
                allowed.append(store.db.execute("PRAGMA busy_timeout").fetchone()[0])
            raise

    monkeypatch.setattr(Store, "_transaction", noted)
    return allowed


async def _timed_tick(world, runtime, seconds: float = 1.0) -> float:
    world.clock.advance(seconds)
    started = time.monotonic()
    await runtime.bridge.request("getDevSta")
    await runtime.tick()
    return time.monotonic() - started


def _archived(runtime) -> list[tuple[int, float]]:
    """(row in the receiving table, received at) of every archived sample, as stored."""
    rows = runtime.archive.db.query("SELECT id, body FROM samples ORDER BY rowid")
    bodies = [(int(row["id"].split(":")[-1]), json.loads(row["body"])) for row in rows]
    return [(row, body["received_at"]) for row, body in bodies]


def _received(runtime) -> list[tuple[int, float]]:
    db = runtime.bridge.store.db
    return list(db.execute("SELECT rowid, at FROM samples ORDER BY rowid"))


def _note_received(runtime, monkeypatch) -> list[float]:
    """When each reading from now on was received."""
    times, sample = [], runtime.bridge.store.sample

    def noted(data, at=None, owner=None):
        times.append(at)
        sample(data, at, owner)

    monkeypatch.setattr(runtime.bridge.store, "sample", noted)
    return times


def _pump_writes(world) -> list[int]:
    writes = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    return [params["O4"]["mOnOff"] for params in writes if "O4" in params]


async def test_ticks_go_on_and_every_reading_is_archived_once_in_order(
    world, runtime, lock, waits, monkeypatch
):
    times = _note_received(runtime, monkeypatch)
    before = len(_received(runtime))
    release = lock()

    for _ in range(3):
        beat = runtime.executor.heartbeat()
        assert await _timed_tick(world, runtime) < FULL_WAIT
        assert runtime.executor.heartbeat() > beat
        assert runtime.failing == set()

    assert set(waits) == {0}
    assert runtime.bridge.connected
    assert len(_received(runtime)) == before
    release()  # the other program committed: what this one read before is now old
    await _timed_tick(world, runtime)
    runtime.ingest.step(runtime)
    assert [at for _, at in _received(runtime)[before:]] == times and len(times) >= 4
    assert _archived(runtime) == _received(runtime)


async def test_the_interlocks_pump_off_is_sent_and_confirmed(world, runtime, lock, waits):
    world.sim.external_change("outlet", "O4", mOnOff=1)
    runtime.control.ledger.set_flag(FLAG_INTERLOCK, True)
    lock()

    assert await _timed_tick(world, runtime) < FULL_WAIT

    assert set(waits) == {0}
    assert _pump_writes(world) == [0]
    assert world.sim.config["outlet"]["O4"]["mOnOff"] == 0
    assert not runtime.control.interlocked()


async def test_an_operators_pump_off_is_sent_and_confirmed(world, runtime, lock, waits):
    world.sim.external_change("outlet", "O4", mOnOff=1)
    lock()
    started = time.monotonic()

    record = await runtime.control.operator_pump_off(
        PumpOffRequest(request_id="off-1", operator="op-1", trigger="operator")
    )

    assert time.monotonic() - started < FULL_WAIT
    assert set(waits) == {0}
    assert record.state is ActionState.CONFIRMED
    assert world.sim.config["outlet"]["O4"]["mOnOff"] == 0


async def test_a_protection_rule_reaches_the_device(world, runtime, lock, waits):
    assert world.sim.status()["light"] == {"on": 1, "level": 70}
    lock()
    world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off

    for _ in range(10):
        assert await _timed_tick(world, runtime, 5.0) < FULL_WAIT

    assert set(waits) == {0}
    light = world.sim.status()["light"]
    assert light["on"] == 0 or light["level"] == 0


async def test_the_pump_goes_off_on_time(world, runtime, lock, waits):
    writes, send = [], world.sim.send

    async def noted(command):
        if command["method"] == "setConfigField" and "O4" in command["params"]:
            writes.append((command["params"]["O4"]["mOnOff"], time.monotonic()))
        await send(command)

    world.sim.send = noted
    stage = runtime.workflow.stage(STAGE)
    request = ActionRequest(
        request_id="planned-0001",
        right_number=stage.right_number,
        channel=Channel.PUMP,
        level=1,
        trigger="planned irrigation water",
        experiment_id=stage.experiment_id,
        stage_id=STAGE,
        operator="op-1",
    )
    lock()

    async with asyncio.timeout(TEST_SECONDS):
        watering = asyncio.create_task(
            runtime.control.irrigate(request, PUMP_SECONDS, planned=True)
        )
        while not watering.done():
            await _timed_tick(world, runtime)
            await asyncio.sleep(0.05)
        record = await watering

    (on, on_at), (off, off_at) = writes
    assert (on, off) == (1, 0)
    assert set(waits) == {0}
    assert PUMP_SECONDS - 0.1 < off_at - on_at < PUMP_SECONDS + LATE_SECONDS
    assert record.state is ActionState.CONFIRMED
    assert not runtime.control.interlocked()
