"""The real runtime: every reading is archived once, in the order received, for the device it came
from and the stage under way when it was received, however late it is stored or archived."""

import asyncio
import json
import random
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import ROUND_LIGHT, STAGE, RecordingChannel, World, light_schedule, local

from growbridge.archive import db as db_module
from growbridge.archive.backup import backup, last_backup
from growbridge.config import Settings
from growbridge.ports import Actor, StageEvent
from growbridge.ports import StageEventKind as Kind
from growbridge.sim.clock import FakeClock
from growbridge.store import Store
from growbridge.workflow.states import RoundState

DEVICE, OTHER = "SIMULATED", "SIMULATED-B"
SHORT_WAIT = 0.1  # for the writes that do wait for a lock
FULL_WAIT = db_module.BUSY_SECONDS  # the least a wait for a lock takes; without one, milliseconds
TEST_SECONDS = 20.0
FILES = {
    "archive": "archive.sqlite3",
    "collection": "growbridge.sqlite3",
    "workflow": "workflow.sqlite3",
}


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


class Notes:
    """What is true of each reading, noted when it is received; the test keeps it up to date."""

    def __init__(self):
        self.device, self.stage = DEVICE, None
        self.received: list[tuple] = []

    def note(self, at) -> None:
        self.received.append((self.device, self.stage, at))


@pytest.fixture
def notes(monkeypatch):
    kept, sample = Notes(), Store.sample

    def noted(store, data, at=None, *owner):
        kept.note(at)
        sample(store, data, at, *owner)

    monkeypatch.setattr(Store, "sample", noted)
    monkeypatch.setattr(db_module, "BUSY_SECONDS", SHORT_WAIT)
    return kept


@pytest_asyncio.fixture
async def world(tmp_path, notes):
    settings = Settings(
        device=DEVICE,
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
    return await world.boot(channels={"email": RecordingChannel()})


@pytest_asyncio.fixture
async def runtime(world, notes):
    """The first stage is under way."""
    instance = await _boot(world)
    await world.beat(instance)
    world.project, world.round_id = await world.approved_stage(instance)
    world.stages = 1
    notes.stage = STAGE
    await world.beat(instance)
    return instance


@pytest.fixture
def lock(tmp_path):
    """``lock(name)`` takes a file's write lock as another program would; returns the release."""
    held = []

    def take(name):
        other = sqlite3.connect(tmp_path / "data" / FILES[name], isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        held.append(other)
        return other.close

    yield take
    for other in held:
        other.close()


async def _read(world, runtime, count: int = 2) -> None:
    """Readings without a tick: only received."""
    for _ in range(count):
        world.clock.advance(1)
        await runtime.bridge.request("getDevSta")


async def _abort(world, runtime, notes) -> None:
    await runtime.workflow.abort_round(world.round_id, world.operator)
    notes.stage = None


async def _finish(world, runtime, how: str, name: str) -> None:
    """End or stop the stage. Its round stays open, so readings go on belonging to it."""
    flow = runtime.workflow
    if how == "stop":
        await flow.stop_stage(name, world.operator)
        return
    for kind, detail in ((Kind.END_CONDITION_MET, {}), (Kind.END_ACTIONS, {"confirmed": True})):
        event = StageEvent(
            event_id=f"{name}-{kind.value}",
            kind=kind,
            stage_id=name,
            at=world.clock.now(),
            detail=detail,
        )
        await flow.report(event)
    assert flow.stage(name).state.value == "ended"


def _deliver(world, runtime, notes) -> None:
    runtime.workflow.store.update_round(world.round_id, state=RoundState.DELIVERED)
    notes.stage = None


async def _start(world, runtime, notes) -> None:
    """A stage of a new round and a new experiment."""
    flow = runtime.workflow
    world.stages += 1
    name = f"stage-{world.stages}"
    world.round_id = flow.create_round(world.project, "protocol-1", world.operator)
    level = ROUND_LIGHT[flow.store.round_number(world.round_id)]
    sheet = world.sheet(
        world.project,
        id=f"sheet-{world.stages}",
        stage_id=name,
        experiment_id=f"experiment-{name}",
        protocol_id="protocol-1",
        protocol_version=1,
        timed_actions=light_schedule(level),
    )
    findings = flow.submit_run_sheet(world.round_id, sheet, Actor(kind="model", id="planner"))
    assert not [f for f in findings if f.blocking], findings
    flow.approve(name, world.operator)
    await flow.start_stage(name, world.operator)
    notes.stage = name


async def _restart(world, runtime):
    await runtime.stop()
    return await _boot(world)


def _archived(runtime) -> list[tuple]:
    """(device, stage, received at) of every archived sample, in the order stored."""
    rows = runtime.archive.db.query("SELECT id, body FROM samples ORDER BY rowid")
    numbers = [int(row["id"].split(":")[-1]) for row in rows]
    assert numbers == sorted(set(numbers))
    found = []
    for row in rows:
        body = json.loads(row["body"])
        assert row["id"].startswith(body["device_id"] + ":")
        stage = body["stage_id"]
        assert body["experiment_id"] == (None if stage is None else f"experiment-{stage}")
        found.append((body["device_id"], stage, body["received_at"]))
    return found


def _assert_archived_as_received(runtime, notes) -> None:
    for _ in range(3):
        assert runtime.bridge.store.save_waiting()
        runtime.ingest.step(runtime)
    assert _archived(runtime) == notes.received


# --- a stage change, a clock set back, a restart -------------------------------------------------


@pytest.mark.parametrize("where", ["archive", "collection"])
@pytest.mark.parametrize("tick_between", [False, True], ids=["no tick", "tick"])
@pytest.mark.parametrize("step", [0, -40, 7200], ids=["steady", "set back", "set forward"])
async def test_late_readings_go_to_the_stage_they_were_received_in(
    world, runtime, notes, lock, where, tick_between, step
):
    release = lock(where)
    known = len(_archived(runtime))
    await _read(world, runtime)
    await _abort(world, runtime, notes)
    await _read(world, runtime)
    world.clock.jump(step)
    if tick_between:
        await world.beat(runtime)
    await _start(world, runtime, notes)
    await _read(world, runtime, 3)
    if where == "archive":
        await runtime.tick()  # it goes on without the archive
        assert len(_archived(runtime)) == known
    else:
        assert runtime.bridge.store.waiting >= 7
    release()

    _assert_archived_as_received(runtime, notes)

    assert {stage for _, stage, _ in notes.received} == {STAGE, None, "stage-2"}


async def test_a_clock_set_back_inside_a_stage_changes_nothing(world, runtime, notes):
    world.clock.jump(-3600)
    await _read(world, runtime)
    await world.beat(runtime)

    _assert_archived_as_received(runtime, notes)
    assert notes.received[-1][1] == STAGE


async def test_late_readings_keep_their_stage_over_a_restart(world, runtime, notes, lock):
    release = lock("archive")
    await _read(world, runtime)
    await _abort(world, runtime, notes)
    await _read(world, runtime)
    await runtime.stop()
    release()

    restarted = await _boot(world)

    await _start(world, restarted, notes)
    await _read(world, restarted)
    _assert_archived_as_received(restarted, notes)


async def test_stages_change_between_two_readings_without_a_tick(world, runtime, notes):
    for _ in range(2):
        await _read(world, runtime, 1)
        await _abort(world, runtime, notes)
        await _start(world, runtime, notes)
    await _read(world, runtime, 1)

    _assert_archived_as_received(runtime, notes)


@pytest.mark.parametrize("step", [0, -7200, 7200], ids=["steady", "set back", "set forward"])
@pytest.mark.parametrize("how", ["end", "stop"])
@pytest.mark.parametrize("over", ["aborted", "delivered"])
async def test_readings_after_a_stage_are_its_own_and_never_an_earlier_ones(
    world, runtime, notes, step, how, over
):
    """Both rounds stay open for a while; the clock says that the first stage started last."""
    await _finish(world, runtime, "end", STAGE)
    await _read(world, runtime)
    world.clock.jump(step)
    await _start(world, runtime, notes)
    await _read(world, runtime)
    await _finish(world, runtime, how, "stage-2")
    await _read(world, runtime)
    if over == "aborted":
        await _abort(world, runtime, notes)
    else:
        _deliver(world, runtime, notes)
    await _read(world, runtime)

    _assert_archived_as_received(runtime, notes)
    last = [stage for _, stage, _ in notes.received[-6:]]
    assert last == ["stage-2"] * 4 + [None] * 2


async def test_a_backup_that_meets_a_lock_on_the_workflow_delays_no_answer(
    world, runtime, lock, waits, monkeypatch, tmp_path
):
    """The thread of a backup and the readings share the connection and its ``lock``. The readings
    begin while the thread holds it and asks for the file's write lock: it is refused at once."""
    db, asking = runtime.workflow.db, threading.Event()
    await runtime.backups.task
    monkeypatch.setattr(db_module, "BUSY_SECONDS", 5.0)  # how long the thread goes on trying
    begin = db._begin

    def noted(wait):
        asking.set()
        begin(wait)

    monkeypatch.setattr(db, "_begin", noted)
    release = lock("workflow")
    saving = asyncio.create_task(asyncio.to_thread(backup, db, tmp_path / "copy", world.clock))
    async with asyncio.timeout(TEST_SECONDS):
        while not asking.is_set():
            await asyncio.sleep(0.001)
        started = time.monotonic()

        await _read(world, runtime, 3)

        assert time.monotonic() - started < FULL_WAIT and not saving.done()
        assert set(waits) == {0}
        release()
        assert await saving == last_backup(db)


async def test_a_reading_writes_nothing_to_the_workflow(world, runtime, notes, lock):
    """Its stage is only read there, so a lock on the file delays no answer. A write of its own
    would be seen twice: it would note the lock, and wait 5 s for it. A running service never waits
    there; the wait is put back for this test alone, so nothing else may use the connection: the
    first backup, which notes its time there from a thread, has to be over."""
    db = runtime.workflow.db
    await runtime.backups.task
    db.execute("PRAGMA busy_timeout = 5000")
    release = lock("workflow")
    started = time.monotonic()

    await _read(world, runtime, 3)

    assert time.monotonic() - started < FULL_WAIT and db.locked_since is None
    release()
    _assert_archived_as_received(runtime, notes)
    assert [stage for _, stage, _ in notes.received[-3:]] == [STAGE] * 3


async def test_a_reading_during_the_start_is_not_yet_the_new_stages(
    world, runtime, notes, monkeypatch
):
    """The time of the start is taken before the write rights are handed over; the stage begins
    after that."""
    await _abort(world, runtime, notes)
    apply = runtime.workflow._apply

    async def after_a_reading(*args):
        await _read(world, runtime, 1)
        return await apply(*args)

    monkeypatch.setattr(runtime.workflow, "_apply", after_a_reading)
    before = len(notes.received)
    await _start(world, runtime, notes)
    await _read(world, runtime, 1)

    _assert_archived_as_received(runtime, notes)
    assert [stage for _, stage, _ in notes.received[before:]] == [None, "stage-2"]


async def test_readings_while_the_stage_cannot_be_read_belong_to_no_experiment(
    world, runtime, notes, monkeypatch
):
    def unreadable(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(runtime.workflow.store, "receiving_stage", unreadable)
        notes.stage = None
        await _read(world, runtime)
    notes.stage = STAGE
    await _read(world, runtime)

    _assert_archived_as_received(runtime, notes)
    known = runtime.bridge.store.db.execute(
        "SELECT stage_known FROM sample_owners ORDER BY sample DESC LIMIT 4"
    ).fetchall()
    assert known == [(1,), (1,), (0,), (0,)]


# --- another device ------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["archive", "collection"])
async def test_another_devices_readings_are_never_archived_as_this_ones(
    world, runtime, notes, lock, where
):
    """From A to B and back to A, each time with readings that are not archived yet. A's stage
    stays open all the while."""
    for device, stage in ((OTHER, None), (DEVICE, STAGE)):
        release = lock(where)
        await _read(world, runtime, 3)
        release()  # readings that wait are stored at the stop; nothing archives them there
        known = len(_archived(runtime))
        await runtime.stop()
        world.settings = world.settings.model_copy(update={"device": device})
        notes.device, notes.stage = device, stage
        runtime = await _boot(world)
        assert known + 3 <= len(notes.received)
        await _read(world, runtime, 3)

    _assert_archived_as_received(runtime, notes)

    assert {stage for device, stage, _ in notes.received if device == OTHER} == {None}


async def test_a_row_without_an_owner_is_archived_as_an_unknown_devices(world, runtime):
    """A row from before the update, or written by the program before it."""
    runtime.ingest.step(runtime)
    known = len(_archived(runtime))
    sql = "INSERT INTO samples VALUES(?, '{}')"
    runtime.bridge.store.db.execute(sql, (world.clock.now(),))

    runtime.ingest.step(runtime)

    assert [row[:2] for row in _archived(runtime)[known:]] == [("unknown", None)]


# --- any order of events -------------------------------------------------------------------------


async def _change_stage(world, runtime, notes, rng, left_open: list[str]) -> None:
    """One of the changes that are possible now. ``left_open``: earlier rounds not over yet."""
    if world.live:
        how = rng.choice(("end", "stop", "abort"))
        if how == "abort":
            await _abort(world, runtime, notes)
        else:
            await _finish(world, runtime, how, notes.stage)
        world.live = False
        return
    how = rng.choice(("start", "start", "over", "earlier round"))
    if how == "start" and world.stages < 4:  # the protocol has four rounds
        if notes.stage is not None:
            left_open.append(world.round_id)
        await _start(world, runtime, notes)
        world.live = True
    elif how == "over" and notes.stage is not None:
        if rng.random() < 0.5:
            await _abort(world, runtime, notes)
        else:
            _deliver(world, runtime, notes)
    elif how == "earlier round" and left_open:  # changes nothing for the last stage
        await runtime.workflow.abort_round(left_open.pop(), world.operator)


@pytest.mark.parametrize("seed", range(40))
async def test_any_history_is_archived_as_it_was_received(world, runtime, notes, lock, seed):
    rng = random.Random(seed)
    releases, left_open = {}, []
    world.live = True
    events = ("read", "read", "archive", "stage", "stage", "clock", "lock", "lock", "restart")
    for event in rng.choices(events, k=80):
        if event == "read":
            await _read(world, runtime, rng.randint(1, 4))
        elif event == "archive":
            runtime.bridge.save_waiting()
            runtime.ingest.step(runtime)
        elif event == "stage":
            await _change_stage(world, runtime, notes, rng, left_open)
        elif event == "clock":
            world.clock.jump(rng.choice((-3600, -30, 45)))
        elif event == "lock":
            name = rng.choice(("archive", "collection"))
            if name in releases:
                releases.pop(name)()
            else:
                releases[name] = lock(name)
        elif event == "restart" and not releases and not world.live:
            runtime = await _restart(world, runtime)
    for release in releases.values():
        release()

    _assert_archived_as_received(runtime, notes)
