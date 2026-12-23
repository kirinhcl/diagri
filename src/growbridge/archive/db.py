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
        instead (``is_busy`` tells that error from others); nested use has the lock already."""
        with self.lock:
            savepoint = f"sp{self.depth}"
            outermost = self.depth == 0
            if outermost:
                self._begin(wait)
            else:
                self.connection.execute(f"SAVEPOINT {savepoint}")
            self.depth += 1
            try:
                yield
            except BaseException:
                self.depth -= 1
                if outermost:
                    self.connection.execute("ROLLBACK")
                else:
                    self.connection.execute(f"ROLLBACK TO {savepoint}")
                    self.connection.execute(f"RELEASE {savepoint}")
                raise
            self.depth -= 1
            self.connection.execute("COMMIT" if outermost else f"RELEASE {savepoint}")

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
            return self.connection.execute(sql, params)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.connection.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.connection.execute(sql, params).fetchone()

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
