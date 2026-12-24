import json
import random
import time
from contextlib import suppress

import pytest

from growbridge.archive import source as archive_source
from growbridge.archive.db import Database
from growbridge.archive.models import SampleRecord
from growbridge.archive.source import FileProgress, LegacySampleSource, protect_history
from growbridge.archive.store import Archive
from growbridge.ports import UNKNOWN_DEVICE, WHOLE_FILE
from growbridge.reading_queue import RowOwner
from growbridge.sim.clock import START, FakeClock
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


class Stopped(Exception):
    """The program before stops while the file ends below its device's cursor."""


def before(archive, store, device, limit=-1) -> None:
    """The archive step of the program before owners were stored: a cursor for each device."""
    row = archive.db.one("SELECT cursor FROM ingest_cursor WHERE device_id = ?", (device,))
    cursor = row["cursor"] if row else 0
    top = store.db.execute("SELECT COALESCE(MAX(rowid), 0) FROM samples").fetchone()[0]
    if top < cursor:
        raise Stopped
    sql = "SELECT rowid, at, data FROM samples WHERE rowid > ? ORDER BY rowid LIMIT ?"
    rows = store.db.execute(sql, (cursor, limit))
    for number, at, data in rows.fetchall():
        fields = {"received_at": at, "captured_at": None, "clock_synced": True}
        fields |= {"experiment_id": None, "stage_id": None, "data": json.loads(data)}
        archive.append_sample(SampleRecord(id=f"{device}:{number}", device_id=device, **fields))
        cursor = number
    archive.db.execute("INSERT OR REPLACE INTO ingest_cursor VALUES(?, ?)", (device, cursor))


def now_step(archive, store, clock, device, limit=7, batches=1000) -> None:
    """The archive step of this program."""
    source = LegacySampleSource(store, clock)
    for _ in range(batches):
        batch = source.read_after(archive.progress.reached(source), limit)
        if not batch:
            break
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


def test_after_a_loss_the_same_devices_new_rows_are_archived_at_once(
    archive, store, new_file, clock
):
    receive(store, 50, "A")
    now_step(archive, store, clock, "A")
    source = LegacySampleSource(new_file, clock)
    protect_history(new_file, lambda: archive.cursor(source), clock)
    receive(new_file, 30, "A", LATER)

    now_step(archive, new_file, clock, "A")

    # an id that a row of the lost file has gets the time added
    new = archived(archive)[50:]
    assert new == [(f"A:{n}@{at!r}", at) for n, at in enumerate(times(new_file), 1)]

    receive(new_file, 30, "A", LATER)  # past row 50, where the lost file ended
    now_step(archive, new_file, clock, "A")
    now_step(archive, new_file, clock, "A")

    new = archived(archive)[50:]
    assert [at for _, at in new] == times(new_file)
    assert [name for name, _ in new[50:]] == [f"A:{n}" for n in range(51, 61)]

    receive(new_file, 5, "A", LATER)  # not archived yet
    clock.advance(60 * DAY)
    new_file.prune(30)
    assert remaining(new_file) == list(range(61, 66))


def test_an_older_and_shorter_copy_goes_on_at_once(archive, store, new_file, clock):
    receive(store, 50, "A")
    now_step(archive, store, clock, "A")
    receive(new_file, 20, "A")  # the same first 20 rows
    receive(new_file, 10, "A", LATER)

    now_step(archive, new_file, clock, "A")

    assert [at for _, at in archived(archive)[50:]] == times(new_file)[20:]


def test_an_emptied_table_goes_on_at_once(archive, store, clock):
    receive(store, 20, "A")
    now_step(archive, store, clock, "A")
    store.db.execute("DELETE FROM samples")  # the next row is number 1 again
    receive(store, 5, "B", LATER)

    now_step(archive, store, clock, "B")

    assert remaining(store) == [1, 2, 3, 4, 5]
    assert archived(archive)[20:] == [(f"B:{n}", at) for n, at in enumerate(times(store), 1)]


def test_two_files_in_turn_are_each_archived_once(archive, store, new_file, clock):
    """Each exchange leaves rows behind that are not archived yet."""
    starts = {store: START, new_file: LATER}
    for file, count in ((store, 10), (new_file, 25), (store, 4), (new_file, 7), (store, 1)):
        now_step(archive, file, clock, "A")
        receive(file, count, "A", starts[file])
        now_step(archive, file, clock, "A")
        assert set(times(file)) <= {at for _, at in archived(archive)}
        receive(file, 3, "A", starts[file])
    for file in starts:
        now_step(archive, file, clock, "A")

    assert sorted(at for _, at in archived(archive)) == times(store) + times(new_file)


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
    with pytest.raises(Stopped):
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


# Ways in which the program before this one left rows of a new file out, after the first file was
# lost with 100 rows of A archived. Each ends with the update still to come.


def another_device_used_first(archive, new_file, clock) -> None:
    receive(new_file, 50, start=LATER)
    before(archive, new_file, "B")
    receive(new_file, 110, start=LATER)
    before(archive, new_file, "A")  # leaves 51 to 100 out


def the_other_devices_catch_up_cut_short(archive, new_file, clock) -> None:
    receive(new_file, 160, start=LATER)
    before(archive, new_file, "A")  # leaves 1 to 100 out
    before(archive, new_file, "B", limit=50)


def an_older_copy_put_back(archive, new_file, clock) -> None:
    receive(new_file, 80)  # the same first 80 rows
    receive(new_file, 60, start=LATER)
    before(archive, new_file, "A")  # leaves 81 to 100 out


def an_older_copy_put_back_after_a_rollback(archive, new_file, clock) -> None:
    """This program had archived the lost file, so its own line stands at 100 too."""
    archive.progress.note({"A"}, 100)
    an_older_copy_put_back(archive, new_file, clock)


def a_rollback_after_both_devices(archive, new_file, clock) -> None:
    """This program had archived the lost file up to 200, so its own line stands there."""
    archive.progress.note({"B"}, 200)
    receive(new_file, 220, start=LATER)
    before(archive, new_file, "A")  # leaves 1 to 100 out


@pytest.mark.parametrize("order", ["prune", "B", "A then B"])
@pytest.mark.parametrize(
    "leave_out",
    [
        another_device_used_first,
        the_other_devices_catch_up_cut_short,
        an_older_copy_put_back,
        an_older_copy_put_back_after_a_rollback,
        a_rollback_after_both_devices,
    ],
)
def test_rows_left_out_before_the_update_are_archived_and_not_deleted(
    archive, store, new_file, clock, leave_out, order
):
    receive(store, 100)
    before(archive, store, "A")
    leave_out(archive, new_file, clock)
    received = set(times(new_file))
    left_out = received - {at for _, at in archived(archive)}
    assert left_out
    source = LegacySampleSource(new_file, clock)  # the update
    protect_history(new_file, lambda: archive.cursor(source), clock)
    clock.advance(50 * DAY)  # all are older than 30 days
    known = len(archived(archive))

    if order == "A then B":
        now_step(archive, new_file, clock, "A")
    receive(new_file, 5, "B", clock.now())  # back to B
    if order == "prune":
        new_file.prune(30)
        assert left_out <= set(times(new_file))
    now_step(archive, new_file, clock, "B")
    new_file.prune(30)

    assert len(remaining(new_file)) == 5
    added = [at for _, at in archived(archive)[known:]]
    assert set(added) == left_out | set(times(new_file))
    assert len(added) == len(set(added))


def test_the_file_is_walked_from_its_first_row_once_after_an_update(
    archive, store, clock, monkeypatch
):
    receive(store, 20)
    before(archive, store, "A")
    starts, read_after = [], LegacySampleSource.read_after

    def noted(source, cursor, limit):
        starts.append(cursor)
        return read_after(source, cursor, limit)

    monkeypatch.setattr(LegacySampleSource, "read_after", noted)

    now_step(archive, store, clock, "A")
    assert starts == [0, 7, 14, 20]
    receive(store, 3, "A")
    now_step(archive, store, clock, "A")
    assert starts[4:] == [20, 23]
    assert len(archived(archive)) == 23


def test_a_gap_behind_archived_rows_is_never_deleted_and_is_filled_later(
    archive, store, new_file, clock
):
    """After a rollback the first row left and that of this program's line are both archived, and
    rows between them are not. They stay, and are archived once they are the first ones left."""
    receive(store, 95, "B")
    now_step(archive, store, clock, "B")
    receive(store, 5, "A")
    now_step(archive, store, clock, "A")
    receive(new_file, 80)  # an older copy is put back, and the program before this one runs
    receive(new_file, 25, start=LATER)
    before(archive, new_file, "B")  # goes on at 96
    source = LegacySampleSource(new_file, clock)
    protect_history(new_file, lambda: archive.cursor(source), clock)
    clock.advance(50 * DAY)
    receive(new_file, 1, "A", clock.now())

    now_step(archive, new_file, clock, "A")
    new_file.prune(30)
    assert remaining(new_file) == list(range(81, 107))

    now_step(archive, new_file, clock, "A")
    assert set(times(new_file)) <= {at for _, at in archived(archive)}
    new_file.prune(30)
    assert remaining(new_file) == [106]


def test_a_prune_checks_a_limited_number_of_rows_and_the_next_goes_on(
    archive, store, clock, monkeypatch
):
    monkeypatch.setattr(archive_source, "PRUNE_ROWS", 4)
    receive(store, 10, "A")
    now_step(archive, store, clock, "A")
    source = LegacySampleSource(store, clock)
    protect_history(store, lambda: archive.cursor(source), clock)
    clock.advance(60 * DAY)

    for left in ([5, 6, 7, 8, 9, 10], [9, 10], [10]):
        store.prune(30)
        assert remaining(store) == left


class History:
    """A random history: two devices, this program and the one before in turn, and a file that is
    lost, copied and put back. Every reading has a number of its own. ``mains_rule``: this
    program's prune goes by the cursor of the device in use, as the one before does. ``alone``:
    only this program runs, and every step goes on until it finds no more rows."""

    def __init__(self, folder, seed: int, mains_rule: bool = False, alone: bool = False):
        self.folder, self.rng, self.mains_rule = folder, random.Random(seed), mains_rule
        self.clock, self.made, self.count = FakeClock(), 0, 0
        self.alone, self.left_waiting = alone, 0  # rows not archived after such a step
        self.updated, self.device, self.copy = alone, "A", None
        self.db = Database(folder / "archive.sqlite3")
        self.archive = Archive(self.db, folder / "archive", self.clock)
        self.file = self.new_file()
        self.lost: set[int] = set()  # deleted by this program and not in the archive

    def new_file(self) -> Store:
        self.made += 1
        return Store(self.folder / str(self.made) / "growbridge.db")

    def numbers(self) -> set[int]:
        rows = self.file.db.execute("SELECT data FROM samples")
        return {json.loads(data)["n"] for (data,) in rows}

    def in_archive(self) -> list[int]:
        rows = self.db.query("SELECT body FROM samples ORDER BY rowid")
        return [json.loads(row["body"])["data"]["n"] for row in rows]

    def take(self, rows: int) -> None:
        for _ in range(rows):
            self.count += 1
            self.clock.advance(3600)
            owner = RowOwner(self.device, True, "exp-1", "veg") if self.updated else None
            self.file.sample({"n": self.count}, self.clock.now(), owner)

    def step(self, batches: int) -> None:
        if not self.updated:
            with suppress(Stopped):  # goes on once the file is longer
                before(self.archive, self.file, self.device, limit=batches * 5)
            return
        known = self.in_archive()
        batches = self.count + 1 if self.alone else batches
        now_step(self.archive, self.file, self.clock, self.device, 5, batches)
        added = self.in_archive()[len(known) :]
        assert len(added) == len(set(added) - set(known))  # none a second time
        if self.alone:
            self.left_waiting += len(self.numbers() - set(known) - set(added))

    def prune(self) -> None:
        source = LegacySampleSource(self.file, self.clock)
        if self.updated and not self.mains_rule:
            cursor = lambda: self.archive.cursor(source)  # noqa: E731
        else:
            cursor = lambda: self.archive.progress.lines().get(self.device, 0)  # noqa: E731
        protect_history(self.file, cursor, self.clock)
        held = self.numbers()
        self.file.prune(30)
        if self.updated:
            self.lost |= held - self.numbers() - set(self.in_archive())

    def lose(self, copy: Store | None = None) -> None:
        self.file.close()
        self.file = self.new_file()
        if copy is not None:
            copy.db.backup(self.file.db)

    def keep_copy(self) -> None:
        if self.copy is not None:
            self.copy.close()
        self.copy = self.new_file()
        self.file.db.backup(self.copy.db)

    def run(self, steps: int = 80) -> None:
        actions = {"take": 8, "step": 8, "program": 3, "device": 3, "lose": 1}
        actions |= {"copy": 2, "put back": 2, "prune": 4}
        for _ in range(steps):
            action = self.rng.choices(list(actions), list(actions.values()))[0]
            number, pause = self.rng.randint(1, 12), self.rng.choice([0, 40 * DAY])
            if action == "take":
                self.take(number)
            elif action == "step":
                self.step(1 + number % 3)
            elif action == "program":
                self.updated = self.alone or not self.updated
            elif action == "device":
                self.device = "B" if self.device == "A" else "A"
            elif action == "lose":
                self.lose()
            elif action == "copy":
                self.keep_copy()
            elif action == "put back" and self.copy is not None:
                self.lose(self.copy)
            elif action == "prune":
                self.clock.advance(pause)
                self.prune()

    def finish(self) -> None:
        """This program runs on, however short the file is, until nothing is missing."""
        self.updated = True
        for _ in range(100):
            self.step(self.count)
            if self.numbers() <= set(self.in_archive()):
                return
            self.clock.advance(40 * DAY)
            self.take(1)
            self.prune()
        raise AssertionError("rows of the file are still not archived")

    def close(self) -> None:
        self.file.close()
        if self.copy is not None:
            self.copy.close()
        self.db.close()


# in 80 a prune that trusted the line alone would delete a row that is not archived
@pytest.mark.parametrize("seed", [*range(40), 80])
def test_random_histories_never_delete_or_repeat_a_reading_or_leave_one_out(
    tmp_path, monkeypatch, seed
):
    monkeypatch.setattr(archive_source, "PRUNE_ROWS", 25)
    history = History(tmp_path, seed)
    try:
        history.run()
        history.finish()
        assert history.lost == set()
    finally:
        history.close()


def test_the_same_histories_lose_readings_by_the_rule_of_the_program_before(tmp_path):
    """So the histories above do reach the cases in which an unarchived row could be deleted."""
    lost = 0
    for seed in range(10):
        folder = tmp_path / str(seed)
        folder.mkdir()
        history = History(folder, seed, mains_rule=True)
        try:
            history.run()
            lost += len(history.lost)
        finally:
            history.close()
    assert lost > 0


def left_waiting_with_this_program_alone(folder, seed: int) -> int:
    folder.mkdir(exist_ok=True)
    history = History(folder, seed, alone=True)
    try:
        history.run()
        assert history.lost == set()
        return history.left_waiting
    finally:
        history.close()


@pytest.mark.parametrize("seed", range(40))
def test_with_this_program_alone_no_step_leaves_a_row_waiting(tmp_path, monkeypatch, seed):
    monkeypatch.setattr(archive_source, "PRUNE_ROWS", 25)
    assert left_waiting_with_this_program_alone(tmp_path, seed) == 0


def test_the_same_histories_leave_rows_waiting_when_the_line_is_simply_trusted(
    tmp_path, monkeypatch
):
    """So the histories above do need the proof that the line belongs to the file."""

    def trusting(progress, source):
        whole = progress.lines().get(WHOLE_FILE, 0)
        return whole if whole <= source.top() else 0

    monkeypatch.setattr(FileProgress, "reached", trusting)
    assert sum(left_waiting_with_this_program_alone(tmp_path / str(n), n) for n in range(10)) > 0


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
