"""The real runtime while another program holds the alert database's write lock: no write waits for
it, so the ticks, the protection rules and the pump's switch-off go on; a critical alert is sent
at once, and every alert is stored afterwards."""

import asyncio
import logging
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge.archive.db import is_busy
from growbridge.archive.models import ActionState, Channel
from growbridge.config import Settings
from growbridge.control.ledger import FLAG_INTERLOCK
from growbridge.ports import ActionRequest
from growbridge.sim.clock import FakeClock

TEST_SECONDS = 60.0
PUMP_SECONDS = 1.5
LIMIT = 600.0


class Heartbeat:
    def __init__(self):
        self.signals = []

    async def ping(self):
        self.signals.append("ping")
        return True

    async def fail(self):
        self.signals.append("fail")
        return True


class Connection:
    """The database's connection, noting how long each statement that met a lock was to wait."""

    def __init__(self, real):
        self._real, self.waits = real, []

    def execute(self, sql, params=()):
        try:
            return self._real.execute(sql, params)
        except sqlite3.OperationalError as error:
            if is_busy(error):
                self.waits.append(self._real.execute("PRAGMA busy_timeout").fetchone()[0])
            raise

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def run_beats():
    return Heartbeat()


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
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world, run_beats):
    instance = await world.boot(
        channels={"email": RecordingChannel()}, heartbeats=(Heartbeat(), run_beats)
    )
    await world.beat(instance)
    await instance.backups.task
    await world.approved_stage(instance)
    await world.beat(instance)
    await world.beat(instance)
    return instance


@pytest.fixture
def waits(runtime):
    db = runtime.book.db
    db.connection = Connection(db.connection)
    return db.connection.waits


@pytest.fixture
def lock(runtime):
    """``lock()`` takes the write lock as another program would; returns the release."""
    held = []

    def take():
        blocker = sqlite3.connect(runtime.book.db.path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        held.append(blocker)
        return blocker.close  # rolls back

    yield take
    for blocker in held:
        blocker.close()


def _sent(runtime) -> list[str]:
    return runtime.channels["email"].sent


def _stored(runtime, kind) -> list:
    return runtime.book.db.query(
        "SELECT * FROM observer_alerts WHERE kind = ? ORDER BY rowid", (kind,)
    )


async def test_which_databases_never_wait_after_the_start(runtime):
    waiting = {Path(db.path).stem: db.one("PRAGMA busy_timeout")[0] for db in runtime.databases}
    for name in ("observer", "control", "workflow", "agents"):
        assert waiting.pop(name) == 0
    assert waiting == {"archive": 5000, "compute": 5000}


async def test_a_host_that_is_not_registered_does_not_wait_either(world):
    runtime = await world.boot(register=False, channels={})
    assert runtime.book.db.one("PRAGMA busy_timeout")[0] == 0


async def test_ticks_go_on_without_a_failed_step(world, runtime, lock, waits):
    runtime.ingest.alert_open = None  # as right after a start: the archive step looks for an alert
    runtime.alert("demo", "before", "open before the lock", "warning")
    await world.beat(runtime)
    lock()

    for _ in range(3):
        beat = runtime.executor.heartbeat()
        runtime.alert("demo", "during", "raised at every tick", "warning")
        await world.beat(runtime)
        assert runtime.executor.heartbeat() > beat
        assert runtime.failing == set()

    assert waits and set(waits) == {0}
    assert [a.count for a in runtime.book.open() if a.key == "during"] == [3]


async def test_the_pump_goes_off_and_protection_acts(world, runtime, lock, waits):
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
            runtime.alert("demo", "during", "raised at every tick", "warning")
            await world.beat(runtime)
            await asyncio.sleep(0.05)
        record = await watering
        world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off
        for _ in range(10):
            await world.beat(runtime, 5.0)

    assert record.state is ActionState.CONFIRMED
    writes = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    assert [params["O4"]["mOnOff"] for params in writes if "O4" in params] == [1, 0]
    light = world.sim.status()["light"]
    assert light["on"] == 0 or light["level"] == 0
    assert waits and set(waits) == {0}


async def test_the_interlocks_pump_off_is_confirmed(world, runtime, lock, waits):
    world.sim.external_change("outlet", "O4", mOnOff=1)
    runtime.control.ledger.set_flag(FLAG_INTERLOCK, True)
    lock()
    runtime.alert("demo", "during", "m")

    await world.beat(runtime)

    assert world.sim.config["outlet"]["O4"]["mOnOff"] == 0
    assert not runtime.control.interlocked()
    assert set(waits) == {0}


async def test_every_alert_is_sent_once_during_the_lock_and_stored_after_it(world, runtime, lock):
    runtime.alert("demo", "worse", "mild", "warning")
    await world.beat(runtime)
    before = len(_sent(runtime))
    release = lock()
    runtime.alert("demo", "worse", "bad", "critical")
    runtime.alert("demo", "worse", "mild again", "warning")
    runtime.alert("demo", "short", "came and went", "critical")
    assert runtime.resolve_alert("demo", "short")
    for _ in range(3):
        await world.beat(runtime)
    assert sorted(_sent(runtime)[before:]) == ["[critical] bad", "[critical] came and went"]
    assert _stored(runtime, "demo")[0]["count"] == 1  # nothing is written yet
    release()

    for _ in range(3):
        await world.beat(runtime)

    assert sorted(_sent(runtime)[before:]) == ["[critical] bad", "[critical] came and went"]
    rows = [(r["key"], r["count"], r["resolved_at"] is None) for r in _stored(runtime, "demo")]
    assert rows == [("worse", 3, True), ("short", 1, False)]


async def test_a_notification_queued_before_the_lock_goes_out_once(world, runtime, lock, waits):
    """The outbox remembers an outcome it cannot record, and none of its writes waits either."""
    for key in ("first", "second"):
        runtime.alert("demo", key, key)
    before = len(_sent(runtime))
    release = lock()

    for _ in range(3):
        await world.beat(runtime)

    assert sorted(_sent(runtime)[before:]) == ["[critical] first", "[critical] second"]
    assert waits and set(waits) == {0}
    release()
    for _ in range(2):
        await world.beat(runtime)
    for text in ("[critical] first", "[critical] second"):
        assert _sent(runtime).count(text) == 1
    rows = runtime.outbox.db.query(
        "SELECT o.status, COUNT(d.id) AS sends FROM observer_outbox o"
        " JOIN observer_alerts a ON a.event_id = o.event_id"
        " JOIN observer_deliveries d ON d.event_id = o.event_id"
        " WHERE a.kind = 'demo' GROUP BY o.event_id"
    )
    assert [tuple(row) for row in rows] == [("accepted", 1), ("accepted", 1)]
    assert runtime.failing == set()


async def test_a_lock_of_ten_minutes_fails_the_run_health(world, runtime, lock, run_beats):
    assert run_beats.signals[-1] == "ping"
    earlier = len(_stored(runtime, "run_health"))  # before the first backup was made
    release = lock()
    runtime.alert("demo", "k", "m")
    for _ in range(10):
        await world.beat(runtime, LIMIT / 10)
    assert runtime.last_health.values["alert_write"] == LIMIT
    assert runtime.last_health.ok

    await world.beat(runtime)

    assert runtime.last_health.failures == ("alert_write",)
    assert run_beats.signals[-1] == "fail"
    assert [a.params for a in runtime.book.open() if a.kind == "run_health"] == [
        {"failures": ["alert_write"]}
    ]
    release()
    await world.beat(runtime)
    assert runtime.last_health.ok
    assert run_beats.signals[-1] == "ping"
    assert [a for a in runtime.book.open() if a.kind == "run_health"] == []
    row = _stored(runtime, "run_health")[-1]
    assert len(_stored(runtime, "run_health")) == earlier + 1
    assert (row["count"], row["resolved_at"]) == (1, world.clock.now())


async def test_the_watchdogs_alert_is_sent_during_the_lock_and_kept(world, runtime, lock):
    before = len(_sent(runtime))
    release = lock()
    world.sim.external_change("outlet", "O4", mOnOff=1)
    await world.beat(runtime)
    assert world.sim.config["outlet"]["O4"]["mOnOff"] == 0
    assert _stored(runtime, "pump_unexpected") == []
    assert len([text for text in _sent(runtime)[before:] if "pump was on" in text]) == 1
    release()

    for _ in range(3):
        await world.beat(runtime)

    [row] = _stored(runtime, "pump_unexpected")
    assert (row["severity"], row["count"]) == ("critical", 1)
    assert len([text for text in _sent(runtime)[before:] if "pump was on" in text]) == 1


async def test_a_stop_during_the_lock_ends_and_names_what_is_lost(runtime, lock, waits, caplog):
    lock()
    runtime.alert("demo", "k", "the text stays out of the log")

    with caplog.at_level(logging.ERROR):
        await runtime.stop()

    lost = [r.getMessage() for r in caplog.records if r.name == "growbridge.runtime_locks"]
    assert any("1 alerts" in text and "demo k" in text for text in lost)
    assert any("1 notifications" in text for text in lost)
    assert "stays out" not in "".join(lost) and set(waits) == {0}


async def test_a_stop_stores_what_waits(world, runtime, lock):
    release = lock()
    runtime.alert("demo", "k", "m")
    release()

    await runtime.stop()

    restarted = await world.boot(channels={"email": RecordingChannel()})
    assert [a.key for a in restarted.book.open() if a.kind == "demo"] == ["k"]
    await world.beat(restarted)
    assert "[critical] m" in _sent(restarted)
