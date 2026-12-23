"""Errors that end a transaction before its block does: the caller gets the first error, nothing of
the transaction is stored, and the connection can be used again."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from e2e_support import RecordingChannel, World, local

from growbridge.archive.db import is_busy
from growbridge.config import Settings
from growbridge.sim.clock import FakeClock

BIG = "x" * 200_000  # more than the free space of any page the file has already
FULL_TEXT = "database or disk is full"


class StubConnection:
    """The real connection, except that the statements in ``failing`` raise their error instead of
    running: for failures no pragma can bring about."""

    def __init__(self, real, failing):
        self.real = real
        self.failing = failing

    def __getattr__(self, name):
        return getattr(self.real, name)

    def execute(self, sql, params=()):
        if sql in self.failing:
            raise self.failing[sql]
        return self.real.execute(sql, params)


@pytest.fixture
def table(db):
    db.execute("CREATE TABLE item(id TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE part(item TEXT REFERENCES item(id) DEFERRABLE INITIALLY DEFERRED)")
    return db


def _fill(db) -> None:
    """Let the file grow no further, as on a full disk."""
    pages = db.one("PRAGMA page_count")[0]
    db.execute(f"PRAGMA max_page_count = {pages}")


def _add(db, item: str) -> None:
    db.execute("INSERT INTO item VALUES (?)", (item,))


def _items(db) -> list[str]:
    return [row["id"] for row in db.query("SELECT id FROM item ORDER BY id")]


def _error(code: int, text: str) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError(text)
    error.sqlite_errorcode = code
    return error


def _assert_usable(db) -> None:
    """Nothing is left open, and the next transaction stores its rows."""
    assert db.depth == 0
    assert not db.connection.in_transaction
    before = _items(db)
    with db.transaction():
        _add(db, "next")
    assert _items(db) == sorted([*before, "next"])


# --- the first error is the one raised -----------------------------------------------------------


@pytest.mark.parametrize("begin", ["transaction", "transaction_in_thread"])
def test_a_full_disk_is_the_error_the_caller_gets(table, begin):
    _fill(table)

    with pytest.raises(sqlite3.OperationalError, match=FULL_TEXT) as caught:
        with getattr(table, begin)():
            _add(table, "a")
            _add(table, BIG)

    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert not is_busy(caught.value)
    assert _items(table) == []
    _assert_usable(table)


def test_a_full_disk_in_a_nested_block_is_the_error_the_caller_gets(table):
    _fill(table)

    with pytest.raises(sqlite3.OperationalError, match=FULL_TEXT) as caught, table.transaction():
        _add(table, "outer")
        with table.transaction():
            _add(table, BIG)

    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert _items(table) == []
    _assert_usable(table)


def test_a_rollback_that_fails_does_not_replace_the_error(table):
    real = table.connection
    table.connection = StubConnection(
        real, {"ROLLBACK": _error(sqlite3.SQLITE_IOERR, "disk I/O error")}
    )

    with pytest.raises(ValueError, match="the first") as caught, table.transaction():
        raise ValueError("the first")

    assert "disk I/O error" in "".join(caught.value.__notes__)
    assert table.depth == 0
    table.connection = real
    real.execute("ROLLBACK")


# --- an outer block whose transaction is gone ----------------------------------------------------


def _write(db):
    _add(db, "later")


def _write_nested(db):
    with db.transaction():
        _add(db, "later")


def _read(db):
    _items(db)


def _nothing(db):
    pass


@pytest.mark.parametrize("go_on", [_write, _write_nested, _read, _nothing])
@pytest.mark.parametrize("nested", [True, False])
def test_a_block_that_goes_on_after_the_full_disk_ends_with_that_error(table, go_on, nested):
    _fill(table)
    first = []

    with pytest.raises(sqlite3.OperationalError) as caught, table.transaction():
        _add(table, "outer")
        try:
            if nested:
                with table.transaction():
                    _add(table, BIG)
            else:
                _add(table, BIG)
        except sqlite3.OperationalError as error:
            first.append(error)
        go_on(table)

    assert caught.value is first[0]
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert _items(table) == []
    _assert_usable(table)


def test_an_inner_block_that_cannot_be_undone_ends_the_whole_transaction(table):
    """Its rows would otherwise be committed with the outer block."""
    table.connection = StubConnection(
        table.connection, {"ROLLBACK TO sp1": _error(sqlite3.SQLITE_IOERR, "disk I/O error")}
    )

    with pytest.raises(ValueError, match="inner"), table.transaction():
        _add(table, "outer")
        try:
            with table.transaction():
                _add(table, "inner")
                raise ValueError("inner")
        except ValueError:
            pass

    assert _items(table) == []
    _assert_usable(table)


def test_an_inner_error_that_leaves_the_transaction_open_undoes_only_the_inner_block(table):
    with table.transaction():
        _add(table, "outer")
        with pytest.raises(sqlite3.IntegrityError), table.transaction():
            _add(table, "inner")
            _add(table, "outer")
        _add(table, "later")

    assert _items(table) == ["later", "outer"]


# --- a commit that fails -------------------------------------------------------------------------


def test_a_constraint_that_fails_at_the_commit_leaves_no_transaction_open(table):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), table.transaction():
        _add(table, "a")
        table.execute("INSERT INTO part VALUES ('missing')")

    assert _items(table) == []
    _assert_usable(table)


@pytest.mark.parametrize(
    ("code", "text"),
    [(sqlite3.SQLITE_FULL, FULL_TEXT), (sqlite3.SQLITE_IOERR, "disk I/O error")],
)
def test_a_disk_error_at_the_commit_leaves_no_transaction_open(table, code, text):
    real = table.connection
    table.connection = StubConnection(real, {"COMMIT": _error(code, text)})

    with pytest.raises(sqlite3.OperationalError, match=text) as caught, table.transaction():
        _add(table, "a")

    assert caught.value.sqlite_errorcode == code
    table.connection = real
    assert _items(table) == []
    _assert_usable(table)


# --- what the operator sees ----------------------------------------------------------------------


async def test_the_alert_and_the_log_of_the_archive_step_name_the_full_disk(tmp_path, caplog):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        auto_research=True,
    )
    world = World(settings, FakeClock(now=local("10:00")))
    try:
        runtime = await world.boot(channels={"email": RecordingChannel()})
        await world.beat(runtime)
        _fill(runtime.archive.db)
        received = runtime.bridge.store.db
        body = json.dumps({"sensor": {"temp": 20.0}, "note": BIG})
        received.execute("INSERT INTO samples VALUES (?, ?)", (runtime.clock.now(), body))
        received.commit()
        caplog.clear()

        await runtime.tick()

        [alert] = [a for a in runtime.book.open() if a.kind == "tick_step"]
        assert FULL_TEXT in alert.message
        assert "rollback" not in alert.message
        [record] = [r for r in caplog.records if r.getMessage().startswith("tick step")]
        assert FULL_TEXT in str(record.exc_info[1])
        assert "cannot rollback" not in caplog.text
    finally:
        await world.shutdown()
