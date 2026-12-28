"""Writing while another connection holds the file's write lock: at once or not at all on the event
loop, and in a thread without keeping the loop from reading meanwhile."""

import sqlite3
import threading
import time

import pytest

from growbridge.archive import db as db_module
from growbridge.archive.db import Database, is_busy

FULL_WAIT = db_module.BUSY_SECONDS  # the least a wait for the lock takes; without one, milliseconds
JOIN_SECONDS = 20.0


@pytest.fixture
def blocker(db):
    """Another connection to the same file, as another program would open it."""
    connection = sqlite3.connect(db.path, isolation_level=None, check_same_thread=False)
    yield connection
    connection.close()


@pytest.fixture
def table(db):
    db.execute("CREATE TABLE item(id TEXT PRIMARY KEY)")
    return db


@pytest.fixture
def waits(monkeypatch) -> list[int]:
    """How long (ms) each statement that met a lock was allowed to wait for it: 0 for one that
    gave up at once. Unlike a measured time, it does not depend on the machine's speed."""
    allowed, met = [], Database._met

    def noted(db, error):
        if is_busy(error):
            allowed.append(db.connection.execute("PRAGMA busy_timeout").fetchone()[0])
        met(db, error)

    monkeypatch.setattr(Database, "_met", noted)
    return allowed


def _timeout(db) -> int:
    return db.one("PRAGMA busy_timeout")[0]


def _items(db) -> list[str]:
    return [row["id"] for row in db.query("SELECT id FROM item ORDER BY id")]


def _in_thread(work):
    """Run ``work`` in a thread; returns the thread and the list its error goes into."""
    errors = []

    def run():
        try:
            work()
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


# --- wait=False ----------------------------------------------------------------------------------


def test_a_transaction_that_does_not_wait_fails_at_once_and_leaves_the_connection_usable(
    table, blocker, waits
):
    before = _timeout(table)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()

    with pytest.raises(sqlite3.OperationalError) as caught, table.transaction(wait=False):
        pytest.fail("the block ran without the lock")

    assert time.monotonic() - started < FULL_WAIT
    assert waits == [0]
    assert is_busy(caught.value)
    assert _timeout(table) == before == db_module.BUSY_SECONDS * 1000
    assert table.depth == 0
    blocker.execute("ROLLBACK")
    with table.transaction(wait=False):
        assert _timeout(table) == before  # only the start of the transaction does not wait
        table.execute("INSERT INTO item VALUES ('a')")
    assert _items(table) == ["a"]


def test_a_nested_transaction_never_changes_the_wait(table):
    before = _timeout(table)
    with table.transaction():
        with table.transaction(wait=False):
            assert _timeout(table) == before
            table.execute("INSERT INTO item VALUES ('a')")
        assert table.depth == 1
    assert _items(table) == ["a"]


def test_only_a_lock_is_busy(table):
    with pytest.raises(sqlite3.OperationalError) as caught:
        table.execute("INSERT INTO missing VALUES (1)")
    assert not is_busy(caught.value)
    assert not is_busy(sqlite3.OperationalError("made by hand, without a code"))
    full = sqlite3.OperationalError("disk full")
    full.sqlite_errorcode = sqlite3.SQLITE_FULL
    assert not is_busy(full)
    extended = sqlite3.OperationalError("locked")
    extended.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
    assert is_busy(extended)


# --- never_wait ----------------------------------------------------------------------------------


def test_after_never_wait_every_write_fails_at_once_and_reads_go_on(table, blocker):
    table.never_wait()
    assert _timeout(table) == 0
    blocker.execute("BEGIN IMMEDIATE")

    with pytest.raises(sqlite3.OperationalError) as single:
        table.execute("INSERT INTO item VALUES ('a')")
    with pytest.raises(sqlite3.OperationalError) as block, table.transaction():
        pytest.fail("the block ran without the lock")

    assert is_busy(single.value) and is_busy(block.value)
    assert _items(table) == []
    assert table.depth == 0


def test_no_kind_of_transaction_brings_the_wait_back(table, blocker, monkeypatch):
    monkeypatch.setattr(db_module, "BUSY_SECONDS", 0.1)  # how long the thread's kind tries
    table.never_wait()
    for kind in (lambda: table.transaction(wait=False), table.transaction_in_thread):
        with kind():
            assert _timeout(table) == 0
        assert _timeout(table) == 0
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError), kind():
            pytest.fail("the block ran without the lock")
        blocker.execute("ROLLBACK")
        assert _timeout(table) == 0


def test_locked_since_is_the_first_lock_met_until_a_transaction_begins(table, blocker, caplog):
    caplog.set_level("INFO", logger=db_module.__name__)
    now = [100.0]
    table.never_wait(lambda: now[0])
    assert table.locked_since is None
    blocker.execute("BEGIN IMMEDIATE")
    for now[0] in (110.0, 120.0):
        with pytest.raises(sqlite3.OperationalError):
            table.execute("INSERT INTO item VALUES ('a')")
        with pytest.raises(sqlite3.OperationalError), table.transaction():
            pass
        assert table.locked_since == 110.0
    assert len(caplog.records) == 1
    blocker.execute("ROLLBACK")
    with table.transaction(wait=False):
        assert table.locked_since is None
    assert len(caplog.records) == 2


def test_another_error_is_no_lock(table):
    table.never_wait()
    with pytest.raises(sqlite3.OperationalError):
        table.execute("INSERT INTO missing VALUES (1)")
    assert table.locked_since is None


def test_a_database_that_waits_notes_no_lock(table, blocker):
    blocker.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError), table.transaction(wait=False):
        pass
    assert table.locked_since is None


# --- transaction_in_thread -----------------------------------------------------------------------


def test_a_thread_waiting_for_the_lock_lets_others_use_the_database(table, blocker, waits):
    blocker.execute("BEGIN IMMEDIATE")

    def write():
        with table.transaction_in_thread():
            table.execute("INSERT INTO item VALUES ('a')")

    thread, errors = _in_thread(write)
    try:
        deadline = time.monotonic() + JOIN_SECONDS
        while not waits and time.monotonic() < deadline:
            time.sleep(0.01)  # until the thread has met the lock: it is waiting then
        started = time.monotonic()
        assert _items(table) == []
        assert time.monotonic() - started < FULL_WAIT
        assert set(waits) == {0}  # each try, made while it holds the database, is over at once
        assert thread.is_alive()
    finally:
        blocker.execute("ROLLBACK")
        thread.join(JOIN_SECONDS)

    assert errors == []
    assert _items(table) == ["a"]


def test_a_thread_gives_up_when_the_lock_stays(table, blocker, waits, monkeypatch):
    monkeypatch.setattr(db_module, "BUSY_SECONDS", 0.3)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()

    with pytest.raises(sqlite3.OperationalError) as caught, table.transaction_in_thread():
        pytest.fail("the block ran without the lock")

    assert is_busy(caught.value)
    assert 0.3 <= time.monotonic() - started < FULL_WAIT
    assert set(waits) == {0}
    assert table.depth == 0


def test_an_error_inside_the_block_is_not_tried_again(table):
    runs = []
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY

    with pytest.raises(sqlite3.OperationalError), table.transaction_in_thread():
        runs.append(1)
        table.execute("INSERT INTO item VALUES ('a')")
        raise busy

    assert runs == [1]
    assert _items(table) == []


# --- migrate -------------------------------------------------------------------------------------


def test_a_migration_with_nothing_to_do_needs_no_lock(db, blocker, waits):
    steps = ["CREATE TABLE made(id TEXT)"]
    db.migrate("demo", steps)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()

    db.migrate("demo", steps)

    assert time.monotonic() - started < FULL_WAIT
    assert waits == []  # it did not even ask for the lock
    blocker.execute("ROLLBACK")
    db.migrate("demo", [*steps, "ALTER TABLE made ADD COLUMN note TEXT"])
    db.execute("INSERT INTO made(id, note) VALUES ('a', 'b')")


def test_two_connections_migrating_together_run_a_step_once(db):
    """Both see the step missing; the second one looks again once it holds the lock."""
    other = Database(db.path)
    real, waiting = other.transaction, threading.Event()

    def transaction(*args, **kwargs):
        waiting.set()  # its first look is over, and found the step missing
        return real(*args, **kwargs)

    other.transaction = transaction
    steps = ["CREATE TABLE made(id TEXT)"]
    try:
        with db.transaction():
            thread, errors = _in_thread(lambda: other.migrate("demo", steps))
            assert waiting.wait(JOIN_SECONDS)
            db.migrate("demo", steps)
        thread.join(JOIN_SECONDS)
        assert errors == []
        assert db.one("SELECT COUNT(*) AS n FROM schema_steps WHERE namespace = 'demo'")["n"] == 1
    finally:
        other.close()
