"""What the alert book and the outbox share while their database cannot be written or read: when a
write is tried, what the outbox's rows are meanwhile, and how much is kept in memory.

A lock, a full disk, a read-only file, an I/O error and a damaged file (``cannot_write``) all keep
alerts, notifications and outcomes in memory. Every other error is a mistake of the program and is
raised. A crash forgets the memory; what is still wrong then is raised and sent once more.
"""

import logging
import sqlite3
from collections import OrderedDict
from collections.abc import Collection, Iterable, Iterator, Sequence, Set
from contextlib import contextmanager
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import DAMAGED, LOCKED, Database, cannot_write

log = logging.getLogger(__name__)

REST_SECONDS = 10.0  # after a failure that is no lock, before the next try to write
KEPT_CLOSED = 1000  # alerts that were never stored and are closed: at most so many are kept
KEPT_ROWS = 5000  # rows of the outbox remembered for when they cannot be read
FINISHED = ("accepted", "given_up")  # nothing more is sent for a row with this status
Row = dict[str, Any]  # a row of the outbox
Key = tuple[str, str]  # its event id and channel


def _again(error: sqlite3.Error) -> sqlite3.Error:
    """``error`` anew: raised again and again, one object would collect every traceback."""
    made = type(error)(*error.args)
    made.sqlite_errorcode = getattr(error, "sqlite_errorcode", 0)
    return made


class WriteGate:
    """Every write of alerts and notifications passes here. A lock is tried every time. After any
    other failure the database rests for ``rest_seconds``, and a damaged one until the restart: a
    write then raises the same error without touching the file."""

    def __init__(self, db: Database, clock: Clock, rest_seconds: float = 0.0):
        self.db = db
        self.clock = clock
        self.rest_seconds = rest_seconds
        self.since: float | None = None  # monotonic: something waits to be stored since then
        self._error: sqlite3.Error | None = None  # why it rests
        self._until = 0.0
        self._unread: set[str] = set()  # the causes the log has named for a failed read

    def stuck(self) -> None:
        """Something could not be stored."""
        if self.since is None:
            self.since = self.clock.monotonic()

    def check(self, now: bool = False) -> None:
        """Raise the last failure while the database rests; with ``now`` only when it is damaged."""
        error = self.db.damaged
        if error is None and not now and self.clock.monotonic() < self._until:
            error = self._error
        if error is not None:
            self.stuck()
            raise _again(error)

    @contextmanager
    def transaction(self, wait: bool = True, now: bool = False) -> Iterator[None]:
        """As ``Database.transaction``, unless the database rests."""
        self.check(now)
        try:
            with self.db.transaction(wait=wait):
                yield
        except Exception as error:
            self._failed(error)
            raise
        if self.db.depth == 0:
            self._error = None

    def _failed(self, error: Exception) -> None:
        cause = cannot_write(error)
        if cause is None:
            return
        if cause != LOCKED:
            self._error = _again(error)
            self._until = self.clock.monotonic() + self.rest_seconds
        self.stuck()

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row] | None:
        """The rows found; None when they cannot be read, so the caller goes by what it knows. A
        damaged file is not read again: nothing is written to it, so memory knows it all. The log
        names each cause once until a restart, since every tick reads."""
        cause = None if self.db.damaged is None else DAMAGED
        if cause is None:
            try:
                return self.db.query(sql, params)
            except sqlite3.Error as error:
                cause = cannot_write(error)
                if cause is None:
                    raise
        if cause not in self._unread:
            self._unread.add(cause)
            log.warning("alerts cannot be read (%s); what was read last is shown", cause)
        return None


def key_of(row: Row) -> Key:
    return row["event_id"], row["channel"]


class KnownRows:
    """The outbox's rows as this process knows them: ``late`` holds those the table does not have
    yet, and what was last read or written of the table is remembered for when it cannot be read."""

    def __init__(self) -> None:
        self.late: dict[Key, Row] = {}
        # The table's rows, each in one of the two. They are apart so that no search for a finished
        # row passes the unfinished ones: every tick remembers all of those again.
        self._unfinished: dict[Key, Row] = {}
        # the one used last stands last; a plain dict is slow to give its first again and again
        self._finished: OrderedDict[Key, Row] = OrderedDict()

    def get(self, key: Key) -> Row | None:
        return self.late.get(key) or self._unfinished.get(key) or self._finished.get(key)

    def remember(self, row: Row) -> None:
        """The table holds ``row``. Beyond ``KEPT_ROWS`` the finished ones not asked for longest
        go; the tick asks for those of every open alert. An unfinished one is never dropped."""
        key = key_of(row)
        self._unfinished.pop(key, None)
        self._finished.pop(key, None)
        rows = self._finished if row["status"] in FINISHED else self._unfinished
        rows[key] = row
        while self._finished and len(self._unfinished) + len(self._finished) > KEPT_ROWS:
            self._finished.popitem(last=False)

    def remember_unfinished(self, rows: Iterable[Row]) -> None:
        """``rows`` are all the unfinished ones in the table."""
        found = {key_of(row): row for row in rows}
        gone = [row for key, row in self._unfinished.items() if key not in found]
        for row in gone:
            self.remember({**row, "status": "accepted"})
        for row in found.values():
            self.remember(row)

    def unfinished(self) -> list[Row]:
        """Oldest first; a row in memory stands for the one in the table."""
        rows = {**self._unfinished, **self.late}.values()
        waiting = [row for row in rows if row["status"] not in FINISHED]
        return sorted(waiting, key=lambda row: (row["created_at"], *key_of(row)))

    def forget(self, event_ids: Set[str]) -> tuple[Key, ...]:
        """Drop the rows in memory of these alerts, in one pass; returns their keys."""
        gone = tuple(key for key in self.late if key[0] in event_ids)
        for key in gone:
            del self.late[key]
        return gone


def drop_closed(book: Any, outbox: Any) -> None:
    """Keep ``KEPT_CLOSED`` closed alerts that were never stored: first those go that are not
    critical or whose message was accepted, then the oldest. Their notifications go with them. An
    open alert, and one the database holds, is never dropped."""
    closed: Collection[Any] = book.closed_unstored()
    extra = len(closed) - KEPT_CLOSED
    if extra <= 0:
        return
    undelivered = outbox.undelivered_critical()

    def value(alert: Any) -> tuple[bool, float]:
        return undelivered.get(alert.event_id, alert.severity == "critical"), alert.first_at

    dropped = {alert.event_id for alert in sorted(closed, key=value)[:extra]}
    for event_id in dropped:
        book.forget(event_id)
    outbox.forget(dropped)
    log.error("%d closed alerts kept in memory are dropped: there are too many", extra)
