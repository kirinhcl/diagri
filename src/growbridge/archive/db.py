"""SQLite access shared by the Auto Research services.

One connection per database file, explicit transactions, numbered migrations per namespace.
Never ``await`` inside ``transaction()``: every coroutine of the process shares the connection,
so a suspended transaction would absorb another coroutine's writes.
"""

import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PRAGMAS = ("journal_mode=WAL", "foreign_keys=ON", "synchronous=FULL")
BUSY_SECONDS = 5.0  # how long a write waits while another connection holds the file's write lock
RETRY_SECONDS = 0.05  # between two tries of a thread that waits for it
PRIMARY_CODE = 0xFF  # SQLite keeps the primary result code in the low byte of an extended one


def is_busy(error: BaseException) -> bool:
    """Whether another connection's lock caused ``error``; a full disk or an I/O error did not."""
    code = getattr(error, "sqlite_errorcode", 0)
    return code & PRIMARY_CODE == sqlite3.SQLITE_BUSY


class Database:
    ended_by: BaseException | None = None  # what ended the transaction while its block still runs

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
        instead (``is_busy`` tells that error from others); nested use has the lock already.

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
                self.connection.execute(f"SAVEPOINT {savepoint}")
            self.depth += 1
            try:
                yield
                self._check_open()
                self.connection.execute("COMMIT" if outermost else f"RELEASE {savepoint}")
            except BaseException as error:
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
                    self.connection.execute(f"ROLLBACK TO {savepoint}")
                    self.connection.execute(f"RELEASE {savepoint}")
                    return
                except sqlite3.Error as failed:  # the outer block must not commit these rows
                    error.add_note(f"rolling back the inner block failed: {failed}")
            if self.connection.in_transaction:
                self.connection.execute("ROLLBACK")
        except sqlite3.Error as failed:
            error.add_note(f"the rollback failed: {failed}")
        if self.ended_by is None:
            self.ended_by = error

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
            raise

    def _begin(self, wait: bool) -> None:
        if wait:
            self.connection.execute("BEGIN IMMEDIATE")
            return
        self.connection.execute("PRAGMA busy_timeout = 0")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
        finally:
            self.connection.execute(f"PRAGMA busy_timeout = {round(BUSY_SECONDS * 1000)}")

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
            return self._run(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self._run(sql, params).fetchone()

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
