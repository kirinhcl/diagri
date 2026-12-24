"""The collection database: every reading received, and the bridge-only mode's operations.

The project archive reads the samples over this same connection, so no write may leave a
transaction open: its reads would hold on to an old view of the file, and once another program
had written, every later write here would fail until a restart.
"""

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .reading_queue import Reading, ReadingQueue, RowOwner

BUSY_SECONDS = 5.0  # how long ``begin`` and ``complete`` wait for another program's write lock
BATCH = 500  # readings stored in one transaction: some milliseconds on the event loop
CLOSE_SECONDS = 1.0  # part of the service's stop budget


class Store:
    def __init__(self, path: Path):
        self.path = path.resolve()
        # (archived_cursor(), clock) once the project archive protects unarchived history.
        self.history_guard = None
        self.readings = ReadingQueue()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # isolation_level None: only ``_transaction`` opens one, never a statement by itself
        self.db = sqlite3.connect(path, timeout=BUSY_SECONDS, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS samples(at REAL NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS samples_at ON samples(at);
            -- A table of its own and no new columns: the program before this one writes two
            -- values into samples, and must still be able to after a rollback of the code.
            CREATE TABLE IF NOT EXISTS sample_owners(
                sample INTEGER PRIMARY KEY, at REAL NOT NULL, device_id TEXT NOT NULL,
                stage_known INTEGER NOT NULL, experiment_id TEXT, stage_id TEXT);
            CREATE TABLE IF NOT EXISTS operations(
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, params TEXT NOT NULL,
                state TEXT NOT NULL, result TEXT, at REAL NOT NULL);
        """)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Commit on exit and roll back on any error, that of the commit included."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    @contextmanager
    def _no_waiting(self) -> Iterator[None]:
        """A transaction in here raises at once while another program holds the write lock."""
        self.db.execute("PRAGMA busy_timeout = 0")
        try:
            yield
        finally:
            self.db.execute(f"PRAGMA busy_timeout = {round(BUSY_SECONDS * 1000)}")

    @property
    def waiting(self) -> int:
        """Readings received and not stored yet."""
        return len(self.readings)

    def sample(self, data: dict, at: float | None = None, owner: RowOwner | None = None) -> None:
        """Store a reading, behind those that wait already. While the database cannot take it,
        for whatever reason, it waits in memory: no waiting here, and no ``sqlite3.Error``.
        ``owner`` is the one at the time it was received; None: unknown."""
        reading = Reading(time.time() if at is None else at, json.dumps(data), owner)
        if self.readings.full:
            self.save_waiting()  # there may be room by now
        self.readings.add(reading)
        self.save_waiting()

    def save_waiting(self) -> bool:
        """Store the readings that have waited longest, up to ``BATCH``; False when the database
        failed. They leave the queue only once they are committed."""
        batch = self.readings.first(BATCH)
        if not batch:
            return True
        try:
            with self._no_waiting():
                with self._transaction():
                    self._insert(batch)
                # before anything else can fail: a reading left in the queue is stored again
                self.readings.stored(len(batch))
        except sqlite3.Error as error:
            self.readings.failed(error)
            return False
        return True

    def _insert(self, batch: list[Reading]) -> None:
        """The readings and their owners, inside one transaction. An owner that a deleted row of
        the same number left behind is replaced, so it cannot hold up the queue."""
        owners = []
        for at, data, owner in batch:
            row = self.db.execute("INSERT INTO samples VALUES(?,?)", (at, data)).lastrowid
            if owner is not None:
                stage = (owner.stage_known, owner.experiment_id, owner.stage_id)
                owners.append((row, at, owner.device_id, *stage))
        self.db.executemany("INSERT OR REPLACE INTO sample_owners VALUES(?,?,?,?,?,?)", owners)

    def history(self, hours: float, limit: int = 500) -> list[dict]:
        rows = self.db.execute(
            "SELECT at,data FROM samples WHERE at>=? ORDER BY at DESC LIMIT ?",
            (time.time() - hours * 3600, limit),
        ).fetchall()
        return [{"timestamp": at, "data": json.loads(data)} for at, data in reversed(rows)]

    def prune(self, days: int) -> None:
        """Delete old samples and their owners. Raises at once while another program holds the
        write lock."""
        guard = self.history_guard
        if guard is None:
            sql, params = "DELETE FROM samples WHERE at<?", (time.time() - days * 86400,)
        else:
            # Archive-protected: only archived rows go, and nothing while the clock is unsynced.
            archived_cursor, clock = guard
            if not clock.synced:
                return
            # The newest row stays: samples has no AUTOINCREMENT, so an emptied table would
            # hand out rowids from 1 again. The archive would tell such rows apart by their
            # receive time, but would go through the file once more and give them longer ids.
            sql = (
                "DELETE FROM samples WHERE at<? AND rowid<=?"
                " AND rowid<(SELECT MAX(rowid) FROM samples)"
            )
            params = (clock.now() - days * 86400, archived_cursor())
        with self._no_waiting(), self._transaction():
            self.db.execute(sql, params)
            # owners stay until the lowest row left is above theirs: cheap, and they do no harm
            (first,) = self.db.execute("SELECT MIN(rowid) FROM samples").fetchone()
            if first is None:
                self.db.execute("DELETE FROM sample_owners")
            else:
                self.db.execute("DELETE FROM sample_owners WHERE sample<?", (first,))

    def series(self, hours: float, points: int = 600) -> dict:
        end = time.time()
        start = end - hours * 3600
        bucket = max(1, (end - start) / points)
        count = self.db.execute(
            "SELECT COUNT(*) FROM samples WHERE at BETWEEN ? AND ?", (start, end)
        ).fetchone()[0]
        rows = self.db.execute(
            "SELECT s.at,s.data FROM samples s JOIN ("
            "SELECT MAX(rowid) AS sample_id FROM samples WHERE at BETWEEN ? AND ? "
            "GROUP BY CAST((at-?)/? AS INTEGER)) b ON s.rowid=b.sample_id ORDER BY s.at",
            (start, end, start, bucket),
        ).fetchall()
        return {
            "samples": [{"timestamp": at, "data": json.loads(data)} for at, data in rows],
            "window": {"start": start, "end": end, "bucket_seconds": bucket},
            "total_samples": count,
            "downsampled": count > len(rows),
        }

    def iter_samples(self, start: float, end: float):
        # StreamingResponse may advance this iterator on different worker threads.
        # This dedicated connection is read-only and used sequentially by the iterator.
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        try:
            for at, data in db.execute(
                "SELECT at,data FROM samples WHERE at BETWEEN ? AND ? ORDER BY at", (start, end)
            ):
                yield at, json.loads(data)
        finally:
            db.close()

    def activity(self, limit: int = 20) -> list[dict]:
        rows = self.db.execute(
            "SELECT id,kind,params,state,at FROM operations ORDER BY at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            {
                "request_id": key,
                "action": kind,
                "params": json.loads(params),
                "state": state,
                "requested_at": at,
            }
            for key, kind, params, state, at in rows
        ]

    def operation(self, key: str):
        row = self.db.execute(
            "SELECT kind,params,state,result,at FROM operations WHERE id=?", (key,)
        ).fetchone()
        if row is None:
            return None
        return dict(zip(("kind", "params", "state", "result", "at"), row, strict=True))

    def begin(self, key: str, kind: str, params: dict) -> None:
        with self._transaction():
            self.db.execute(
                "INSERT INTO operations VALUES(?,?,?,'pending',NULL,?)",
                (key, kind, json.dumps(params, sort_keys=True), time.time()),
            )

    def complete(self, key: str, result: dict, state: str = "complete") -> None:
        with self._transaction():
            self.db.execute(
                "UPDATE operations SET state=?,result=? WHERE id=?",
                (state, json.dumps(result), key),
            )

    def pending(self) -> list[tuple[str, str]]:
        return self.db.execute("SELECT id,kind FROM operations WHERE state='pending'").fetchall()

    def last_pump(self) -> float:
        return self.db.execute(
            "SELECT COALESCE(MAX(at),0) FROM operations WHERE kind='pump'"
        ).fetchone()[0]

    def close(self):
        """Store what still waits, for at most ``CLOSE_SECONDS`` or until the first failure."""
        deadline = time.monotonic() + CLOSE_SECONDS
        try:
            while self.waiting and self.save_waiting() and time.monotonic() < deadline:
                pass
        finally:
            self.readings.give_up()
            self.db.close()
