"""Readings wait, in the order received, while the collection database cannot take them; every
failed write leaves the connection outside a transaction, so the next one can succeed."""

import logging
import sqlite3
import time
from contextlib import contextmanager

import pytest

from growbridge.archive.db import is_busy
from growbridge.archive.source import LegacySampleSource
from growbridge.reading_queue import Reading, ReadingQueue
from growbridge.sim.clock import START
from growbridge.store import BUSY_SECONDS, Store

FULL_WAIT = BUSY_SECONDS  # the least a full wait for the lock takes; without one, milliseconds
SHORT_WAIT = 0.1  # for the writes that do wait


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


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("growbridge.store.BUSY_SECONDS", SHORT_WAIT, raising=False)
    made = Store(tmp_path / "growbridge.sqlite3")
    yield made
    made.close()


@pytest.fixture
def blocker(store):
    """Another program's connection to the same file."""
    other = sqlite3.connect(store.path, isolation_level=None)
    yield other
    other.close()


class BrokenConnection:
    """The store's connection, but the named method raises until ``broken`` is cleared."""

    def __init__(self, real, name, error=None):
        self.real, self.name, self.broken = real, name, True
        self.error = error or sqlite3.OperationalError("disk I/O error")

    def __getattr__(self, name):
        if name == self.name and self.broken:

            def fail(*_args):
                raise self.error

            return fail
        return getattr(self.real, name)


def rows(path) -> list[tuple]:
    """What another connection sees: only what is committed."""
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT at, data FROM samples ORDER BY rowid").fetchall()
    finally:
        db.close()


def numbers(path) -> list[int]:
    return [int(data.removeprefix('{"n": ').removesuffix("}")) for _, data in rows(path)]


def lock(blocker) -> None:
    blocker.execute("BEGIN IMMEDIATE")


# --- the lock ------------------------------------------------------------------------------------


def test_readings_taken_during_a_lock_are_stored_once_in_order_with_their_own_time(
    store, blocker, waits
):
    times = [START, START + 1, START - 3600, START - 3599]  # the clock is set back in between
    store.sample({"n": 0}, START - 1)
    lock(blocker)
    started = time.monotonic()

    for n, at in enumerate(times, 1):
        store.sample({"n": n}, at)

    assert time.monotonic() - started < FULL_WAIT
    assert set(waits) == {0}
    assert numbers(store.path) == [0]
    blocker.execute("ROLLBACK")
    store.sample({"n": 5}, START + 2)
    store.save_waiting()
    assert numbers(store.path) == [0, 1, 2, 3, 4, 5]
    assert [at for at, _ in rows(store.path)] == [START - 1, *times, START + 2]
    assert store.waiting == 0


def test_a_reading_is_kept_as_it_was_when_received(store, blocker):
    lock(blocker)
    data = {"n": 1}
    store.sample(data, START)
    data["n"] = 2  # whoever holds the reading may change it later
    blocker.execute("ROLLBACK")

    store.save_waiting()

    assert numbers(store.path) == [1]


@pytest.mark.parametrize("write", ["sample", "prune", "begin", "complete"])
def test_writes_go_on_after_the_other_program_commits_while_the_archive_step_reads(
    store, blocker, clock, write
):
    source = LegacySampleSource(store, clock)
    store.sample({"n": 0}, START)
    store.begin("known", "light", {"level": 1})
    lock(blocker)
    calls = {
        "prune": lambda: store.prune(30),
        "begin": lambda: store.begin("new", "light", {"level": 1}),
        "complete": lambda: store.complete("known", {}),
    }
    if write != "sample":
        with pytest.raises(sqlite3.OperationalError):
            calls[write]()
        assert store.db.in_transaction is False
    store.sample({"n": 1}, START + 1)
    source.read_after(0, 10)
    blocker.execute("INSERT INTO operations VALUES ('theirs', 'x', '{}', 'complete', NULL, 1.0)")
    source.read_after(0, 10)
    blocker.execute("COMMIT")
    source.read_after(0, 10)

    store.sample({"n": 2}, START + 2)

    assert numbers(store.path) == [0, 1, 2]
    assert [row.data["n"] for row in source.read_after(0, 10)] == [0, 1, 2]
    store.begin("later", "light", {"level": 1})
    store.complete("later", {})
    assert store.operation("later")["state"] == "complete"


def test_the_archive_step_never_reads_a_reading_that_is_not_committed(store, blocker, clock):
    source = LegacySampleSource(store, clock)
    lock(blocker)
    store.sample({"n": 1}, START)

    assert source.read_after(0, 10) == []


def test_the_writes_that_wait_for_a_lock_still_do(store, blocker):
    """An intent to act is recorded before anything is sent: it waits, then refuses."""
    lock(blocker)
    store.sample({"n": 1}, START)  # must not leave the connection impatient
    for write in (
        lambda: store.begin("one", "light", {"level": 1}),
        lambda: store.complete("one", {}),
    ):
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            write()
        assert time.monotonic() - started >= SHORT_WAIT * 0.8


def test_deleting_old_readings_never_waits_for_a_lock(tmp_path, waits):
    patient = Store(tmp_path / "patient.sqlite3")  # its other writes wait the full 5 s
    other = sqlite3.connect(patient.path, isolation_level=None)
    lock(other)
    started = time.monotonic()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        patient.prune(30)

    assert time.monotonic() - started < FULL_WAIT
    assert waits == [0]
    assert patient.db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    other.close()
    patient.close()


# --- other failures ------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["commit", "executemany"])
def test_a_failed_write_loses_and_doubles_nothing(store, step):
    store.sample({"n": 1}, START)
    real = store.db
    store.db = BrokenConnection(real, step)

    store.sample({"n": 2}, START + 1)

    assert real.in_transaction is False
    assert numbers(store.path) == [1]
    assert store.waiting == 1
    store.db.broken = False
    store.sample({"n": 3}, START + 2)
    assert numbers(store.path) == [1, 2, 3]


def test_an_error_after_the_commit_stores_nothing_twice(store):
    real = store.db

    class CannotRestore(BrokenConnection):
        """Refuses to give the connection its patience back, which happens after the commit."""

        def execute(self, sql, *args):
            if self.broken and sql.startswith("PRAGMA busy_timeout") and not sql.endswith("= 0"):
                raise self.error
            return real.execute(sql, *args)

    store.db = CannotRestore(real, "execute")
    store.sample({"n": 1}, START)

    assert store.waiting == 0
    store.db.broken = False
    store.sample({"n": 2}, START + 1)
    assert numbers(store.path) == [1, 2]
    assert real.execute("PRAGMA busy_timeout").fetchone()[0] == SHORT_WAIT * 1000


@pytest.mark.parametrize("write", ["prune", "begin", "complete"])
def test_a_commit_that_fails_is_rolled_back_and_reported(store, write):
    store.sample({"n": 1}, START)
    store.begin("known", "light", {"level": 1})
    real = store.db
    store.db = BrokenConnection(real, "commit")
    calls = {
        "prune": lambda: store.prune(30),
        "begin": lambda: store.begin("new", "light", {"level": 1}),
        "complete": lambda: store.complete("known", {}),
    }

    with pytest.raises(sqlite3.OperationalError):
        calls[write]()

    assert real.in_transaction is False
    assert store.operation("new") is None
    assert store.operation("known")["state"] == "pending"


def test_an_error_that_is_not_sqlites_also_ends_the_transaction(store):
    real = store.db
    store.db = BrokenConnection(real, "executemany", ValueError("not SQLite's"))

    with pytest.raises(ValueError):
        store.sample({"n": 1}, START)

    assert real.in_transaction is False
    store.db.broken = False
    store.save_waiting()
    assert numbers(store.path) == [1]


def test_readings_wait_while_the_disk_is_full(store):
    pages = store.db.execute("PRAGMA page_count").fetchone()[0]
    limit = store.db.execute("PRAGMA max_page_count").fetchone()[0]
    store.db.execute(f"PRAGMA max_page_count = {pages}")
    text = "x" * 3000

    for n in range(10):
        store.sample({"n": n, "text": text}, START + n)

    assert store.waiting > 0
    assert store.db.in_transaction is False
    store.db.execute(f"PRAGMA max_page_count = {limit}")
    store.save_waiting()
    assert [at for at, _ in rows(store.path)] == [START + n for n in range(10)]


# --- how much waits ------------------------------------------------------------------------------


def test_a_long_wait_is_stored_in_batches_and_new_readings_go_behind(store, blocker, monkeypatch):
    monkeypatch.setattr("growbridge.store.BATCH", 5)
    lock(blocker)
    for n in range(12):
        store.sample({"n": n}, START + n)
    blocker.execute("ROLLBACK")

    store.save_waiting()
    assert numbers(store.path) == list(range(5))
    store.sample({"n": 12}, START + 12)
    assert numbers(store.path) == list(range(10))
    store.save_waiting()

    assert numbers(store.path) == list(range(13))


def test_a_full_queue_takes_no_new_reading_and_the_log_says_which_are_missing(
    store, blocker, monkeypatch, caplog
):
    monkeypatch.setattr("growbridge.reading_queue.MAX_WAITING", 3)
    lock(blocker)
    for n in range(6):  # 3, 4 and 5 find it full
        store.sample({"n": n}, n * 60.0)
    assert store.waiting == 3
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    blocker.execute("ROLLBACK")

    store.sample({"n": 6}, 360.0)  # there is room again at once

    assert numbers(store.path) == [0, 1, 2, 6]
    (told,) = [r.getMessage() for r in caplog.records if "were not kept" in r.getMessage()]
    assert "3 reading(s)" in told
    assert "1970-01-01T00:03:00+00:00" in told and "1970-01-01T00:05:00+00:00" in told


def test_the_log_tells_the_start_and_the_end_of_a_wait_once(store, blocker, caplog):
    caplog.set_level(logging.INFO)
    lock(blocker)
    for n in range(3):
        store.sample({"n": n}, START + n)
    assert len(caplog.records) == 1
    blocker.execute("ROLLBACK")

    store.save_waiting()
    store.sample({"n": 3}, START + 3)

    start, end = (record.getMessage() for record in caplog.records)
    assert "locked" in start
    assert "3 reading(s)" in end


def test_the_log_tells_each_kind_of_error_once_a_wait(caplog):
    def error(code, text):
        made = sqlite3.OperationalError(text)
        made.sqlite_errorcode = code
        return made

    errors = (
        error(sqlite3.SQLITE_BUSY, "database is locked"),
        error(sqlite3.SQLITE_BUSY_SNAPSHOT, "database is locked, in other words"),
        error(sqlite3.SQLITE_FULL, "database or disk is full"),
    )
    queue = ReadingQueue()
    for _wait in range(2):
        caplog.clear()
        queue.add(Reading(START, "{}"))
        for _ in range(3):  # the two kinds alternate
            for each in errors:
                queue.failed(each)

        locked, full = (record.getMessage() for record in caplog.records)
        assert "locked" in locked and "full" in full
        queue.stored(1)


# --- closing -------------------------------------------------------------------------------------


def test_closing_stores_everything_that_waits(store, blocker, monkeypatch, caplog):
    monkeypatch.setattr("growbridge.store.BATCH", 5)
    lock(blocker)
    for n in range(23):
        store.sample({"n": n}, START + n)
    blocker.execute("ROLLBACK")

    store.close()

    assert numbers(store.path) == list(range(23))
    assert not [record for record in caplog.records if "lost" in record.getMessage()]


def test_closing_during_a_lock_is_quick_and_the_log_says_what_is_lost(
    store, blocker, waits, caplog
):
    lock(blocker)
    for n in range(3):
        store.sample({"n": n}, n * 60.0)
    waits.clear()
    started = time.monotonic()

    store.close()

    assert time.monotonic() - started < FULL_WAIT
    assert waits == [0]  # one try that does not wait, not tries for all of CLOSE_SECONDS
    (told,) = [r.getMessage() for r in caplog.records if "lost" in r.getMessage()]
    assert "3 reading(s)" in told
    assert "1970-01-01T00:00:00+00:00" in told and "1970-01-01T00:02:00+00:00" in told
    with pytest.raises(sqlite3.ProgrammingError):
        store.db.execute("SELECT 1")


def test_closing_with_a_full_queue_also_tells_what_was_not_kept(
    store, blocker, monkeypatch, caplog
):
    monkeypatch.setattr("growbridge.reading_queue.MAX_WAITING", 2)
    lock(blocker)
    for n in range(5):
        store.sample({"n": n}, START + n)

    store.close()

    messages = [record.getMessage() for record in caplog.records]
    assert [m for m in messages if "lost" in m and "2 reading(s)" in m]
    assert [m for m in messages if "were not kept" in m and "3 reading(s)" in m]


def test_closing_stops_after_its_time_limit(store, blocker, monkeypatch, caplog):
    monkeypatch.setattr("growbridge.store.BATCH", 1)
    monkeypatch.setattr("growbridge.store.CLOSE_SECONDS", 0.0)
    lock(blocker)
    for n in range(3):
        store.sample({"n": n}, START + n)
    blocker.execute("ROLLBACK")

    store.close()

    assert numbers(store.path) == [0]
    assert [r for r in caplog.records if "2 reading(s)" in r.getMessage()]


def test_a_store_opens_while_the_file_is_locked(store, blocker):
    """The lock stays, so an opening that needed it would raise after its wait."""
    lock(blocker)
    started = time.monotonic()

    second = Store(store.path)

    assert time.monotonic() - started < FULL_WAIT
    second.close()
