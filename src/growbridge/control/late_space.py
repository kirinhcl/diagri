"""Room kept inside the spare control ledger's file, for the time when the disk is full.

A full disk takes no new page, so an ordinary spare ledger could not hold a single record then. At
each start the file is filled up to a size and the filler is deleted again: SQLite keeps the empty
pages in the file and uses them first. The write-ahead log needs room of its own, so it is made
about ``PIECE_BYTES`` long, and a checkpoint every ``CHECKPOINT_PAGES`` keeps it from growing.

It never stops a start: as much as fits is kept. On a file system that writes every change to a
new place (btrfs, ZFS) the room may not help; the records then stay in memory (``late_ledger``).
"""

import logging
import shutil
import sqlite3
from pathlib import Path

from growbridge.archive.db import Database

log = logging.getLogger(__name__)

RESERVED_BYTES = 16 * 1024**2  # room for roughly ten thousand records
SIMULATED_BYTES = 64 * 1024  # for a run on a simulated clock, which starts many times
PIECE_BYTES = 1024**2  # written in one step: also the length of the write-ahead log
CHECKPOINT_PAGES = 64
STEPS = ("CREATE TABLE late_space(filler BLOB)",)


def disk_free(path: str) -> int:
    return shutil.disk_usage(Path(path).parent).free


def reserve(db: Database, size: int) -> int:
    """Keep ``size`` bytes of empty pages in ``db``'s file; returns how many it has. At most half
    of the free disk is taken for it, so that the other databases can still be written."""
    if size <= 0:
        return 0
    try:
        db.execute("PRAGMA secure_delete = OFF")  # else every deleted page is written once more
        db.execute(f"PRAGMA wal_autocheckpoint = {CHECKPOINT_PAGES}")
        db.migrate("late_space", STEPS)
        _remove_filler(db)  # a crash may have left some
        have = _empty(db)
        try:
            target = min(size, have + disk_free(db.path) // 2)
        except OSError:  # unknown: the write itself tells
            target = size
        try:
            # with enough empty pages one piece is written all the same: the log starts at nothing
            _fill(db, target if have < target else min(have, PIECE_BYTES))
        finally:
            _remove_filler(db)
    except sqlite3.Error as error:
        log.warning("the spare control ledger could not keep all its room: %s", error)
    return _told(db, size)


def _fill(db: Database, size: int) -> None:
    while size > 0:
        piece = min(size, PIECE_BYTES)
        db.execute("INSERT INTO late_space VALUES (randomblob(?))", (piece,))
        size -= piece


def _remove_filler(db: Database) -> None:
    """One piece at a time: a large step would make the write-ahead log longer."""
    for row in db.query("SELECT rowid FROM late_space"):
        db.execute("DELETE FROM late_space WHERE rowid = ?", (row["rowid"],))


def _empty(db: Database) -> int:
    pages, size = db.one("PRAGMA freelist_count"), db.one("PRAGMA page_size")
    assert pages is not None and size is not None
    return int(pages[0]) * int(size[0])


def _told(db: Database, size: int) -> int:
    try:
        have = _empty(db)
    except sqlite3.Error:
        have = 0
    if have < size:
        log.warning("the spare control ledger keeps only %d of %d bytes free", have, size)
    return have
