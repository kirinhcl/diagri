"""Durable notification outbox (architecture doc section 8.3).

A notification is one row per (event id, channel). Delivery records what the channel said:
``accepted``, ``unknown`` (it may or may not have arrived) or ``failed``. Anything not accepted is
retried with exponential backoff up to a cap and an attempt limit, so an ``unknown`` outcome can
produce a duplicate message; that is the accepted cost of never losing an alert. A send that does
not answer within ``SEND_LIMIT_SECONDS`` is ``unknown`` too, so one silent channel cannot hold up
the notifications queued behind it.
"""

import asyncio
import logging
from collections.abc import Collection, Mapping

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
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

    def _due(self, channels: Mapping[str, NotifyChannel]) -> list[tuple[str, str, str, int]]:
        rows = self.db.query(
            "SELECT event_id, channel, text, attempts FROM observer_outbox "
            "WHERE status != 'accepted' AND attempts < ? AND next_at <= ? "
            "ORDER BY created_at, event_id, channel",
            (self.max_attempts, self.clock.now()),
        )
        return [
            (r["event_id"], r["channel"], r["text"], r["attempts"])
            for r in rows
            if r["channel"] in channels
        ]

    def _record(self, event_id: str, channel: str, attempts: int, outcome: str) -> None:
        now = self.clock.now()
        delay = min(self.cap_seconds, self.base_seconds * 2 ** min(attempts, MAX_BACKOFF_EXPONENT))
        with self.db.transaction():
            self.db.execute(
                "UPDATE observer_outbox SET status = ?, attempts = ?, next_at = ? "
                "WHERE event_id = ? AND channel = ?",
                (outcome, attempts + 1, now + delay, event_id, channel),
            )
            self.db.execute(
                "INSERT INTO observer_deliveries(event_id, channel, outcome, at) "
                "VALUES (?, ?, ?, ?)",
                (event_id, channel, outcome, now),
            )

    async def deliver(self, channels: Mapping[str, NotifyChannel]) -> int:
        """Try every due notification once; returns how many were accepted."""
        accepted = 0
        for event_id, name, text, attempts in self._due(channels):
            try:
                # not wait_for: on 3.11 it drops a cancel of the job that meets a finished send
                async with asyncio.timeout(SEND_LIMIT_SECONDS):
                    outcome = await channels[name].send(text)
            except Exception as error:  # TimeoutError too: it may have been sent all the same
                # it may have been sent before the error; log the type only, never the text
                log.warning("channel %s raised %s; outcome unknown", name, type(error).__name__)
                outcome = "unknown"
            self._record(event_id, name, attempts, outcome)
            accepted += outcome == "accepted"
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
        that has no sender stays pending, but nothing can deliver it, so it is not overdue.
        """
        query = "SELECT MIN(created_at) AS oldest FROM observer_outbox WHERE status != 'accepted'"
        names = () if channels is None else tuple(channels)
        if channels is not None:
            query += f" AND channel IN ({', '.join('?' * len(names))})"
        row = self.db.one(query, names)
        return row["oldest"] if row else None
