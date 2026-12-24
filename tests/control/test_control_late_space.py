"""The room the spare control ledger keeps in its own file, so that a full disk still leaves it
place for the records of a pump-off."""

import sqlite3
from pathlib import Path

import pytest

from growbridge.archive.db import Database, cannot_write
from growbridge.control import late_space
from growbridge.control.late_space import RESERVED_BYTES, reserve

MIB = 1024**2
PLENTY = 100 * RESERVED_BYTES


@pytest.fixture
def spare(tmp_path):
    db = Database(tmp_path / "control_late.sqlite3")
    db.execute("CREATE TABLE note(body TEXT)")
    yield db
    db.close()


def size(db) -> int:
    return db.one("PRAGMA page_count")[0] * db.one("PRAGMA page_size")[0]


def empty(db) -> int:
    return db.one("PRAGMA freelist_count")[0] * db.one("PRAGMA page_size")[0]


def wal(db) -> int:
    return Path(f"{db.path}-wal").stat().st_size


def no_more_disk(db) -> None:
    """From now on the file may not grow, as on a full disk."""
    db.execute(f"PRAGMA max_page_count = {db.one('PRAGMA page_count')[0]}")


def test_the_real_size_is_16_mib_and_fits_thousands_of_records(spare):
    assert RESERVED_BYTES == 16 * MIB

    assert reserve(spare, RESERVED_BYTES) >= RESERVED_BYTES

    assert empty(spare) >= RESERVED_BYTES and size(spare) < RESERVED_BYTES * 1.1
    assert 0.9 * MIB < wal(spare) < 2 * MIB
    no_more_disk(spare)
    before = wal(spare)
    with spare.transaction():
        for _ in range(3000):
            spare.execute("INSERT INTO note VALUES (?)", ("x" * 300,))
    for _ in range(300):  # each its own commit, as records are written
        spare.execute("INSERT INTO note VALUES (?)", ("x" * 1500,))
    assert wal(spare) <= max(before, 2 * MIB)
    assert spare.one("PRAGMA integrity_check")[0] == "ok"


def test_the_write_ahead_log_does_not_grow_while_records_are_written(spare):
    reserve(spare, MIB)
    before = wal(spare)

    for _ in range(400):
        spare.execute("INSERT INTO note VALUES (?)", ("x" * 1500,))

    assert wal(spare) == before


def test_a_second_start_does_not_make_the_file_larger(spare):
    reserve(spare, MIB)
    before = size(spare)
    again = Database(spare.path)
    try:
        assert reserve(again, MIB) >= MIB
        assert size(again) == before
    finally:
        again.close()


def test_filler_left_by_a_crash_is_removed(spare):
    reserve(spare, MIB)
    before = size(spare)
    spare.execute("INSERT INTO late_space VALUES (randomblob(500000))")

    reserve(spare, MIB)

    assert spare.one("SELECT COUNT(*) FROM late_space")[0] == 0 and size(spare) == before


def test_room_is_used_again_after_the_records_are_removed(spare):
    reserve(spare, MIB)
    no_more_disk(spare)
    for _ in range(3):
        for _ in range(400):
            spare.execute("INSERT INTO note VALUES (?)", ("x" * 1500,))
        spare.execute("DELETE FROM note")


def test_at_most_half_of_the_free_disk_is_taken(spare, monkeypatch):
    """The other files need the rest: a start that worked before must still work."""
    monkeypatch.setattr(late_space, "disk_free", lambda _path: MIB)

    reserve(spare, 4 * MIB)

    assert MIB // 2 <= empty(spare) < MIB


def test_no_free_disk_takes_nothing(spare, monkeypatch, caplog):
    monkeypatch.setattr(late_space, "disk_free", lambda _path: 0)
    before = size(spare)

    reserve(spare, MIB)

    assert size(spare) <= before + 8192  # the empty table alone
    assert "only" in caplog.text


@pytest.mark.parametrize("free", [PLENTY, OSError("no such device")])
def test_a_disk_that_fills_up_meanwhile_stops_no_start(spare, monkeypatch, caplog, free):
    """The free space was wrong, or could not be read: as much as fits is kept."""

    def disk_free(_path):
        if isinstance(free, Exception):
            raise free
        return free

    monkeypatch.setattr(late_space, "disk_free", disk_free)
    spare.execute("PRAGMA max_page_count = 600")

    reserve(spare, 16 * MIB)

    assert "only" in caplog.text
    assert spare.one("SELECT COUNT(*) FROM late_space")[0] == 0
    spare.execute("INSERT INTO note VALUES ('still works')")


def test_a_file_that_takes_nothing_stops_no_start(spare, caplog):
    spare.execute("PRAGMA query_only = ON")

    reserve(spare, MIB)

    assert "only" in caplog.text
    with pytest.raises(sqlite3.Error) as failed:
        spare.execute("INSERT INTO note VALUES ('x')")
    assert cannot_write(failed.value) == "readonly"


def test_nothing_is_done_without_a_size(spare):
    before = size(spare)

    assert reserve(spare, 0) == 0

    assert size(spare) == before
