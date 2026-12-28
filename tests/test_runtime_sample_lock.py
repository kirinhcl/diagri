"""The tick goes on while another program holds the archive database's write lock; the samples that
wait meanwhile are archived afterwards: all of them, once, in order."""

import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import ROUND_LIGHT, STAGE, RecordingChannel, World, light_schedule, local

from growbridge import runtime_ingest
from growbridge.archive import db as db_module
from growbridge.archive.models import ActionState, Channel
from growbridge.config import Settings
from growbridge.ports import ActionRequest, Actor
from growbridge.sim.clock import FakeClock

FULL_WAIT = db_module.BUSY_SECONDS  # the least a wait for the lock takes; without one, milliseconds
TEST_SECONDS = 30.0
SHORT_WAIT = 0.1  # for tests whose other writes (interventions, say) still wait
PUMP_SECONDS = 1.5
KIND, KEY = runtime_ingest.KIND, runtime_ingest.KEY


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


async def _boot(world):
    """A runtime whose first backup is made: from then on the tick only looks at its age."""
    runtime = await world.boot(channels={"email": RecordingChannel()})
    await world.beat(runtime)
    await runtime.backups.task
    await world.beat(runtime)
    return runtime


@pytest_asyncio.fixture
async def runtime(world):
    instance = await _boot(world)
    await world.approved_stage(instance)
    await world.beat(instance)
    return instance


@pytest.fixture
def lock(world, tmp_path):
    """``lock()`` takes the archive's write lock as another program would; returns the release."""
    held = []

    def take():
        path = tmp_path / "data" / "archive.sqlite3"
        blocker = sqlite3.connect(path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        held.append(blocker)
        return blocker.close  # rolls back

    yield take
    for blocker in held:
        blocker.close()


@pytest.fixture
def waits(monkeypatch) -> list[int]:
    """How long (ms) each statement that met a lock was allowed to wait for it: 0 for one that
    gave up at once. Unlike a measured time, it does not depend on the machine's speed."""
    allowed, met = [], db_module.Database._met

    def noted(db, error):
        if db_module.is_busy(error):
            allowed.append(db.connection.execute("PRAGMA busy_timeout").fetchone()[0])
        met(db, error)

    monkeypatch.setattr(db_module.Database, "_met", noted)
    return allowed


def _assert_none_waited(waits: list[int]) -> None:
    assert waits, "no statement met the lock"
    assert set(waits) == {0}


def _received(runtime) -> list[int]:
    db = runtime.bridge.store.db
    return [row[0] for row in db.execute("SELECT rowid FROM samples ORDER BY rowid")]


def _archived(runtime) -> list[tuple[int, str | None]]:
    """(row in the receiving table, stage) of every archived sample, in the order stored."""
    rows = runtime.archive.db.query("SELECT id, body FROM samples ORDER BY rowid")
    return [(int(row["id"].split(":")[-1]), json.loads(row["body"])["stage_id"]) for row in rows]


def _assert_all_archived_once(runtime) -> None:
    runtime.ingest.step(runtime)  # samples that arrived during the last tick, after its first step
    assert [row for row, _ in _archived(runtime)] == _received(runtime)


def _alerts(runtime, kind=KIND) -> list:
    return [alert for alert in runtime.book.open() if alert.kind == kind]


async def _timed_tick(world, runtime, seconds: float = 1.0) -> float:
    world.clock.advance(seconds)
    await runtime.bridge.request("getDevSta")
    started = time.monotonic()
    await runtime.tick()
    return time.monotonic() - started


def _add_backlog(runtime, count: int) -> None:
    now = runtime.clock.now()
    rows = [(now, json.dumps({"sensor": {"temp": 20.0}, "n": n})) for n in range(count)]
    runtime.bridge.store.db.executemany("INSERT INTO samples VALUES (?, ?)", rows)
    runtime.bridge.store.db.commit()


async def _rows(world, runtime, ticks: int = 2) -> set[int]:
    """The rows received during some ticks."""
    known = set(_received(runtime))
    for _ in range(ticks):
        await _timed_tick(world, runtime)
    return set(_received(runtime)) - known


async def _start_second_stage(world, runtime, project: str) -> None:
    flow = runtime.workflow
    round_id = flow.create_round(project, "protocol-1", world.operator)
    sheet = world.sheet(
        project,
        id="sheet-2",
        stage_id="stage-2",
        experiment_id="experiment-2",
        protocol_id="protocol-1",
        protocol_version=1,
        timed_actions=light_schedule(ROUND_LIGHT[flow.store.round_number(round_id)]),
    )
    findings = flow.submit_run_sheet(round_id, sheet, Actor(kind="model", id="planner"))
    assert not [f for f in findings if f.blocking], findings
    flow.approve("stage-2", world.operator)
    await flow.start_stage("stage-2", world.operator)


# --- the loop goes on ----------------------------------------------------------------------------


async def test_ticks_go_on_while_the_archive_is_locked(world, runtime, lock, waits):
    before = len(_archived(runtime))
    release = lock()

    for _ in range(3):
        beat = runtime.executor.heartbeat()
        assert await _timed_tick(world, runtime) < FULL_WAIT
        assert runtime.executor.heartbeat() > beat

    _assert_none_waited(waits)
    assert len(_archived(runtime)) == before
    for kind in (KIND, "tick_step", "backup", "run_health"):
        assert _alerts(runtime, kind) == []
    release()
    await world.beat(runtime)
    assert len(_archived(runtime)) >= before + 4
    _assert_all_archived_once(runtime)
    assert {stage for _, stage in _archived(runtime)[before:]} == {STAGE}


async def test_the_pump_goes_off_on_time_while_the_archive_is_locked(world, runtime, lock, waits):
    writes, releases = [], []
    send = world.sim.send

    async def noted(command):
        if command["method"] == "setConfigField" and "O4" in command["params"]:
            writes.append((command["params"]["O4"]["mOnOff"], time.monotonic()))
            for release in releases:  # the pump-off is on its way: its record need not wait
                release()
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
    watering = asyncio.create_task(runtime.control.irrigate(request, PUMP_SECONDS, planned=True))
    async with asyncio.timeout(TEST_SECONDS):
        await world.sim.on_event.wait()
        # recorded as sent, the last record before the pump-off
        while runtime.control.receipt(request.request_id).state is not ActionState.MAYBE_SENT:
            await asyncio.sleep(0.01)
        releases.append(lock())
        while len(writes) < 2:
            await _timed_tick(world, runtime)
            await asyncio.sleep(0.05)
    record = await asyncio.wait_for(watering, TEST_SECONDS)

    (on, on_at), (off, off_at) = writes
    assert (on, off) == (1, 0)
    _assert_none_waited(waits)
    # the lock is taken after the pump-on, so a wait that holds up the pump-off ends later than this
    assert off_at - on_at < FULL_WAIT
    assert record.state is ActionState.CONFIRMED


async def test_a_protection_rule_reaches_the_device_while_the_archive_is_locked(
    world, lock, monkeypatch
):
    monkeypatch.setattr(db_module, "BUSY_SECONDS", SHORT_WAIT)
    runtime = await _boot(world)
    await world.approved_stage(runtime)
    await world.beat(runtime)
    assert world.sim.status()["light"] == {"on": 1, "level": 70}
    lock()
    world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off

    for _ in range(10):
        await _timed_tick(world, runtime, 5.0)

    light = world.sim.status()["light"]
    assert light["on"] == 0 or light["level"] == 0


# --- nothing is lost, doubled or given to another stage ------------------------------------------


async def test_a_stop_during_the_lock_is_quick_and_the_next_start_archives_the_rest(
    world, runtime, lock, waits
):
    before = len(_archived(runtime))
    release = lock()
    for _ in range(3):
        await _timed_tick(world, runtime)
    started = time.monotonic()

    await runtime.stop()

    assert time.monotonic() - started < FULL_WAIT
    _assert_none_waited(waits)
    release()
    restarted = await world.boot(channels={"email": RecordingChannel()})
    assert len(_archived(restarted)) == before
    await world.beat(restarted)
    assert len(_archived(restarted)) >= before + 3
    _assert_all_archived_once(restarted)


@pytest.mark.parametrize("step_back", [0, -40], ids=["steady", "set back"])
async def test_waiting_samples_go_to_the_stage_they_were_received_in(
    world, lock, monkeypatch, step_back
):
    """However late they are archived, and whatever the clock says. More orders of events are in
    ``test_runtime_sample_owner.py``."""
    monkeypatch.setattr(db_module, "BUSY_SECONDS", SHORT_WAIT)
    runtime = await _boot(world)
    project, first_round = await world.approved_stage(runtime)
    await world.beat(runtime)
    _assert_all_archived_once(runtime)
    release = lock()

    in_first = await _rows(world, runtime)
    await runtime.workflow.abort_round(first_round, world.operator)
    world.clock.advance(1)
    between = await _rows(world, runtime)
    world.clock.jump(step_back)
    world.clock.advance(1)
    await _start_second_stage(world, runtime, project)
    in_second = await _rows(world, runtime, 3)
    waited = in_first | between | in_second
    assert not waited & set(dict(_archived(runtime)))
    release()

    await world.beat(runtime)

    _assert_all_archived_once(runtime)
    stages = dict(_archived(runtime))
    assert {stages[row] for row in in_first} == {STAGE}
    assert {stages[row] for row in between} == {None}
    assert {stages[row] for row in in_second} == {"stage-2"}


async def test_a_long_backlog_is_archived_over_several_ticks_in_order(world, runtime, lock):
    per_tick = runtime_ingest.BATCH * runtime_ingest.BATCHES_PER_TICK
    release = lock()
    _add_backlog(runtime, per_tick + 10)
    await _timed_tick(world, runtime)
    before = len(_archived(runtime))
    release()

    await _timed_tick(world, runtime)
    assert len(_archived(runtime)) == before + per_tick
    await _timed_tick(world, runtime)

    _assert_all_archived_once(runtime)


# --- the alert -----------------------------------------------------------------------------------


async def test_a_lock_is_reported_after_a_minute_once_and_closed_afterwards(world, runtime, lock):
    release = lock()
    await _timed_tick(world, runtime)  # the wait starts here
    await _timed_tick(world, runtime, 59.0)
    assert _alerts(runtime) == []

    await _timed_tick(world, runtime, 1.0)

    (alert,) = _alerts(runtime)
    assert (alert.key, alert.severity, alert.code) == (KEY, "warning", "samples_waiting")
    assert alert.params == {}
    await _timed_tick(world, runtime, 10.0)
    assert [a.count for a in _alerts(runtime)] == [1]
    queued = runtime.outbox.db.query(
        "SELECT 1 FROM observer_outbox WHERE event_id = ?", (alert.event_id,)
    )
    assert len(queued) == 1
    release()
    await world.beat(runtime)
    assert _alerts(runtime) == []

    lock()  # a new wait starts from zero
    await _timed_tick(world, runtime)
    await _timed_tick(world, runtime, 59.0)
    assert _alerts(runtime) == []


async def test_an_alert_the_last_process_left_open_closes_at_the_first_write(world):
    runtime = await world.boot()
    runtime.book.raise_alert(KIND, KEY, "warning", "left open")

    await world.beat(runtime)

    assert _alerts(runtime) == []


async def test_an_alert_that_could_not_be_stored_or_closed_is_tried_again(
    world, runtime, lock, monkeypatch
):
    broken = [True]

    def failing(real):
        def call(kind, *args, **kwargs):
            if kind == KIND and broken[0]:
                raise RuntimeError("disk")
            return real(kind, *args, **kwargs)

        return call

    monkeypatch.setattr(runtime.book, "raise_alert", failing(runtime.book.raise_alert))
    monkeypatch.setattr(runtime.book, "resolve", failing(runtime.book.resolve))
    release = lock()
    await _timed_tick(world, runtime)
    await _timed_tick(world, runtime, 60.0)
    assert _alerts(runtime) == [] and runtime.failing == set()
    broken[0] = False
    await _timed_tick(world, runtime)
    assert len(_alerts(runtime)) == 1

    broken[0] = True
    release()
    await _timed_tick(world, runtime)
    _assert_all_archived_once(runtime)
    assert len(_alerts(runtime)) == 1
    broken[0] = False
    await _timed_tick(world, runtime)
    assert _alerts(runtime) == []


async def test_closing_the_alert_is_tried_once_a_step(world, runtime, monkeypatch):
    """Each try waits for a locked alert database, ahead of the executor."""
    runtime.book.raise_alert(KIND, KEY, "warning", "left open")
    runtime.ingest.alert_open = None
    _add_backlog(runtime, 3 * runtime_ingest.BATCH)
    monkeypatch.setattr(db_module, "BUSY_SECONDS", SHORT_WAIT)
    observer = runtime.book.db
    observer.execute(f"PRAGMA busy_timeout = {int(SHORT_WAIT * 1000)}")
    tries, resolve = [], runtime.book.resolve
    monkeypatch.setattr(runtime.book, "resolve", lambda *a: (tries.append(a), resolve(*a))[1])
    blocker = sqlite3.connect(observer.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")

    runtime.ingest.step(runtime)

    assert len(tries) == 1
    blocker.close()
    _assert_all_archived_once(runtime)
    assert _alerts(runtime) == []


def _locked(*_args):
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    raise error


async def test_a_lock_on_the_receiving_table_is_not_taken_for_the_archives(
    world, runtime, monkeypatch
):
    monkeypatch.setattr(runtime.source, "read_after", _locked)

    await _timed_tick(world, runtime)

    assert [alert.key for alert in _alerts(runtime, "tick_step")] == ["archive"]
    assert runtime.ingest.waiting_since is None


async def test_the_step_does_not_need_the_stages(world, runtime, monkeypatch):
    """Whose each sample is was stored with it."""
    world.clock.advance(1)
    await runtime.bridge.request("getDevSta")
    monkeypatch.setattr(runtime.workflow, "active_stage", _locked)
    monkeypatch.setattr(runtime.workflow.store, "receiving_stage", _locked)

    runtime.ingest.step(runtime)

    _assert_all_archived_once(runtime)
    assert _archived(runtime)[-1][1] == STAGE


async def test_a_full_disk_is_a_failed_step_and_not_a_lock(world, runtime):
    db = runtime.archive.db
    pages = db.one("PRAGMA page_count")[0]
    limit = db.one("PRAGMA max_page_count")[0]
    db.execute(f"PRAGMA max_page_count = {pages}")
    _add_backlog(runtime, 600)

    await _timed_tick(world, runtime)

    assert [alert.key for alert in _alerts(runtime, "tick_step")] == ["archive"]
    db.execute(f"PRAGMA max_page_count = {limit}")
    await _timed_tick(world, runtime)
    assert _alerts(runtime, "tick_step") == [] and _alerts(runtime) == []
    _assert_all_archived_once(runtime)
