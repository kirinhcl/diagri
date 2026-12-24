"""Durable notification outbox (architecture doc section 8.3).

A notification is one row per (event id, channel); an alert that gets worse takes over its row and
is sent again. Delivery records what the channel said: ``accepted``, ``unknown`` (it may or may not
have arrived) or ``failed``. Anything not accepted is retried with exponential backoff up to a cap
and an attempt limit, so an ``unknown`` outcome can produce a duplicate message; that is the
accepted cost of never losing an alert. A send that does not answer within ``SEND_LIMIT_SECONDS``
is ``unknown`` too, so one silent channel cannot hold up the notifications queued behind it.

An outcome that cannot be recorded (a full disk, a locked file) is kept in memory and counts as if
it had been: every later delivery tries to record it, and the notification is sent again only when
its backoff says so, never when it was accepted. A restart forgets that memory, so what was sent
but not recorded before it is sent once more: a duplicate, at the same accepted cost.
"""

import asyncio
import logging
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.observer.alerts import SEVERITY_ORDER, Severity
from growbridge.observer.channels import NotifyChannel

log = logging.getLogger(__name__)

NAMESPACE = "observer_outbox"
DEFAULT_MAX_ATTEMPTS = 20
MAX_BACKOFF_EXPONENT = 30
SEND_LIMIT_SECONDS = 30.0  # the longest one send may take before its outcome counts as unknown
STEPS = (
    "CREATE TABLE observer_outbox("
    "event_id TEXT NOT NULL, channel TEXT NOT NULL, text TEXT NOT NULL, "
    "status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, "
    "created_at REAL NOT NULL, next_at REAL NOT NULL, PRIMARY KEY(event_id, channel))",
    "CREATE TABLE observer_deliveries("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, channel TEXT NOT NULL, "
    "outcome TEXT NOT NULL, at REAL NOT NULL)",
)


def _queued_severity(text: str | None) -> Severity | None:
    """The severity an alert text opens with. It is read from the text because every alert is
    queued as ``[severity] message``, also by the runtime and in rows of earlier versions."""
    for severity in SEVERITY_ORDER:
        if text is not None and text.startswith(f"[{severity}] "):
            return severity
    return None


@dataclass(frozen=True)
class _Sent:
    """What came of sending ``text`` once."""

    text: str
    outcome: str
    attempts: int  # of this text, this one included
    at: float
    next_at: float


def _error_kind(error: sqlite3.Error) -> tuple[type[sqlite3.Error], int | None]:
    return type(error), getattr(error, "sqlite_errorcode", None)


def _first_failure(
    first: sqlite3.Error | None, error: sqlite3.Error | None, event_id: str, channel: str
) -> sqlite3.Error | None:
    """The error a delivery raises: its first. A later one of another kind is only logged, by its
    type, never the text."""
    if first is None or error is None:
        return first or error
    if _error_kind(error) != _error_kind(first):
        log.warning(
            "the delivery of notification %s on channel %s could not be recorded either: %s",
            event_id,
            channel,
            type(error).__name__,
        )
    return first


class Outbox:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        base_seconds: float,
        cap_seconds: float,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ):
        self.db = db
        self.clock = clock
        self.base_seconds = base_seconds
        self.cap_seconds = cap_seconds
        self.max_attempts = max_attempts
        self._unreadable: set[tuple[str, str]] = set()  # (event id, channel) already warned about
        # sends the database does not hold yet, oldest first, by (event id, channel); the attempt
        # limit bounds each entry, and an entry goes once it is recorded
        self._unrecorded: dict[tuple[str, str], tuple[_Sent, ...]] = {}
        db.migrate(NAMESPACE, STEPS)

    def queue_notification(self, event_id: str, channel: str, text: str) -> bool:
        """Idempotent per event id and channel; ``False`` when it was already queued."""
        now = self.clock.now()
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO observer_outbox(event_id, channel, text, created_at, next_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (event_id, channel, text, now, now),
        )
        return cursor.rowcount == 1

    def queue_alert(self, event_id: str, channel: str, severity: Severity, message: str) -> bool:
        """Queue an alert, and again each time it is worse than the severity last queued for it;
        ``False`` when nothing was queued. The worse message takes the place of the earlier one,
        so an undelivered milder text is never sent after it, and it gets all its attempts. With
        nothing to queue it only reads: the tick asks again for every open alert, and a locked
        file must not matter then."""
        queued = self._text(event_id, channel)
        if queued is not None and not self._worse(event_id, channel, severity, queued):
            return False
        text = f"[{severity}] {message}"
        now = self.clock.now()
        with self.db.transaction():
            if self.queue_notification(event_id, channel, text):
                return True
            # nothing accepted yet: keep the age, so a channel that is down is still noticed
            accepted = queued is not None and self._accepted_unrecorded(event_id, channel, queued)
            self.db.execute(
                "UPDATE observer_outbox SET text = ?, attempts = 0, next_at = ?, "
                "created_at = CASE WHEN status = 'accepted' OR ? THEN ? ELSE created_at END, "
                "status = 'pending' WHERE event_id = ? AND channel = ?",
                (text, now, accepted, now, event_id, channel),
            )
        return True

    def _worse(self, event_id: str, channel: str, severity: Severity, queued: str) -> bool:
        """Whether ``severity`` is worse than the one the ``queued`` text opens with."""
        reached = _queued_severity(queued)
        if reached is None:
            self._warn_unreadable(event_id, channel)
            return False
        return SEVERITY_ORDER.index(severity) > SEVERITY_ORDER.index(reached)

    def _warn_unreadable(self, event_id: str, channel: str) -> None:
        """Once per event and channel until a restart: the tick asks again for every open alert.
        The text itself is never logged."""
        if (event_id, channel) in self._unreadable:
            return
        self._unreadable.add((event_id, channel))
        log.warning(
            "the text queued for alert %s on channel %s does not open with a severity; "
            "the alert is not sent again if it gets worse",
            event_id,
            channel,
        )

    def _text(self, event_id: str, channel: str) -> str | None:
        row = self.db.one(
            "SELECT text FROM observer_outbox WHERE event_id = ? AND channel = ?",
            (event_id, channel),
        )
        return row["text"] if row else None

    def _due(self, channels: Mapping[str, NotifyChannel]) -> list[tuple[str, str, str, int]]:
        now = self.clock.now()
        rows = self.db.query(
            "SELECT event_id, channel, text, attempts FROM observer_outbox "
            "WHERE status != 'accepted' AND attempts < ? AND next_at <= ? "
            "ORDER BY created_at, event_id, channel",
            (self.max_attempts, now),
        )
        due = []
        for row in rows:
            event_id, channel, text, attempts = row
            last = self._last_unrecorded(event_id, channel, text)
            if last is not None:  # the row does not know of this send yet
                attempts = last.attempts
                if last.outcome == "accepted" or last.next_at > now:
                    continue
            if channel in channels and attempts < self.max_attempts:
                due.append((event_id, channel, text, attempts))
        return due

    def _last_unrecorded(self, event_id: str, channel: str, text: str) -> _Sent | None:
        """The last send of exactly this text: a worse message starts afresh."""
        sends = self._unrecorded.get((event_id, channel), ())
        return sends[-1] if sends and sends[-1].text == text else None

    def _accepted_unrecorded(self, event_id: str, channel: str, text: str) -> bool:
        """Whether the channel accepted exactly this text and the row does not know of it yet."""
        last = self._last_unrecorded(event_id, channel, text)
        return last is not None and last.outcome == "accepted"

    def _keep(self, event_id: str, channel: str, text: str, attempts: int, outcome: str) -> None:
        """Remember the outcome of sending ``text`` until ``_record`` has written it."""
        now = self.clock.now()
        delay = min(self.cap_seconds, self.base_seconds * 2 ** min(attempts, MAX_BACKOFF_EXPONENT))
        sent = _Sent(text, outcome, attempts + 1, now, now + delay)
        key = (event_id, channel)
        self._unrecorded[key] = (*self._unrecorded.get(key, ()), sent)

    def _record(self, event_id: str, channel: str, wait: bool) -> sqlite3.Error | None:
        """Write the sends kept for one notification, all or none; returns the error that kept
        them in memory. A worse message queued since a send has taken its place and stays
        pending: that outcome is not its own."""
        try:
            with self.db.transaction(wait=wait):
                for sent in self._unrecorded[event_id, channel]:
                    self.db.execute(
                        "UPDATE observer_outbox SET status = ?, attempts = ?, next_at = ? "
                        "WHERE event_id = ? AND channel = ? AND text = ?",
                        (sent.outcome, sent.attempts, sent.next_at, event_id, channel, sent.text),
                    )
                    self.db.execute(
                        "INSERT INTO observer_deliveries(event_id, channel, outcome, at) "
                        "VALUES (?, ?, ?, ?)",
                        (event_id, channel, sent.outcome, sent.at),
                    )
        except sqlite3.Error as error:
            return error
        del self._unrecorded[event_id, channel]
        return None

    async def deliver(self, channels: Mapping[str, NotifyChannel]) -> int:
        """Try every due notification once; returns how many were accepted. An outcome that cannot
        be recorded does not keep the others waiting: the first such error is raised at the end.
        """
        accepted = 0
        failure: sqlite3.Error | None = None
        # The event loop waits with a write for another connection's lock: no write of an outcome
        # kept from an earlier delivery waits, and after one write has failed, no later one waits.
        for event_id, name in tuple(self._unrecorded):
            error = self._record(event_id, name, wait=False)
            failure = _first_failure(failure, error, event_id, name)
        for event_id, name, text, attempts in self._due(channels):
            if self._text(event_id, name) != text:
                continue  # replaced by a worse message during an earlier send: next time
            try:
                # not wait_for: on 3.11 it drops a cancel of the job that meets a finished send
                async with asyncio.timeout(SEND_LIMIT_SECONDS):
                    outcome = await channels[name].send(text)
            except Exception as error:  # TimeoutError too: it may have been sent all the same
                # it may have been sent before the error; log the type only, never the text
                log.warning("channel %s raised %s; outcome unknown", name, type(error).__name__)
                outcome = "unknown"
            self._keep(event_id, name, text, attempts, outcome)
            accepted += outcome == "accepted"
            error = self._record(event_id, name, wait=failure is None)
            failure = _first_failure(failure, error, event_id, name)
        if failure is not None:
            raise failure
        return accepted

    def status(self, event_id: str, channel: str) -> str | None:
        row = self.db.one(
            "SELECT status FROM observer_outbox WHERE event_id = ? AND channel = ?",
            (event_id, channel),
        )
        return row["status"] if row else None

    def results(self, event_id: str, channel: str) -> tuple[str, ...]:
        rows = self.db.query(
            "SELECT outcome FROM observer_deliveries WHERE event_id = ? AND channel = ? "
            "ORDER BY id",
            (event_id, channel),
        )
        return tuple(row["outcome"] for row in rows)

    def oldest_undelivered(self, channels: Collection[str] | None = None) -> float | None:
        """Creation time of the oldest notification that its channel has not accepted yet.

        With ``channels``, only notifications on those channels count: one queued for a channel
        that has no sender stays pending, but nothing can deliver it, so it is not overdue. One
        that was accepted does not count either while that outcome waits in memory.
        """
        query = (
            "SELECT event_id, channel, text, created_at FROM observer_outbox "
            "WHERE status != 'accepted'"
        )
        names = () if channels is None else tuple(channels)
        if channels is not None:
            query += f" AND channel IN ({', '.join('?' * len(names))})"
        waiting = (
            created_at
            for event_id, channel, text, created_at in self.db.query(query, names)
            if not self._accepted_unrecorded(event_id, channel, text)
        )
        return min(waiting, default=None)
