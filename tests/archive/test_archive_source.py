import json
import random
import time

import pytest

from growbridge.archive.models import SampleRecord
from growbridge.archive.source import LegacySampleSource, SourceRewound, protect_history
from growbridge.ports import UNKNOWN_DEVICE
from growbridge.reading_queue import RowOwner
from growbridge.sim.clock import START
from growbridge.store import Store

DAY = 86400


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "legacy" / "growbridge.db")
    yield s
    s.close()


def insert(store, age_days, now=START, **data):
    store.db.execute(
        "INSERT INTO samples VALUES(?, ?)", (now - age_days * DAY, json.dumps(data or {"t": 1}))
    )
    store.db.commit()


def remaining(store):
    return [r[0] for r in store.db.execute("SELECT rowid FROM samples ORDER BY rowid")]


def test_legacy_source_reads_rows_after_cursor_in_order(store, clock):
    for age in (3, 2, 1):
        insert(store, age, t=age)
    source = LegacySampleSource(store, clock)

    first = source.read_after(0, 2)
    rest = source.read_after(first[-1].cursor, 10)

    assert [s.cursor for s in first] == [1, 2]
    assert [s.cursor for s in rest] == [3]
    assert first[0].received_at == START - 3 * DAY
    assert first[0].captured_at is None
    assert first[0].data == {"t": 3}
    assert source.read_after(3, 10) == []


def test_each_row_comes_with_the_owner_stored_with_it(store, clock):
    store.sample({"n": 1}, START, RowOwner("A", True, "exp-1", "veg"))
    store.sample({"n": 2}, START, RowOwner("A", True))  # no stage was under way
    store.sample({"n": 3}, START, RowOwner("B", False))  # the stage could not be read
    insert(store, 0)  # a row from before owners were stored
    insert(store, 0)
    # left behind by an earlier row of that number: received at another time
    store.db.execute("INSERT INTO sample_owners VALUES(5, ?, 'B', 1, 'exp-9', 'x')", (START - 1,))

    rows = LegacySampleSource(store, clock).read_after(0, 10)

    assert [(r.cursor, r.device_id, r.experiment_id, r.stage_id) for r in rows] == [
        (1, "A", "exp-1", "veg"),
        (2, "A", None, None),
        (3, "B", None, None),
        (4, UNKNOWN_DEVICE, None, None),
        (5, UNKNOWN_DEVICE, None, None),
    ]


# --- how far this file is archived ---------------------------------------------------------------


def before(archive, store, device) -> None:
    """The archive step of the program before owners were stored: a cursor for each device."""
    row = archive.db.one("SELECT cursor FROM ingest_cursor WHERE device_id = ?", (device,))
    cursor = row["cursor"] if row else 0
    top = store.db.execute("SELECT COALESCE(MAX(rowid), 0) FROM samples").fetchone()[0]
    if top < cursor:
        raise SourceRewound(top, cursor)
    rows = store.db.execute("SELECT rowid, at, data FROM samples WHERE rowid > ?", (cursor,))
    for number, at, data in rows.fetchall():
        fields = {"received_at": at, "captured_at": None, "clock_synced": True}
        fields |= {"experiment_id": None, "stage_id": None, "data": json.loads(data)}
        archive.append_sample(SampleRecord(id=f"{device}:{number}", device_id=device, **fields))
        cursor = number
    archive.db.execute("INSERT OR REPLACE INTO ingest_cursor VALUES(?, ?)", (device, cursor))


def now_step(archive, store, clock, device, limit=7) -> None:
    """The archive step of this program."""
    source = LegacySampleSource(store, clock)
    source.check(archive.progress.lines().get(device, 0))
    while batch := source.read_after(archive.cursor(source), limit):
        archive.ingest(batch, device)


def receive(store, count, device=None, start=START) -> None:
    owner = None if device is None else RowOwner(device, True, "exp-1", "veg")
    for _ in range(count):
        number = store.db.execute("SELECT COALESCE(MAX(rowid), 0) FROM samples").fetchone()[0]
        store.sample({"n": number}, start + number, owner)


def archived(archive) -> list[tuple[str, float]]:
    return [tuple(row) for row in archive.db.query("SELECT id, at FROM samples ORDER BY rowid")]


def times(store) -> list[float]:
    return [at for (at,) in store.db.execute("SELECT at FROM samples ORDER BY rowid")]


@pytest.fixture
def new_file(tmp_path):
    """The receiving table is in no backup: after its loss it starts again at row 1."""
    made = Store(tmp_path / "new" / "growbridge.db")
    yield made
    made.close()


LATER = START + 10 * DAY  # when the new file's readings are received


def test_an_update_goes_on_where_the_program_before_was(archive, store, clock):
    receive(store, 10)
    before(archive, store, "A")
    receive(store, 5)
    before(archive, store, "B")  # it read all of them again, as B's
    receive(store, 3, "B")

    now_step(archive, store, clock, "B")

    assert [name for name, _ in archived(archive)[25:]] == ["B:16", "B:17", "B:18"]


@pytest.mark.parametrize("known", [0, 20])
def test_a_cursor_from_an_earlier_file_neither_stops_nor_skips_anything(
    archive, store, new_file, clock, known
):
    """A's cursor stands at 100 in a file that is lost; B is in use and works at the update."""
    receive(store, 100)
    before(archive, store, "A")
    receive(new_file, known, start=LATER)
    before(archive, new_file, "B")
    receive(new_file, 30 - known, "B", LATER)

    for _ in range(4):  # the file grows past row 100
        now_step(archive, new_file, clock, "B")
        receive(new_file, 30, "B", LATER)
    now_step(archive, new_file, clock, "B")

    new = archived(archive)[100:]
    assert [at for _, at in new] == times(new_file)
    assert [name for name, _ in new] == [f"B:{n}" for n in range(1, 151)]


def test_nothing_that_the_archive_did_not_take_is_deleted(archive, store, new_file, clock):
    receive(store, 100)
    before(archive, store, "A")
    receive(new_file, 20, "B", LATER)
    now_step(archive, new_file, clock, "B")
    source = LegacySampleSource(new_file, clock)
    protect_history(new_file, lambda: archive.cursor(source), clock)
    clock.advance(60 * DAY)
    receive(new_file, 10, "B", LATER)

    new_file.prune(30)
    assert remaining(new_file) == list(range(21, 31))

    receive(new_file, 120, "B", LATER)  # past A's row 100
    new_file.prune(30)
    assert remaining(new_file) == list(range(21, 151))


def test_a_lost_file_stops_its_own_device_as_before_and_then_loses_nothing(
    archive, store, new_file, clock
):
    """The program before went on once the new file was longer, and left the rows below out."""
    receive(store, 50, "A")
    now_step(archive, store, clock, "A")
    source = LegacySampleSource(new_file, clock)
    protect_history(new_file, lambda: archive.cursor(source), clock)
    receive(new_file, 30, "A", LATER)
    clock.advance(60 * DAY)

    with pytest.raises(SourceRewound):
        now_step(archive, new_file, clock, "A")
    new_file.prune(30)
    assert len(remaining(new_file)) == 30

    receive(new_file, 30, "A", LATER)
    new_file.prune(30)
    assert len(remaining(new_file)) == 60
    now_step(archive, new_file, clock, "A")

    new = archived(archive)[50:]
    assert [at for _, at in new] == times(new_file)
    # an id that a row of the lost file has gets the time added
    assert new[0][0] == f"A:1@{LATER!r}"
    assert [name for name, _ in new[50:]] == [f"A:{n}" for n in range(51, 61)]
    assert archive.cursor(source) == 60
    now_step(archive, new_file, clock, "A")
    assert len(archived(archive)) == 110


def test_a_lost_file_does_not_stop_another_device(archive, store, new_file, clock):
    """Some of its rows are still A's, received while A was in use and nothing was archived."""
    receive(store, 50, "A")
    now_step(archive, store, clock, "A")
    receive(new_file, 10, "A", LATER)
    receive(new_file, 60, "B", LATER)

    now_step(archive, new_file, clock, "B")

    new = archived(archive)[50:]
    assert [at for _, at in new] == times(new_file)
    assert [name.split(":")[0] for name, _ in new] == ["A"] * 10 + ["B"] * 60


def test_after_a_rollback_and_a_new_update_no_row_is_missing_or_twice(archive, store, clock):
    receive(store, 10, "A")
    now_step(archive, store, clock, "A")
    receive(store, 5)
    before(archive, store, "A")  # goes on after row 10
    receive(store, 5)
    before(archive, store, "A")
    receive(store, 5, "A")
    now_step(archive, store, clock, "A")

    assert [name for name, _ in archived(archive)] == [f"A:{n}" for n in range(1, 26)]
    assert [at for _, at in archived(archive)] == times(store)


@pytest.mark.parametrize("step_first", [True, False])
@pytest.mark.parametrize("rollback", [False, True])
def test_a_file_lost_while_the_program_before_ran_loses_no_row_after_the_update(
    archive, store, new_file, clock, rollback, step_first
):
    """That program went on at row 101 of the new file and left its first 100 rows out."""
    receive(store, 100, "A" if rollback else None)
    if rollback:
        now_step(archive, store, clock, "A")
    else:
        before(archive, store, "A")
    receive(new_file, 60, start=LATER)
    with pytest.raises(SourceRewound):
        before(archive, new_file, "A")
    receive(new_file, 60, start=LATER)
    before(archive, new_file, "A")
    received = times(new_file)
    assert [at for _, at in archived(archive)[100:]] == received[100:]

    source = LegacySampleSource(new_file, clock)  # the update
    protect_history(new_file, lambda: archive.cursor(source), clock)
    clock.advance(50 * DAY)  # 40 days after they were received
    if step_first:
        now_step(archive, new_file, clock, "A")
    new_file.prune(30)
    assert len(remaining(new_file)) == (1 if step_first else 120)
    now_step(archive, new_file, clock, "A")

    found = [at for _, at in archived(archive)[100:]]
    assert sorted(found) == received
    assert archive.cursor(source) == 120


@pytest.mark.parametrize("seed", range(30))
def test_random_losses_and_rollbacks_neither_miss_nor_repeat_a_reading(
    archive, tmp_path, clock, seed
):
    """One device. Both programs take turns, and the file is lost now and then. Only this program
    prunes here: the one before deletes by its own cursor."""
    rng = random.Random(seed)
    files, updated, count = [Store(tmp_path / "0" / "growbridge.db")], False, 0

    def numbers(file) -> set[int]:
        return {json.loads(data)["n"] for (data,) in file.db.execute("SELECT data FROM samples")}

    def in_archive() -> list[int]:
        rows = archive.db.query("SELECT body FROM samples")
        return [json.loads(row["body"])["data"]["n"] for row in rows]

    def take(rows: int) -> None:
        nonlocal count
        for _ in range(rows):
            count += 1
            clock.advance(3600)
            owner = RowOwner("A", True, "exp-1", "veg") if updated else None
            files[-1].sample({"n": count}, clock.now(), owner)

    def step(batches: int) -> None:
        source = LegacySampleSource(files[-1], clock)
        try:
            if not updated:
                before(archive, files[-1], "A")
                return
            source.check(archive.progress.lines().get("A", 0))
            for _ in range(batches):
                archive.ingest(source.read_after(archive.cursor(source), 5), "A")
        except SourceRewound:
            pass  # goes on once the file is longer

    def prune() -> None:
        file, source = files[-1], LegacySampleSource(files[-1], clock)
        protect_history(file, lambda: archive.cursor(source), clock)
        clock.advance(rng.choice([0, 40 * DAY]))
        held = numbers(file)
        file.prune(30)
        assert held - numbers(file) <= set(in_archive())

    for _ in range(60):
        action = rng.choices(["take", "step", "swap", "lose", "prune"], [8, 8, 3, 2, 3])[0]
        if action == "take":
            take(rng.randint(1, 12))
        elif action == "step":
            step(rng.randint(1, 3))
        elif action == "swap":
            updated = not updated
        elif action == "lose":
            files.append(Store(tmp_path / str(len(files)) / "growbridge.db"))
        elif updated:
            prune()

    updated = True
    take(1 + archive.progress.lines().get("A", 0))  # longer than any file before it
    step(count)
    prune()
    found = in_archive()
    assert len(found) == len(set(found))
    assert numbers(files[-1]) <= set(found)
    for file in files:
        file.close()


def test_an_older_copy_of_the_file_is_not_archived_again(archive, store, new_file, clock):
    """Put back after a loss: its first rows are in the archive, under the names of the time."""
    receive(store, 30)
    before(archive, store, "A")
    receive(new_file, 20)  # the same first 20 rows
    receive(new_file, 20, "A", LATER)

    now_step(archive, new_file, clock, "A")

    names = [name for name, _ in archived(archive)]
    assert len(names) == len(set(names)) == 50
    assert [at for _, at in archived(archive)[30:]] == times(new_file)[20:]


def test_the_progress_is_kept_when_its_own_row_is_deleted(archive, store, clock):
    receive(store, 20, "A")
    now_step(archive, store, clock, "A")
    source = LegacySampleSource(store, clock)
    protect_history(store, lambda: archive.cursor(source), clock)
    clock.advance(60 * DAY)
    receive(store, 1, "A", clock.now())  # after a long pause, not archived yet

    store.prune(30)

    assert remaining(store) == [21]
    assert archive.cursor(source) == 20


# --- the clock -----------------------------------------------------------------------------------


def test_rows_received_during_a_seen_unsynced_period_are_labelled_unsynced(store, clock):
    source = LegacySampleSource(store, clock)
    insert(store, 0, t=1)  # before the clock was seen unsynced
    assert source.read_after(0, 10)[0].clock_synced is True
    clock.advance(10)

    clock.synced = False
    source.read_after(1, 10)  # the source sees the unsynced clock at START
    clock.advance(100)
    insert(store, 0, now=clock.now(), t=2)  # received during the period
    clock.synced = True
    clock.advance(100)
    source.read_after(1, 10)  # sees the clock synced again: the period is now closed
    insert(store, 0, now=clock.now(), t=3)  # received after the period

    rows = {r.cursor: r.clock_synced for r in source.read_after(0, 10)}
    assert rows == {1: True, 2: False, 3: True}


def test_backlog_read_after_resync_stays_unsynced_for_the_period(store, clock):
    source = LegacySampleSource(store, clock)
    clock.synced = False
    source.read_after(0, 10)
    clock.advance(10)
    insert(store, 0, now=clock.now())
    clock.synced = True
    clock.advance(10)

    assert source.read_after(0, 10)[0].clock_synced is False


def test_source_raises_when_cursor_is_ahead_of_the_table(store, clock):
    insert(store, 1)
    insert(store, 1)
    source = LegacySampleSource(store, clock)

    with pytest.raises(SourceRewound):
        source.read_after(5, 10)
    assert source.read_after(2, 10) == []  # cursor at the top is fine


def test_source_rewound_carries_its_row_numbers(store, clock):
    insert(store, 1)
    insert(store, 1)

    with pytest.raises(SourceRewound) as raised:
        LegacySampleSource(store, clock).read_after(5, 10)

    assert (raised.value.top_rowid, raised.value.cursor) == (2, 5)
    assert str(raised.value) == (
        "legacy samples end at rowid 2 but the archive cursor is 5; "
        "rows were deleted and rowids reused, so new rows cannot be told apart"
    )


def test_source_raises_on_empty_table_with_nonzero_cursor(store, clock):
    with pytest.raises(SourceRewound):
        LegacySampleSource(store, clock).read_after(3, 10)
    assert LegacySampleSource(store, clock).read_after(0, 10) == []


def test_prune_never_deletes_the_newest_row_so_rowids_keep_increasing(store, clock):
    insert(store, 60)
    insert(store, 50)
    protect_history(store, lambda: 2, clock)

    store.prune(30)
    assert remaining(store) == [2]

    store.sample({"t": 9}, at=START)
    assert remaining(store) == [2, 3]


def test_unprotected_prune_keeps_existing_behaviour(store):
    insert(store, 40, now=time.time())
    store.sample({"t": 1})

    store.prune(30)

    assert remaining(store) == [2]


def test_old_history_survives_prune_until_archived(store, clock):
    for age in (45, 40, 1):
        insert(store, age)
    archived = 0
    protect_history(store, lambda: archived, clock)

    store.prune(30)
    assert remaining(store) == [1, 2, 3]

    archived = 2
    store.prune(30)
    assert remaining(store) == [3]


def test_archived_but_recent_rows_are_kept(store, clock):
    insert(store, 5)
    protect_history(store, lambda: 1, clock)

    store.prune(30)

    assert remaining(store) == [1]


def test_prune_is_paused_while_clock_is_unsynced(store, clock):
    insert(store, 40)
    insert(store, 0)
    protect_history(store, lambda: 2, clock)
    clock.synced = False

    store.prune(30)
    assert remaining(store) == [1, 2]

    clock.synced = True
    store.prune(30)
    assert remaining(store) == [2]
