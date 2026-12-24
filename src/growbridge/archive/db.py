"""SQLite access shared by the Auto Research services.

One connection per database file, explicit transactions, numbered migrations per namespace.
Never ``await`` inside ``transaction()``: every coroutine of the process shares the connection,
so a suspended transaction would absorb another coroutine's writes.
"""

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")
log = logging.getLogger(__name__)

PRAGMAS = ("journal_mode=WAL", "foreign_keys=ON", "synchronous=FULL")
BUSY_SECONDS = 5.0  # how long a write waits while another connection holds the file's write lock
RETRY_SECONDS = 0.05  # between two tries of a thread that waits for it
FREE_SECONDS = 0.25  # between two tries of a task on the event loop (``when_free``)
PRIMARY_CODE = 0xFF  # SQLite keeps the primary result code in the low byte of an extended one
LOCKED, DAMAGED = "locked", "damaged"
CAUSES = {  # why a file cannot be written now, by primary result code
    sqlite3.SQLITE_BUSY: LOCKED,
    sqlite3.SQLITE_FULL: "full",
    sqlite3.SQLITE_READONLY: "readonly",
    sqlite3.SQLITE_IOERR: "io",
    sqlite3.SQLITE_CANTOPEN: "io",
    sqlite3.SQLITE_CORRUPT: DAMAGED,
    sqlite3.SQLITE_NOTADB: DAMAGED,
}


def cannot_write(error: BaseException) -> str | None:
    """Why the database file cannot be used now: ``locked``, ``full``, ``readonly``, ``io`` or
    ``damaged``. None for every other error, such as wrong SQL or a broken constraint: that is a
    mistake of the program, not the state of the file or the disk."""
    return CAUSES.get(getattr(error, "sqlite_errorcode", 0) & PRIMARY_CODE)


def is_busy(error: BaseException) -> bool:
    """Whether another connection's lock caused ``error``; a full disk or an I/O error did not."""
    return cannot_write(error) == LOCKED


def is_free(*databases: "Database") -> bool:
    """Whether no other program holds the write lock of one of ``databases`` now. Another error is
    no lock: the write itself will meet and report it."""
    for db in databases:
        try:
            with db.transaction(wait=False):
                pass
        except sqlite3.Error as error:
            if is_busy(error):
                return False
    return True


async def until_free(*databases: "Database") -> None:
    """Return once ``is_free``; the event loop runs on meanwhile."""
    while not is_free(*databases):
        await asyncio.sleep(FREE_SECONDS)


async def when_free(db: "Database", write: Callable[[], T], what: str | None) -> T:
    """Do ``write`` in one transaction as soon as no other program holds the write lock of ``db``.
    There is no time limit: what waits here was paid for or has happened. Between two tries the
    event loop runs on and ``db.lock`` is free.

    ``write`` is synchronous and writes to ``db`` alone, so a try stores all of it or nothing, and
    a repeat stores nothing twice. Any error but a lock is raised at once. A cancel during the
    wait gets one more try, then goes on. ``what`` names in the log what was lost if that fails:
    an id and an amount, never the text of an answer. With None nothing is lost by giving up, and
    a cancel tries no more."""
    while True:
        try:
            with db.transaction(wait=False):
                return write()
        except sqlite3.Error as error:
            if not is_busy(error):
                if what is not None:
                    _log_lost(what, error)
                raise
        try:
            await asyncio.sleep(FREE_SECONDS)
        except asyncio.CancelledError:
            if what is not None:
                write_once(db, write, what)
            raise


def write_once(db: "Database", write: Callable[[], object], what: str) -> bool:
    """The last try, for a task that is being cancelled: like ``when_free``, but it never waits
    and never raises. Whether it was stored; if not, the log says that ``what`` is lost."""
    try:
        with db.transaction(wait=False):
            write()
    except Exception as error:
        _log_lost(what, error)
        return False
    return True


def _log_lost(what: str, error: Exception) -> None:
    log.error("%s could not be stored and is lost: %s", what, type(error).__name__)


class Database:
    ended_by: BaseException | None = None  # what ended the transaction while its block still runs
    damaged: sqlite3.Error | None = None  # the first error that said the file itself is damaged
    locked_since: float | None = None  # after ``never_wait``: when a write first met a lock
    _monotonic: Callable[[], float] | None = None  # set by ``never_wait``

    def __init__(self, path: Path | str):
        self.path = str(path)
        self.connection = sqlite3.connect(
            self.path, timeout=BUSY_SECONDS, isolation_level=None, check_same_thread=False
        )
        self.connection.row_factory = sqlite3.Row
        for pragma in PRAGMAS:
            self.connection.execute(f"PRAGMA {pragma}")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_steps("
            "namespace TEXT NOT NULL, step INTEGER NOT NULL, PRIMARY KEY(namespace, step))"
        )
        self.lock = threading.RLock()
        self.depth = 0

    def migrate(self, namespace: str, steps: Sequence[str]) -> None:
        """Run each statement of ``steps`` once; a namespace only ever appends steps. With nothing
        left to run it only reads, so it needs no write lock."""
        if self._steps_done(namespace).issuperset(range(len(steps))):
            return
        with self.transaction():
            done = self._steps_done(namespace)  # again: another connection may have run them
            for index, statement in enumerate(steps):
                if index in done:
                    continue
                self.execute(statement)
                self.execute("INSERT INTO schema_steps VALUES (?, ?)", (namespace, index))

    def _steps_done(self, namespace: str) -> set[int]:
        rows = self.query("SELECT step FROM schema_steps WHERE namespace = ?", (namespace,))
        return {row["step"] for row in rows}

    @contextmanager
    def transaction(self, wait: bool = True) -> Iterator[None]:
        """Commit on exit, roll back on error; nested use rolls back only the inner block.

        While another connection holds the file's write lock, the outermost transaction waits up
        to ``BUSY_SECONDS`` for it, and the event loop with it. ``wait=False`` raises at once
        instead (``is_busy`` tells that error from others); nested use has the lock already. After
        ``never_wait`` no transaction waits.

        A full disk and some other errors make SQLite roll back the whole transaction at once. An
        outer block that catches such an error cannot go on: its next statement, or its end,
        raises that error again, since the statement would be committed on its own."""
        with self.lock:
            savepoint = f"sp{self.depth}"
            outermost = self.depth == 0
            if outermost:
                self._begin(wait)
            else:
                self._check_open()
                self._control(f"SAVEPOINT {savepoint}")
            self.depth += 1
            try:
                yield
                self._check_open()
                self._control("COMMIT" if outermost else f"RELEASE {savepoint}")
            except BaseException as error:  # perhaps another database's: it says nothing of this
                self._undo(None if outermost else savepoint, error)
                raise
            finally:
                self.depth -= 1
                if outermost:
                    self.ended_by = None

    def _undo(self, savepoint: str | None, error: BaseException) -> None:
        """Roll back to ``savepoint`` (None: everything) after ``error``, which stays the error
        the caller gets: a rollback that fails too is only noted on it."""
        try:
            if savepoint is not None and self.connection.in_transaction:
                try:
                    self._control(f"ROLLBACK TO {savepoint}")
                    self._control(f"RELEASE {savepoint}")
                    return
                except sqlite3.Error as failed:  # the outer block must not commit these rows
                    error.add_note(f"rolling back the inner block failed: {failed}")
            if self.connection.in_transaction:
                self._control("ROLLBACK")
        except sqlite3.Error as failed:
            error.add_note(f"the rollback failed: {failed}")
        if self.ended_by is None:
            self.ended_by = error

    def _control(self, sql: str) -> None:
        """A statement that a transaction itself needs."""
        try:
            self.connection.execute(sql)
        except sqlite3.Error as error:
            self._note_damage(error)
            raise

    def _check_open(self) -> None:
        """Raise what ended the transaction if a block is still running without one."""
        if self.depth == 0:
            return
        if self.ended_by is not None:
            raise self.ended_by
        if not self.connection.in_transaction:
            raise sqlite3.OperationalError("the transaction was rolled back before its block ended")

    def _run(self, sql: str, params: Sequence[Any]) -> sqlite3.Cursor:
        self._check_open()
        try:
            return self.connection.execute(sql, params)
        except sqlite3.Error as error:
            if self.depth and not self.connection.in_transaction:
                self.ended_by = error
            self._met(error)
            raise

    def never_wait(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        """From now on every write on this connection, a single statement too, fails at once while
        another connection holds the file's write lock. Its callers must be able to try again.
        ``locked_since`` then tells, on the clock ``monotonic``, since when that has been so."""
        with self.lock:
            self.connection.execute("PRAGMA busy_timeout = 0")
            self._monotonic = monotonic

    def _note_damage(self, error: BaseException) -> None:
        if self.damaged is None and cannot_write(error) == DAMAGED:
            self.damaged = error
            log.error("%s is damaged: %s", Path(self.path).name, error)

    def _met(self, error: sqlite3.Error) -> None:
        self._note_damage(error)
        if self._monotonic is None or self.locked_since is not None or not is_busy(error):
            return
        self.locked_since = self._monotonic()
        log.warning("%s is locked by another program", Path(self.path).name)

    def _free(self) -> None:
        if self._monotonic is None or self.locked_since is None:
            return
        held = self._monotonic() - self.locked_since
        self.locked_since = None
        log.info("%s is free again after %.0f s", Path(self.path).name, held)

    def _begin(self, wait: bool) -> None:
        without_wait = not wait and self._monotonic is None
        if without_wait:
            self.connection.execute("PRAGMA busy_timeout = 0")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as error:
            self._met(error)
            raise
        finally:
            if without_wait:
                self.connection.execute(f"PRAGMA busy_timeout = {round(BUSY_SECONDS * 1000)}")
        self._free()

    @contextmanager
    def transaction_in_thread(self) -> Iterator[None]:
        """``transaction`` for a worker thread, never for the event loop: while another connection
        holds the file's write lock it tries again for up to ``BUSY_SECONDS``, and between two
        tries it lets go of ``lock``, so the loop can use this connection meanwhile."""
        deadline = time.monotonic() + BUSY_SECONDS
        while True:
            begun = False
            try:
                with self.transaction(wait=False):
                    begun = True
                    yield
                return
            except sqlite3.OperationalError as error:
                if begun or not is_busy(error) or time.monotonic() >= deadline:
                    raise
            time.sleep(RETRY_SECONDS)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            return self._run(sql, params)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            found = self._run(sql, params)
            try:
                return found.fetchall()
            except sqlite3.Error as error:  # a later row than the first
                self._note_damage(error)
                raise

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self._run(sql, params).fetchone()  # the first row was read by ``_run``

    @contextmanager
    def reader(self) -> Iterator["Database"]:
        """The file as it is at this moment: a read-only connection of its own, in one read
        transaction. For the thread that opens it and no other: a long read there keeps neither
        this connection's lock nor any writer waiting."""
        view = Database.__new__(Database)  # no pragmas, tables or migrations: it cannot write
        view.path, view.lock, view.depth = self.path, threading.RLock(), 0
        uri = Path(self.path).resolve().as_uri() + "?mode=ro"
        view.connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        try:
            view.connection.row_factory = sqlite3.Row
            view.execute("BEGIN")
            view.one("SELECT COUNT(*) FROM sqlite_master")  # the first read fixes the moment
            yield view
        finally:
            view.close()

    def close(self) -> None:
        with self.lock:
            self.connection.close()
