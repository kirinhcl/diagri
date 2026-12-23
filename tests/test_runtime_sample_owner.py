"""The real runtime: every reading is archived once, in the order received, for the device it came
from and the stage under way when it was received, however late it is stored or archived."""

import json
import random
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import ROUND_LIGHT, STAGE, RecordingChannel, World, light_schedule, local

from growbridge.archive import db as db_module
from growbridge.config import Settings
from growbridge.ports import Actor
from growbridge.sim.clock import FakeClock
from growbridge.store import Store

DEVICE, OTHER = "SIMULATED", "SIMULATED-B"
SHORT_WAIT = 0.1  # for the writes that do wait for a lock
FILES = {"archive": "archive.sqlite3", "collection": "growbridge.sqlite3"}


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
        patch.setattr(runtime.workflow.store, "active", unreadable)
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


@pytest.mark.parametrize("seed", range(8))
async def test_any_history_is_archived_as_it_was_received(world, runtime, notes, lock, seed):
    rng = random.Random(seed)
    releases = {}
    events = ("read", "read", "archive", "stage", "clock", "lock", "lock", "restart")
    for event in rng.choices(events, k=80):
        if event == "read":
            await _read(world, runtime, rng.randint(1, 4))
        elif event == "archive":
            runtime.bridge.save_waiting()
            runtime.ingest.step(runtime)
        elif event == "stage" and notes.stage is not None:
            await _abort(world, runtime, notes)
        elif event == "stage" and world.stages < 4:  # the protocol has four rounds
            await _start(world, runtime, notes)
        elif event == "clock":
            world.clock.jump(rng.choice((-3600, -30, 45)))
        elif event == "lock":
            name = rng.choice(tuple(FILES))
            if name in releases:
                releases.pop(name)()
            else:
                releases[name] = lock(name)
        elif event == "restart" and not releases:
            runtime = await _restart(world, runtime)
    for release in releases.values():
        release()

    _assert_archived_as_received(runtime, notes)
