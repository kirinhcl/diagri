"""Databases that cannot be written, without filling a real disk.

``fill`` is a really full SQLite file: it may take no new page (``max_page_count``), and rows of
ever smaller size use up the room left in the pages it has. ``Faulty`` makes chosen statements
fail with a chosen result code, for a failure at one exact write. ``damage`` overwrites the file.
"""

import sqlite3
from collections.abc import Callable
from pathlib import Path

PAGE = 4096
SIZES = (3000, 1000, 300, 100, 30, 10, 0)
NO_LIMIT = 2**30
FULL, IOERR, CONSTRAINT = sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_CONSTRAINT
FILLERS = (  # each takes a new row number and a padding
    "INSERT INTO control_actions VALUES ('filler-' || ?, '', 'filler', -1, ?)",
    "INSERT INTO control_events(at, kind, detail) VALUES (-1, 'filler' || substr(?, 1, 0), ?)",
    "INSERT INTO control_meta VALUES ('filler-' || ?, ?)",
)
WRITES = ("INSERT", "UPDATE", "DELETE")


def sqlite_error(code: int, text: str = "simulated") -> sqlite3.Error:
    kind = sqlite3.IntegrityError if code == CONSTRAINT else sqlite3.OperationalError
    made = kind(text)
    made.sqlite_errorcode = code
    return made


def fill(db) -> None:
    """No table of the control ledger ``db`` takes another row."""
    db.execute(f"PRAGMA max_page_count = {db.one('PRAGMA page_count')[0]}")
    db.execute("PRAGMA synchronous = OFF")  # the filler need not be safe on the disk, only quick
    number = 0
    for sql in FILLERS:
        for size in SIZES:
            while True:
                number += 1
                try:
                    db.connection.execute(sql, (number, "x" * size))
                except sqlite3.OperationalError as error:
                    assert error.sqlite_errorcode == FULL
                    break
    db.execute("PRAGMA synchronous = FULL")


def make_room(db) -> None:
    """There is space again; the filler goes."""
    db.execute(f"PRAGMA max_page_count = {NO_LIMIT}")
    with db.transaction():
        db.execute("DELETE FROM control_actions WHERE state = 'filler'")
        db.execute("DELETE FROM control_events WHERE kind = 'filler'")
        db.execute("DELETE FROM control_meta WHERE key LIKE 'filler-%'")


class Faulty:
    """Stands in for ``db.connection``: the statements ``picks`` chooses fail with ``code``."""

    def __init__(self, db, code: int, picks: Callable[[str, tuple], bool] | None = None):
        self.db, self.code, self.real = db, code, db.connection
        self.picks = picks or (lambda sql, _params: sql.lstrip().startswith(WRITES))
        self.failed: list[str] = []
        db.connection = self

    def execute(self, sql, params=()):
        if self.picks(sql, tuple(params)):
            self.failed.append(sql)
            raise sqlite_error(self.code)
        return self.real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.real, name)

    def stop(self) -> None:
        self.db.connection = self.real


def damage(db) -> None:
    """Every page of the file but the first is nonsense, as a new look at the file finds it."""
    path = Path(db.path)
    db.connection.close()  # the write-ahead log is in the file now, and nothing is cached
    size = path.stat().st_size
    with path.open("r+b") as file:
        file.seek(PAGE)
        file.write(b"\xa5" * (size - PAGE))
    db.connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    db.connection.row_factory = sqlite3.Row
    db.connection.execute("PRAGMA busy_timeout = 0")


HOW = ("full", "readonly", "io", "damaged")  # the four ways ``break_db`` knows


def break_file(db, how: str) -> Callable[[], None]:
    """As ``break_db`` for any database: a full disk is simulated, not filled."""
    return Faulty(db, FULL).stop if how == "full" else break_db(db, how)


def break_db(db, how: str) -> Callable[[], None]:
    """The control ledger ``db`` takes no write any more; returns what ends that (a damaged file
    stays damaged)."""
    if how == "full":
        fill(db)
        return lambda: make_room(db)
    if how == "readonly":
        db.execute("PRAGMA query_only = ON")
        return lambda: db.execute("PRAGMA query_only = OFF")
    if how == "io":
        return Faulty(db, IOERR).stop
    assert how == "damaged"
    damage(db)
    return lambda: None
