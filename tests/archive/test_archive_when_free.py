"""``when_free``: a write that is worth waiting for goes in once, all of it, as soon as the program
that holds the file lets go, and the event loop runs on meanwhile."""

import asyncio
import sqlite3

import pytest

from growbridge.archive.db import Database, is_free, until_free, when_free, write_once

TEST_SECONDS = 30.0
WHAT = "the cost 0.1200 of a model call"


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "notes.sqlite3")
    database.migrate("notes", ("CREATE TABLE notes(text TEXT NOT NULL)",))
    database.never_wait()
    yield database
    database.close()


@pytest.fixture
def lock(db):
    """``lock()`` takes the write lock as another program would; returns the release."""
    held = []

    def take():
        held.append(sqlite3.connect(db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


def notes(db) -> list[str]:
    reader = sqlite3.connect(db.path)
    try:
        return [row[0] for row in reader.execute("SELECT text FROM notes ORDER BY rowid")]
    finally:
        reader.close()


def adding(db, *texts):
    def write():
        for text in texts:
            db.execute("INSERT INTO notes VALUES (?)", (text,))
        return len(texts)

    return write


async def met(db) -> None:
    """Until a write has met the lock: the task that waits is then asleep between two tries."""
    async with asyncio.timeout(TEST_SECONDS):
        while db.locked_since is None:
            await asyncio.sleep(0)


async def test_a_free_database_is_written_at_once_without_yielding(db):
    others = []
    asyncio.get_running_loop().call_soon(others.append, "ran")

    assert await when_free(db, adding(db, "a", "b"), WHAT) == 2

    assert notes(db) == ["a", "b"] and others == []


async def test_the_loop_runs_on_during_the_lock_and_the_write_goes_in_once(db, lock):
    release = lock()
    waiting = asyncio.create_task(when_free(db, adding(db, "a", "b"), WHAT))
    await met(db)
    for _ in range(100):  # the loop is free, and so is the connection
        await asyncio.sleep(0)
        assert db.depth == 0
    assert not waiting.done() and notes(db) == []
    release()

    async with asyncio.timeout(TEST_SECONDS):
        assert await waiting == 2

    assert notes(db) == ["a", "b"] and db.locked_since is None


async def test_any_other_error_is_raised_at_once_and_leaves_nothing_behind(db):
    tries = []

    def broken():
        tries.append(1)
        adding(db, "half")()
        raise ValueError("a mistake")

    with pytest.raises(ValueError, match="a mistake"):
        await when_free(db, broken, WHAT)

    assert tries == [1] and notes(db) == []


async def test_a_database_error_names_what_is_lost(db, caplog):
    with pytest.raises(sqlite3.OperationalError):
        await when_free(db, lambda: db.execute("INSERT INTO nowhere VALUES (1)"), WHAT)

    assert WHAT in caplog.text


async def test_a_cancel_during_the_wait_tries_once_more(db, lock, caplog):
    release = lock()
    waiting = asyncio.create_task(when_free(db, adding(db, "a"), WHAT))
    await met(db)
    release()
    waiting.cancel()  # before the next try

    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert notes(db) == ["a"] and WHAT not in caplog.text


async def test_a_cancel_while_still_locked_names_what_is_lost(db, lock, caplog):
    release = lock()
    waiting = asyncio.create_task(when_free(db, adding(db, "a secret answer"), WHAT))
    await met(db)
    waiting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await waiting

    release()
    assert notes(db) == []
    assert WHAT in caplog.text and "a secret answer" not in caplog.text


async def test_what_need_not_be_kept_is_given_up_by_a_cancel(db, lock, caplog):
    release = lock()
    waiting = asyncio.create_task(when_free(db, adding(db, "a"), None))
    await met(db)
    release()
    waiting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert notes(db) == [] and "lost" not in caplog.text


async def test_a_closed_database_ends_the_wait(db, lock, caplog):
    lock()
    waiting = asyncio.create_task(when_free(db, adding(db, "a"), WHAT))
    await met(db)
    db.close()

    async with asyncio.timeout(TEST_SECONDS):
        with pytest.raises(sqlite3.ProgrammingError):
            await waiting

    assert WHAT in caplog.text


def test_write_once_tells_whether_it_was_stored(db, lock, caplog):
    assert write_once(db, adding(db, "a"), WHAT)
    assert WHAT not in caplog.text
    release = lock()
    assert not write_once(db, adding(db, "b"), WHAT)
    release()
    assert notes(db) == ["a"] and WHAT in caplog.text


async def test_until_free_waits_for_every_database(db, lock, tmp_path):
    other = Database(tmp_path / "other.sqlite3")
    try:
        assert is_free(other, db)
        await until_free(other, db)
        release = lock()
        assert not is_free(other, db)
        waiting = asyncio.create_task(until_free(other, db))
        for _ in range(20):
            await asyncio.sleep(0)
        assert not waiting.done()
        release()
        async with asyncio.timeout(TEST_SECONDS):
            await waiting
    finally:
        other.close()
