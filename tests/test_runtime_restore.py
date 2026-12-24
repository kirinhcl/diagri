"""The real runtime after its collection file, its archive or both were replaced: every reading that
is still in a file is archived at once and once only, for the device and the stage it was received
in."""

import json
import logging
import shutil
import sqlite3
import sys
from collections import Counter
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge import runtime_ingest
from growbridge.config import Settings
from growbridge.ports import WHOLE_FILE
from growbridge.sim.clock import FakeClock
from growbridge.store import Store

DEVICE, OTHER = "SIMULATED", "SIMULATED-B"
COLLECTION = "growbridge"
IN_BACKUP = ("control", "workflow", "archive", "observer", "compute", "agents")
ALERT = ("source_rewound", "legacy_samples")
FIRST_READINGS = 40  # more than any new file gets in these tests
TICKS = 20


class Notes:
    """Whose each reading is, noted when it is received; the test keeps it up to date."""

    def __init__(self):
        self.device, self.stage = DEVICE, None
        self.received: Counter = Counter()

    def note(self, at) -> None:
        self.received[(self.device, self.stage, at)] += 1


@pytest.fixture
def notes(monkeypatch):
    kept, sample = Notes(), Store.sample

    def noted(store, data, at=None, *owner):
        kept.note(at)
        sample(store, data, at, *owner)

    monkeypatch.setattr(Store, "sample", noted)
    return kept


@pytest_asyncio.fixture
async def world(tmp_path, notes):
    settings = Settings(
        device=DEVICE,
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        auto_research=True,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    instance.kept = tmp_path / "kept"  # files taken away and copies
    instance.kept.mkdir()
    yield instance
    await instance.shutdown()


async def _boot(world):
    return await world.boot(channels={"email": RecordingChannel()})


@pytest_asyncio.fixture
async def runtime(world, notes):
    """A stage is under way and all readings are archived."""
    instance = await _boot(world)
    world.project, world.round_id = await world.approved_stage(instance)
    notes.stage = STAGE
    await _read(world, instance, FIRST_READINGS)
    _archive_all(instance)
    return instance


async def _read(world, runtime, count: int) -> None:
    """Readings without a tick: only received."""
    for _ in range(count):
        world.clock.advance(1)
        await runtime.bridge.request("getDevSta")


def _archive_all(runtime) -> None:
    assert runtime.bridge.store.save_waiting()
    runtime.ingest.step(runtime)


def _path(world, name: str) -> Path:
    return world.settings.data_dir / f"{name}.sqlite3"


def _copy(world, name: str, label: str) -> None:
    """A copy of a database that may be in use."""
    source, target = sqlite3.connect(_path(world, name)), sqlite3.connect(world.kept / label)
    source.backup(target)
    source.close()
    target.close()


def _take_away(world, name: str, label: str) -> None:
    """Move a database away, with the files beside it."""
    for suffix in ("", "-wal", "-shm"):
        path = _path(world, name)
        path = path.with_name(path.name + suffix)
        if path.exists():
            path.rename(world.kept / (label + suffix))


def _put_back(world, name: str, label: str) -> None:
    _take_away(world, name, f"replaced-{name}-{label}")
    shutil.copy(world.kept / label, _path(world, name))


def _rows(runtime) -> set[tuple[int, float]]:
    return set(runtime.bridge.store.db.execute("SELECT rowid, at FROM samples"))


def _stored(runtime) -> list[tuple]:
    """(row number, device, stage, received at) of every archived sample."""
    found = []
    for row in runtime.archive.db.query("SELECT id, body FROM samples ORDER BY rowid"):
        body = json.loads(row["body"])
        device, number = row["id"].split("@")[0].rsplit(":", 1)
        assert device == body["device_id"]
        stage = body["stage_id"]
        assert body["experiment_id"] == (None if stage is None else f"experiment-{stage}")
        found.append((int(number), device, stage, body["received_at"]))
    return found


def _waiting(runtime) -> set[tuple[int, float]]:
    """Rows of the collection file that the archive does not have. By number and time: with this
    clock two readings around a restart have the same time."""
    return _rows(runtime) - {(number, at) for number, _, _, at in _stored(runtime)}


def _open_alerts(runtime, kind: str) -> list:
    return [alert for alert in runtime.book.open() if alert.kind == kind]


# --- the files are replaced ----------------------------------------------------------------------
# Each takes the runtime with all readings archived and returns the one that runs afterwards, and
# the readings that are in no file any more.


async def a_new_file(world, runtime, notes):
    await runtime.stop()
    _take_away(world, COLLECTION, "lost")
    return await _boot(world), Counter()


async def a_new_file_and_another_device(world, runtime, notes):
    await runtime.stop()
    _take_away(world, COLLECTION, "lost")
    world.settings = world.settings.model_copy(update={"device": OTHER})
    notes.device, notes.stage = OTHER, None
    return await _boot(world), Counter()


async def an_older_copy(world, runtime, notes):
    _copy(world, COLLECTION, "older")
    await _read(world, runtime, 30)
    _archive_all(runtime)
    await runtime.stop()
    _put_back(world, COLLECTION, "older")
    return await _boot(world), Counter()


async def an_emptied_table(world, runtime, notes):
    """By another program, while the service runs."""
    other = sqlite3.connect(_path(world, COLLECTION))
    with other:
        other.execute("DELETE FROM samples")
    other.close()
    return runtime, Counter()


async def a_file_moved_away_in_use(world, runtime, notes):
    """The service goes on with the file it has open; the next start makes a new one."""
    _take_away(world, COLLECTION, "moved")
    await _read(world, runtime, 5)
    _archive_all(runtime)
    assert _waiting(runtime) == set()
    await runtime.stop()
    return await _boot(world), Counter()


async def an_older_archive(world, runtime, notes):
    """The collection file stays: it has the readings since the backup."""
    _copy(world, "archive", "older")
    await _read(world, runtime, 30)
    _archive_all(runtime)
    await runtime.stop()
    _put_back(world, "archive", "older")
    return await _boot(world), Counter()


async def an_older_archive_and_a_new_file(world, runtime, notes):
    _copy(world, "archive", "older")
    known = notes.received.copy()
    await _read(world, runtime, 30)
    _archive_all(runtime)
    await runtime.stop()
    _put_back(world, "archive", "older")
    _take_away(world, COLLECTION, "lost")
    lost = notes.received - known
    return await _boot(world), lost


async def the_first_file_again(world, runtime, notes):
    """It still has readings that were not archived when it was exchanged for a new one."""
    await _read(world, runtime, 3)
    assert len(_waiting(runtime)) == 3
    await runtime.stop()
    _take_away(world, COLLECTION, "first")
    runtime = await _boot(world)
    await _read(world, runtime, 10)
    _archive_all(runtime)
    await runtime.stop()
    _put_back(world, COLLECTION, "first")
    return await _boot(world), Counter()


@pytest.mark.parametrize(
    "replace",
    [
        a_new_file,
        a_new_file_and_another_device,
        an_older_copy,
        an_emptied_table,
        a_file_moved_away_in_use,
        an_older_archive,
        an_older_archive_and_a_new_file,
        the_first_file_again,
    ],
)
async def test_after_any_replacement_new_readings_are_archived_at_once_and_once(
    world, runtime, notes, replace
):
    runtime, lost = await replace(world, runtime, notes)
    before = sum(notes.received.values())

    for _ in range(TICKS):
        await world.beat(runtime)
        assert _open_alerts(runtime, ALERT[0]) == []
    _archive_all(runtime)  # what the last tick itself received

    assert sum(notes.received.values()) >= before + TICKS
    assert _waiting(runtime) == set()
    assert Counter(row[1:] for row in _stored(runtime)) == notes.received - lost
    assert _open_alerts(runtime, "tick_step") == []


async def test_after_a_restore_the_readings_since_the_backup_keep_their_stage(
    world, runtime, notes
):
    """All six databases go back to a time when the stage was under way; it had been aborted since.
    The restored workflow does not know that, the collection file does."""
    names = [name for name in IN_BACKUP if _path(world, name).exists()]
    for name in names:
        _copy(world, name, f"backup-{name}")
    await _read(world, runtime, 5)
    await runtime.workflow.abort_round(world.round_id, world.operator)
    notes.stage = None
    await _read(world, runtime, 5)
    _archive_all(runtime)
    await runtime.stop()
    for name in names:
        _put_back(world, name, f"backup-{name}")
    notes.stage = STAGE  # by the restored workflow it is under way

    restored = await _boot(world)
    for _ in range(3):
        await world.beat(restored)
    _archive_all(restored)

    assert _waiting(restored) == set()
    assert Counter(row[1:] for row in _stored(restored)) == notes.received
    assert sum(n for (_, stage, _), n in notes.received.items() if stage is None) >= 5


# --- an alert the version before left open -------------------------------------------------------


def _leave_alert(runtime) -> None:
    params = {"top_rowid": 4, "cursor": 9}
    runtime.book.raise_alert(*ALERT, "critical", "left open", code=ALERT[0], params=params)
    runtime.ingest = runtime_ingest.SampleIngest()  # as after a start


@pytest.fixture
def small_steps(monkeypatch):
    """At most ten rows a step."""
    monkeypatch.setattr(runtime_ingest, "BATCH", 5)
    monkeypatch.setattr(runtime_ingest, "BATCHES_PER_TICK", 2)


@pytest.fixture
def tries(runtime, monkeypatch):
    """The tries to close the alert; ``tries.broken = True`` makes them fail."""

    class Tries(list):
        broken = False

    made, resolve = Tries(), runtime.book.resolve

    def noted(kind, *args, **kwargs):
        if kind == ALERT[0]:
            made.append(kind)
            if made.broken:
                raise RuntimeError("disk")
        return resolve(kind, *args, **kwargs)

    monkeypatch.setattr(runtime.book, "resolve", noted)
    return made


async def test_an_old_alert_closes_once_all_waiting_rows_are_archived(
    world, runtime, small_steps, tries
):
    _leave_alert(runtime)
    await _read(world, runtime, 22)

    for left in (12, 2):
        runtime.ingest.step(runtime)
        assert len(_waiting(runtime)) == left
        assert len(_open_alerts(runtime, ALERT[0])) == 1
    assert tries == []
    runtime.ingest.step(runtime)

    assert _waiting(runtime) == set()
    assert _open_alerts(runtime, ALERT[0]) == []
    await _read(world, runtime, 1)
    runtime.ingest.step(runtime)
    assert len(tries) == 1  # not at every step from now on


async def test_closing_an_old_alert_is_tried_again_until_it_is_stored(world, runtime, tries):
    _leave_alert(runtime)
    tries.broken = True
    for count in (1, 2):
        runtime.ingest.step(runtime)
        assert len(tries) == count  # once a step
    assert len(_open_alerts(runtime, ALERT[0])) == 1

    tries.broken = False
    runtime.ingest.step(runtime)
    runtime.ingest.step(runtime)

    assert _open_alerts(runtime, ALERT[0]) == []
    assert len(tries) == 3


async def test_an_old_alert_stays_open_while_the_rows_wait_for_a_locked_archive(
    world, runtime, tries
):
    _leave_alert(runtime)
    await _read(world, runtime, 3)
    other = sqlite3.connect(_path(world, "archive"), isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    runtime.ingest.step(runtime)
    assert len(_waiting(runtime)) == 3 and tries == []
    other.close()

    runtime.ingest.step(runtime)

    assert _waiting(runtime) == set() and _open_alerts(runtime, ALERT[0]) == []


# --- the log -------------------------------------------------------------------------------------


async def test_a_file_that_does_not_match_is_logged_once_when_its_rows_are_stored(
    world, runtime, notes, caplog, small_steps
):
    caplog.set_level(logging.WARNING, logger=runtime_ingest.__name__)

    def logged() -> int:
        return sum("does not match" in record.getMessage() for record in caplog.records)

    runtime.ingest.step(runtime)
    await an_emptied_table(world, runtime, notes)
    runtime.ingest.step(runtime)
    assert logged() == 0  # nothing to archive yet
    await _read(world, runtime, 12)
    other = sqlite3.connect(_path(world, "archive"), isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    runtime.ingest.step(runtime)
    assert logged() == 0
    other.close()

    for _ in range(3):
        runtime.ingest.step(runtime)

    assert _waiting(runtime) == set()
    assert logged() == 1


# --- a rollback ----------------------------------------------------------------------------------


class StepOfTheVersionBefore:
    """It stopped, with an alert that nothing closed, while the file ended below the cursor of the
    device in use."""

    def step(self, runtime) -> None:
        progress, source = runtime.archive.progress, runtime.source
        params = {"top_rowid": source.top(), "cursor": progress.lines().get(runtime._device, 0)}
        if params["top_rowid"] < params["cursor"]:
            runtime.alert(*ALERT, "stopped", code=ALERT[0], params=params)
            return
        batch = source.read_after(progress.reached(source), runtime_ingest.BATCH)
        runtime.archive.ingest(batch, runtime._device)


@pytest.mark.parametrize("ticks", [3, FIRST_READINGS + 5], ids=["file short", "file longer"])
async def test_after_a_rollback_and_a_new_update_nothing_is_missing_or_twice(
    world, runtime, notes, ticks
):
    runtime, _ = await a_new_file(world, runtime, notes)
    for _ in range(3):
        await world.beat(runtime)
    _archive_all(runtime)
    assert runtime.archive.progress.lines()[WHOLE_FILE] < FIRST_READINGS
    await runtime.stop()

    old = await _boot(world)
    old.ingest = StepOfTheVersionBefore()
    for _ in range(ticks):
        await world.beat(old)
    assert len(_open_alerts(old, ALERT[0])) == 1
    await old.stop()

    updated = await _boot(world)
    await world.beat(updated)
    _archive_all(updated)
    assert _waiting(updated) == set()
    assert Counter(row[1:] for row in _stored(updated)) == notes.received
    assert _open_alerts(updated, ALERT[0]) == []
