"""A freeze in two steps: the files are prepared in a thread from one point in time, and only the
registration, one transaction on the event loop, makes the snapshot exist."""

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from growbridge.archive import snapshot as snap
from growbridge.archive.ids import canonical_json, iter_json_lines, json_lines
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    ManualMeasurement,
    SampleRecord,
    TaskRecord,
)
from growbridge.archive.store import Archive
from growbridge.planning.manual_tasks import Occurrence
from growbridge.ports import ActionKey, Denied
from growbridge.sim.clock import START

END = START + 10
LIMITS = (START, END, 1, 2)
STUCK_SECONDS = 5.0  # a step that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0


def put(archive, index, **fields):
    base = dict(
        id=f"d:{index}",
        experiment_id="exp-1",
        stage_id="veg",
        device_id="d",
        captured_at=None,
        received_at=START + index % 10,
        clock_synced=True,
        data={"sensor": {"temp": 24.0}, "light": {"level": 70, "on": 1}},
    )
    archive.append_sample(SampleRecord(**{**base, **fields}))


def measure(archive, ident="m1", **fields):
    base = dict(
        id=ident,
        experiment_id="exp-1",
        batch="b",
        plant_id="p",
        layout_version="L",
        measured_at=START + 5,
        position="top",
        method="ruler",
        metric="canopy_area_growth",
        value=3.0,
        unit="cm2",
        operator="alice",
    )
    archive.add_measurement(ManualMeasurement(**{**base, **fields}))


def folder(archive, ident):
    return archive.root / "snapshots" / ident


def folders(archive):
    return sorted(p.name for p in (archive.root / "snapshots").glob("*"))


def record_ids(archive, ident):
    wanted = "SELECT record_id FROM snapshot_records WHERE snapshot_id = ?"
    rows = archive.db.query(wanted, (ident,))
    return {row["record_id"] for row in rows}


def in_thread(archive, clock, admit=lambda directory: None, **options):
    return snap.freeze_in_thread(archive, "exp-1", clock, *LIMITS, admit=admit, **options)


class Gate:
    """Makes the first caller wait, on its own thread, until the loop opens the gate."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = True

    def wait(self):
        if not self.entered.is_set():
            self.entered.set()
            self.released_in_time &= self.release.wait(STUCK_SECONDS)

    async def reached(self):
        while not self.entered.is_set():
            await asyncio.sleep(0.001)

    async def during(self, operation, change=lambda: None):
        """Run ``operation``; the loop makes ``change`` while the thread waits."""
        running = asyncio.ensure_future(operation)
        try:
            await asyncio.wait_for(self.reached(), TEST_SECONDS)
            change()
            self.release.set()
            return await asyncio.wait_for(running, TEST_SECONDS)
        finally:
            self.release.set()
            assert self.released_in_time, "the event loop was blocked by the thread"


@pytest.fixture
def pinned(monkeypatch):
    """Holds the first freeze just after its point in time is fixed, before it reads a row."""
    gate, real = Gate(), Archive.at_one_time

    @contextmanager
    def held(self):
        with real(self) as view:
            gate.wait()
            yield view

    monkeypatch.setattr(Archive, "at_one_time", held)
    yield gate
    gate.release.set()


@pytest.fixture
def batching(monkeypatch):
    """Holds the first freeze as it is about to store its second batch of sample ids."""
    monkeypatch.setattr(snap, "SAMPLE_ID_BATCH", 3)
    gate, real, gate.sizes = Gate(), Archive.add_snapshot_samples, []

    def held(self, snapshot_id, sample_ids):
        assert self.db.depth == 0  # each batch is a transaction of its own
        if gate.sizes:
            gate.wait()
        gate.sizes.append(len(sample_ids))
        return real(self, snapshot_id, sample_ids)

    monkeypatch.setattr(Archive, "add_snapshot_samples", held)
    yield gate
    gate.release.set()


# --- the files --------------------------------------------------------------------------------


def _lines(items) -> bytes:
    """A file of these records, as every snapshot so far has been written."""
    rows = [i if isinstance(i, dict) else i.model_dump(mode="json") for i in items]
    return "".join(canonical_json(row) + "\n" for row in rows).encode()


SCHEDULE = [Occurrence(task_id="photo-am", kind="photo", due_at=START + 4)]


def _full_window(archive):
    """Records of every kind in the window, with characters JSON leaves unescaped."""
    for index in range(4):
        put(archive, index)
    put(archive, 4, data={"sensor": {"temp": 21}, "note": "冠层\u2028é"}, captured_at=START + 4.25)
    put(archive, 5, clock_synced=False)
    put(archive, 6, received_at=END + 1)  # after the window
    measure(archive)
    measure(archive, "m2", corrects="m1", value=4.5)
    archive.record_intervention("exp-1", "veg", "water", {"ml": 100}, "alice")
    archive.open_frozen("temp", 24.0, START + 1)
    archive.append_action(
        ActionRecord(
            request_id="r1",
            state=ActionState.CONFIRMED,
            channel=Channel.LIGHT,
            planned_level=70,
            right_number=1,
            right_kind="stage",
            trigger="timed",
            created_at=START + 2,
            experiment_id="exp-1",
        )
    )
    archive.add_task_record(
        TaskRecord(
            id="t1",
            experiment_id="exp-1",
            stage_id="veg",
            task_id="photo-am",
            kind="photo",
            due_at=START + 4,
            outcome="done",
            done_at=START + 5,
            operator="alice",
            recorded_at=START + 5,
        )
    )


async def test_every_file_keeps_its_content_however_the_stage_is_frozen(archive, clock):
    _full_window(archive)
    samples = archive.samples("exp-1", START, END)
    expected = {
        "samples.jsonl": _lines(s for s in samples if s.clock_synced),
        "samples_untrusted.jsonl": _lines(s for s in samples if not s.clock_synced),
        "actions.jsonl": _lines(archive.actions("exp-1")),
        "measurements.jsonl": _lines(archive.measurements("exp-1", include_corrected=True)),
        "interventions.jsonl": _lines(archive.interventions("exp-1")),
        "frozen_periods.jsonl": _lines(archive.frozen_periods(START, END)),
        "manual_tasks.jsonl": _lines(SCHEDULE),
        "task_records.jsonl": _lines(archive.task_records("exp-1")),
    }

    direct = snap.freeze(archive, "exp-1", clock, *LIMITS, schedule=SCHEDULE)
    threaded = await in_thread(archive, clock, schedule=SCHEDULE)

    written = {name: (folder(archive, direct.id) / name).read_bytes() for name in expected}
    assert written == expected and all(expected.values())
    assert written["samples.jsonl"].splitlines()[0] == (
        b'{"captured_at":null,"clock_synced":true,"data":{"light":{"level":70,"on":1},'
        b'"sensor":{"temp":24.0}},"device_id":"d","experiment_id":"exp-1","id":"d:0",'
        b'"quality":"ok","received_at":1800000000.0,"source":"planned","stage_id":"veg"}'
    )
    assert set(direct.files) == {*expected, "catalog.json"}
    assert threaded.files == direct.files
    assert (threaded.coverage, threaded.gaps) == (direct.coverage, direct.gaps)
    manifests = [
        json.loads((folder(archive, s.id) / "manifest.json").read_text())
        for s in (direct, threaded)
    ]
    for manifest in manifests:
        assert (manifest.pop("id"), manifest.pop("version")) in [(direct.id, 1), (threaded.id, 2)]
    assert manifests[0] == manifests[1]
    assert manifests[0]["manual_tasks_judged_at"] == clock.now()
    assert snap.verify(archive, direct.id) and snap.verify(archive, threaded.id)


async def test_what_is_recorded_after_the_point_in_time_is_in_no_file(archive, clock, pinned):
    put(archive, 1)
    measure(archive)
    before = clock.now()

    def change():
        clock.advance(5)
        put(archive, 2)
        put(archive, 3, clock_synced=False)
        measure(archive, "m2")
        archive.record_intervention("exp-1", "veg", "water", {}, "alice")

    shot = await pinned.during(in_thread(archive, clock), change)

    ids = {
        name: [
            json.loads(line)["id"]
            for line in iter_json_lines(folder(archive, shot.id) / f"{name}.jsonl")
        ]
        for name in ("samples", "samples_untrusted", "measurements", "interventions")
    }
    assert ids == {
        "samples": ["d:1"],
        "samples_untrusted": [],
        "measurements": ["m1"],
        "interventions": [],
    }
    assert record_ids(archive, shot.id) == {"d:1", "m1"}
    assert shot.created_at == before  # the time everything in it was judged at


# --- the registration ---------------------------------------------------------------------------


async def test_a_correction_during_the_preparation_marks_the_snapshot_invalid(
    archive, clock, pinned
):
    measure(archive)

    shot = await pinned.during(
        in_thread(archive, clock), lambda: measure(archive, "m2", corrects="m1", value=9.0)
    )

    assert archive.is_invalid(shot.id)


async def test_a_correction_of_other_data_leaves_the_snapshot_valid(archive, clock, pinned):
    measure(archive)
    measure(archive, "later", measured_at=END + 100)  # outside the window
    measure(archive, "old")
    measure(archive, "old-2", corrects="old")  # both are in the snapshot: known when it froze

    shot = await pinned.during(
        in_thread(archive, clock), lambda: measure(archive, "later-2", corrects="later")
    )

    assert not archive.is_invalid(shot.id)


async def test_a_snapshot_registered_meanwhile_takes_the_earlier_version(archive, clock, pinned):
    put(archive, 1)
    others = []

    shot = await pinned.during(
        in_thread(archive, clock),
        lambda: others.append(snap.freeze(archive, "exp-1", clock, *LIMITS)),
    )

    assert (others[0].version, shot.version) == (1, 2)
    for each in (others[0], shot):
        manifest = json.loads((folder(archive, each.id) / "manifest.json").read_text())
        assert manifest["version"] == each.version == archive.snapshot(each.id).version
        assert snap.verify(archive, each.id)


async def test_a_clock_that_loses_sync_during_the_preparation_registers_nothing(
    archive, clock, pinned
):
    put(archive, 1)

    with pytest.raises(Denied) as caught:
        await pinned.during(in_thread(archive, clock), lambda: setattr(clock, "synced", False))

    assert (caught.value.code, caught.value.reason) == ("clock_unsynced", "clock_unsynced")
    assert archive.snapshots("exp-1") == () and folders(archive) == []


async def test_the_caller_checks_the_prepared_files_just_before_the_registration(archive, clock):
    measure(archive)
    seen = []

    def admit(directory):
        assert threading.current_thread() is threading.main_thread()
        assert archive.snapshots("exp-1") == ()
        seen.append((directory.name, (directory / "measurements.jsonl").exists()))

    shot = await in_thread(archive, clock, admit)

    assert seen == [(shot.id, True)]


class FullDisk:
    """A catalog whose record cannot be written."""

    def snapshot_record(self, names):
        raise OSError("no space left on device")


def _refuse(*args):
    raise RuntimeError("refused")


@pytest.mark.parametrize("step", ["files", "admit", "ids", "row", "corrections"])
async def test_a_freeze_that_fails_leaves_no_snapshot_and_no_folder(
    archive, clock, monkeypatch, step
):
    put(archive, 1)
    measure(archive)
    options = {}
    if step == "files":
        options["catalog"] = FullDisk()
    elif step == "admit":
        options["admit"] = _refuse
    else:
        name = {
            "ids": "add_snapshot_samples",
            "row": "save_snapshot",
            "corrections": "corrected_after",
        }[step]
        monkeypatch.setattr(archive, name, _refuse)

    with pytest.raises((OSError, RuntimeError)):
        await in_thread(archive, clock, **options)
    if step != "admit":
        with pytest.raises((OSError, RuntimeError)):
            snap.freeze(archive, "exp-1", clock, *LIMITS, **options)

    assert archive.snapshots("exp-1") == () and folders(archive) == []
    assert archive.db.depth == 0


# --- the sample ids ---------------------------------------------------------------------------


async def test_the_sample_ids_are_stored_in_batches_the_loop_can_write_between(
    archive, clock, batching
):
    for index in range(7):
        put(archive, index, clock_synced=index != 3)
    measure(archive)

    shot = await batching.during(in_thread(archive, clock), lambda: put(archive, 90))

    assert batching.sizes == [3, 3, 1]
    assert record_ids(archive, shot.id) == {*(f"d:{i}" for i in range(7)), "m1"}


def test_a_direct_freeze_stores_every_id_too(archive, clock):
    for index in range(7):
        put(archive, index)
    measure(archive)

    shot = snap.freeze(archive, "exp-1", clock, *LIMITS)

    assert record_ids(archive, shot.id) == {*(f"d:{i}" for i in range(7)), "m1"}


# --- cancelling ---------------------------------------------------------------------------------


async def _threads_end():
    """Every worker thread has finished, as ``asyncio.run`` waits for them when serving stops."""
    await asyncio.get_running_loop().shutdown_default_executor()


async def _cancelled_at(gate, operation):
    """Cancel ``operation`` while its thread waits: it ends at once, before the thread does."""
    running = asyncio.create_task(operation)
    await asyncio.wait_for(gate.reached(), TEST_SECONDS)
    running.cancel()
    await asyncio.wait([running], timeout=TEST_SECONDS)
    assert running.cancelled() and not gate.release.is_set()
    gate.release.set()
    await _threads_end()
    assert gate.released_in_time


async def test_a_freeze_cancelled_while_it_reads_stops_soon_and_leaves_nothing(
    archive, clock, pinned, monkeypatch
):
    monkeypatch.setattr(snap, "STOP_CHECK_ROWS", 2)
    for index in range(9):
        put(archive, index)
    read, real = [], Archive.iter_samples

    def counted(self, *args):
        for sample in real(self, *args):
            read.append(sample.id)
            yield sample

    monkeypatch.setattr(Archive, "iter_samples", counted)

    await _cancelled_at(pinned, in_thread(archive, clock))

    assert len(read) <= 2
    assert archive.snapshots("exp-1") == () and folders(archive) == []


async def test_a_freeze_cancelled_just_as_its_files_are_written_leaves_nothing(
    archive, clock, pinned
):
    put(archive, 1)
    worker = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(worker)
    running = asyncio.create_task(in_thread(archive, clock))
    await asyncio.wait_for(pinned.reached(), TEST_SECONDS)
    pinned.release.set()
    worker.submit(lambda: None).result(TEST_SECONDS)  # the one worker is done with the files,
    assert len(folders(archive)) == 1  # and the loop has not been told yet
    running.cancel()
    await asyncio.wait([running], timeout=TEST_SECONDS)

    assert running.cancelled()
    await _threads_end()
    assert archive.snapshots("exp-1") == () and folders(archive) == []


async def test_a_freeze_cancelled_between_batches_leaves_no_snapshot(archive, clock, batching):
    for index in range(7):
        put(archive, index)

    await _cancelled_at(batching, in_thread(archive, clock))

    assert batching.sizes == [3, 3]  # the third batch never started
    assert archive.snapshots("exp-1") == () and folders(archive) == []


async def test_a_cancelled_look_at_the_data_stops_reading(archive, pinned, monkeypatch):
    monkeypatch.setattr(snap, "STOP_CHECK_ROWS", 2)
    for index in range(9):
        put(archive, index)
    seen, real = [], snap._is_valid
    monkeypatch.setattr(snap, "_is_valid", lambda s: seen.append(s.id) or real(s))

    await _cancelled_at(pinned, snap.sample_summary_in_thread(archive, "exp-1", *LIMITS))

    assert len(seen) <= 2


# --- the read-only connection -------------------------------------------------------------------


def test_a_reader_sees_one_moment_and_cannot_write(archive, db):
    put(archive, 1)
    count = "SELECT COUNT(*) AS n FROM samples"

    with db.reader() as reader:
        put(archive, 2)  # the archive's own connection still writes
        assert (reader.one(count)["n"], db.one(count)["n"]) == (1, 2)
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("DELETE FROM samples")
        with pytest.raises(sqlite3.OperationalError), reader.transaction():
            pass

    with pytest.raises(sqlite3.ProgrammingError):
        reader.one(count)
    assert len(archive.samples("exp-1")) == 2


def test_a_reader_is_closed_after_an_error(db):
    with pytest.raises(ValueError), db.reader() as reader:
        raise ValueError
    with pytest.raises(sqlite3.ProgrammingError):
        reader.one("SELECT 1")


def test_the_archive_at_one_time_reads_through_that_connection(archive):
    put(archive, 1)
    measure(archive)

    with archive.at_one_time() as view:
        put(archive, 2)
        measure(archive, "m2")
        assert [s.id for s in view.iter_samples("exp-1", START, END)] == ["d:1"]
        assert view.samples("exp-1") == tuple(view.iter_samples("exp-1", START, END))
        assert [m.id for m in view.measurements("exp-1")] == ["m1"]

    assert len(archive.samples("exp-1")) == 2


# --- action records known to be missing ---------------------------------------------------------


async def test_the_manifest_names_what_was_missing_before_or_after_the_files_were_read(
    archive, clock, pinned
):
    put(archive, 1)
    missing = {ActionKey("written-meanwhile", START), ActionKey("both", START)}

    def change():
        missing.remove(ActionKey("written-meanwhile", START))
        missing.add(ActionKey("late", START))

    shot = await pinned.during(in_thread(archive, clock, missing=lambda: missing), change)

    manifest = json.loads((folder(archive, shot.id) / "manifest.json").read_text())
    assert manifest["actions_not_archived"] == ["both", "late", "written-meanwhile"]
    assert snap.actions_not_archived(archive, shot.id) == ("both", "late", "written-meanwhile")
    assert snap.verify(archive, shot.id)


async def test_the_manifest_names_what_was_missing_only_as_the_files_were_read(
    archive, clock, pinned
):
    """The copy failed after the first question and was made good before the last one."""
    put(archive, 1)
    missing = set()

    shot = await pinned.during(
        in_thread(archive, clock, lambda directory: missing.clear(), missing=lambda: missing),
        lambda: missing.add(ActionKey("in-between", START)),
    )

    assert snap.actions_not_archived(archive, shot.id) == ("in-between",)


async def test_the_manifest_tells_two_missing_actions_with_one_request_id_apart(archive, clock):
    put(archive, 1)
    missing = [ActionKey("b", None), ActionKey("a", 60.5), ActionKey("a", 7.0)]

    shot = await in_thread(archive, clock, missing=lambda: missing)

    manifest = json.loads((folder(archive, shot.id) / "manifest.json").read_text())
    assert manifest["actions_not_archived_keys"] == [
        {"request_id": "a", "created_at": 7.0},
        {"request_id": "a", "created_at": 60.5},
        {"request_id": "b", "created_at": None},  # its ledger row could not be read
    ]
    assert manifest["actions_not_archived"] == ["a", "a", "b"]  # one for each action
    assert snap.actions_not_archived(archive, shot.id) == ("a", "a", "b")


@pytest.mark.parametrize("known_first", [True, False])
async def test_an_action_named_with_and_without_its_time_counts_once(
    archive, clock, pinned, known_first
):
    """Its ledger row could be read at one of the moments the freeze asks, and not at another."""
    put(archive, 1)
    answers = [ActionKey("a", 7.0), ActionKey("a", None)]
    missing = {answers[not known_first]}

    def change():
        missing.clear()
        missing.update({answers[known_first], ActionKey("b", None)})

    shot = await pinned.during(in_thread(archive, clock, missing=lambda: missing), change)

    manifest = json.loads((folder(archive, shot.id) / "manifest.json").read_text())
    assert manifest["actions_not_archived_keys"] == [
        {"request_id": "a", "created_at": 7.0},
        {"request_id": "b", "created_at": None},
    ]
    assert manifest["actions_not_archived"] == ["a", "b"]


async def test_a_manifest_from_before_the_keys_still_names_its_requests(archive, clock):
    put(archive, 1)
    shot = await in_thread(archive, clock)
    path = folder(archive, shot.id) / "manifest.json"
    old = {**json.loads(path.read_text()), "actions_not_archived": ["a", "b"]}
    path.write_text(json.dumps(old))

    assert snap.actions_not_archived(archive, shot.id) == ("a", "b")


async def test_with_nothing_missing_the_manifest_is_as_it_always_was(archive, clock):
    put(archive, 1)

    before = await in_thread(archive, clock)
    shot = await in_thread(archive, clock, missing=lambda: (), compared=lambda: True)

    first, second = (
        json.loads((folder(archive, ident) / "manifest.json").read_text())
        for ident in (before.id, shot.id)
    )
    assert first.keys() == second.keys() and "actions_not_archived" not in second
    assert "actions_not_archived_keys" not in second
    assert "actions_not_fully_compared" not in second
    assert snap.actions_not_archived(archive, shot.id) == ()
    assert snap.actions_compared(archive, shot.id)


@pytest.mark.parametrize("answers", [(False, True), (True, False), (False, False)])
async def test_the_manifest_says_when_the_actions_were_not_all_compared(archive, clock, answers):
    """Compared after the files were read is too late: what they lack may be written by then."""
    put(archive, 1)
    told = iter(answers)

    shot = await in_thread(archive, clock, compared=lambda: next(told))

    manifest = json.loads((folder(archive, shot.id) / "manifest.json").read_text())
    assert manifest["actions_not_fully_compared"] is True
    assert not snap.actions_compared(archive, shot.id)
    assert snap.verify(archive, shot.id)


# --- long JSON-lines files ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        '{"a":1}\n{"b":2}\n',
        '{"a":1}\n\n{"b":2}',  # an empty line, and a last line cut short
        '{"a":"x\u2028y\u2029z\u0085"}\n{"b":"é冠"}\n',
    ],
)
def test_a_file_read_line_by_line_gives_the_same_lines(tmp_path, text):
    path = tmp_path / "rows.jsonl"
    path.write_text(text, encoding="utf-8")

    assert list(iter_json_lines(path)) == json_lines(text)
