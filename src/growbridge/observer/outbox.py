"""Durable notification outbox (architecture doc section 8.3).

A notification is one row per (event id, channel); an alert that gets worse takes over its row and
is sent again. Delivery records what the channel said: ``accepted``, ``unknown`` (it may or may not
have arrived) or ``failed``. Anything not accepted is retried with exponential backoff up to a cap,
so an ``unknown`` outcome can produce a duplicate message; that is the accepted cost of never
losing an alert. After many attempts an ``unknown`` one is repeated only every
``UNKNOWN_REPEAT_SECONDS``. A send that does not answer within ``SEND_LIMIT_SECONDS`` is
``unknown`` too, so one silent channel cannot hold up the notifications queued behind it.

The channels take turns, so the backlog of one that is down costs another at most the send under
way. Within a channel what was never tried goes first, then the fewest attempts, then the oldest;
every ``OVERDUE_TURN``-th send goes to one that has been kept waiting, so new notifications cannot
hold back a retry for ever.

``GIVE_UP_SECONDS`` after it was queued a notification is given up: logged once, not sent any more
and no longer undelivered. That is stored as the status ``given_up``, so a clock that is set back
does not revive it. Only a worse message for the same alert is sent again, as a new one.

An outcome that cannot be recorded (a full disk, a locked file) is kept in memory and counts as if
it had been: every later delivery tries to record it, and the notification is sent again only when
its backoff says so, never when it was accepted. A restart forgets that memory, so what was sent
but not recorded before it is sent once more: a duplicate, at the same accepted cost.

An alert that cannot be queued for such a reason waits in memory too, as the row the table would
have. A critical one is sent from there by all the rules above; a milder one waits for the table.
When the rows cannot be read, those last read count (``late_alerts.py``).

When some recipients of a channel accepted a message and others did not, a retry goes only to the
others. Who accepted is kept in memory only, so after a restart one retry goes to all of them.
"""

import asyncio
import logging
import sqlite3
from collections import deque
from collections.abc import Collection, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database, cannot_write
from growbridge.observer.alerts import SEVERITY_ORDER, Severity
from growbridge.observer.channels import NotifyChannel, Outcome, PartialChannel
from growbridge.observer.late_alerts import FINISHED, Key, KnownRows, Row, WriteGate, key_of

log = logging.getLogger(__name__)

NAMESPACE = "observer_outbox"
DEFAULT_MAX_ATTEMPTS = 20  # at the usual delays while the outcome is unknown
UNKNOWN_REPEAT_SECONDS = 6 * 3600.0  # after that many: it may have arrived each time
GIVE_UP_SECONDS = 7 * 86400.0
# A worse message keeps the age of an undelivered one queued up to this long ago, so the run health
# still notices a dead channel; beyond it, it gets the full time of its own.
KEEP_AGE_SECONDS = 86400.0
# The ``next_at`` of a given-up row. Versions before the status ``given_up`` send every row that
# is not accepted and is due, so after a rollback this keeps them from sending it.
NEVER = 1e12
CLOCK_STEP_SECONDS = 60.0  # a clock set back by more than this does not hold up a retry
OVERDUE_TURN = 4  # of a channel's sends, one in this many goes to a retry overdue by the cap
KEPT_SENDS = 20  # of one notification, while they cannot be recorded
PLAN_SECONDS = 1.0  # a delivery reads all rows again after so long, so time can make others due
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


def _after(row: Row, sends: Iterable[_Sent]) -> Row:
    """``row`` with the outcomes of ``sends``, as ``Outbox._write_sends`` leaves it."""
    for sent in sends:
        if row["text"] == sent.text and row["status"] != "given_up":
            result = {"status": sent.outcome, "attempts": sent.attempts, "next_at": sent.next_at}
            row = {**row, **result}
    return row


@dataclass(frozen=True)
class _Due:
    """A notification that may be sent now."""

    event_id: str
    channel: str
    text: str
    attempts: int  # of this text so far
    next_at: float

    @property
    def key(self) -> Key:
        return self.event_id, self.channel


class _Plan:
    """The notifications found due at one moment, in the orders they are taken from. What has been
    tried since is passed over, each once, so all picks together cost no more than the reading."""

    def __init__(self, due: Sequence[_Due], at: float, changes: int):
        """``due``: oldest first. ``changes``: those of the outbox before ``due`` was read."""
        self.due = due
        self.at = at
        self.changes = changes
        by_channel: dict[str, list[_Due]] = {}  # the channel of the oldest first
        for item in due:
            by_channel.setdefault(item.channel, []).append(item)
        # sorting is stable: of equal ones the oldest stays first
        self._least_tried = {
            name: deque(sorted(items, key=lambda item: item.attempts))
            for name, items in by_channel.items()
        }
        self._longest_due = {
            name: deque(sorted(items, key=lambda item: item.next_at))
            for name, items in by_channel.items()
        }

    def channels(self, tried: Collection[Key]) -> list[str]:
        """The channels with something left to try."""
        return [name for name in self._least_tried if self.least_tried(name, tried) is not None]

    def least_tried(self, channel: str, tried: Collection[Key]) -> _Due | None:
        return self._first(self._least_tried[channel], tried)

    def longest_due(self, channel: str, tried: Collection[Key]) -> _Due | None:
        return self._first(self._longest_due[channel], tried)

    @staticmethod
    def _first(items: deque[_Due], tried: Collection[Key]) -> _Due | None:
        while items and items[0].key in tried:
            items.popleft()
        return items[0] if items else None


def _error_kind(error: sqlite3.Error) -> tuple[type[sqlite3.Error], int | None]:
    return type(error), getattr(error, "sqlite_errorcode", None)


def _first_failure(
    first: sqlite3.Error | None, error: sqlite3.Error | None, what: str
) -> sqlite3.Error | None:
    """The error a delivery raises: its first, but a mistake of the program before one that only
    says the database cannot be written, which nobody need be told here. A later one of another
    kind is only logged, by its type, never the text; ``what`` names what it kept from being
    recorded."""
    if first is None or error is None:
        return first or error
    if cannot_write(first) is not None and cannot_write(error) is None:
        return error
    if _error_kind(error) != _error_kind(first):
        log.warning("%s could not be recorded either: %s", what, type(error).__name__)
    return first


def _delivery(event_id: str, channel: str) -> str:
    return f"the delivery of notification {event_id} on channel {channel}"


class Outbox:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        base_seconds: float,
        cap_seconds: float,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        gate: WriteGate | None = None,
    ):
        self.db = db
        self.clock = clock
        self.gate = gate or WriteGate(db, clock)  # the alert book's, when they share a database
        self._rows = KnownRows()
        self.base_seconds = base_seconds
        self.cap_seconds = cap_seconds
        self.max_attempts = max_attempts  # of one text, before an unknown outcome slows it down
        self._unreadable: set[tuple[str, str]] = set()  # (event id, channel) already warned about
        # sends the database does not hold yet, oldest first, by (event id, channel); each entry
        # holds the last ``KEPT_SENDS`` at most and goes once it is recorded
        self._unrecorded: dict[tuple[str, str], tuple[_Sent, ...]] = {}
        # when this process queued what is still undelivered, on the monotonic clock: a wall
        # clock that is put right must not make a fresh notification look days old
        self._queued: dict[tuple[str, str], float] = {}
        # by (event id, channel): the places of the recipients who accepted the message now in
        # the row, while others have not; it goes when that message is accepted, given up or
        # replaced
        self._reached: dict[tuple[str, str], set[int]] = {}
        # kept from one delivery to the next, since a delivery may be cut off after any send
        self._turns = 0
        self._last_turn: dict[str, int] = {}  # by channel: the turn it last had
        self._sends: dict[str, int] = {}  # by channel: sends that ended
        # goes up after every change of the rows but the outcome of a send: a delivery under way
        # then looks at all of them again
        self._changes = 0
        db.migrate(NAMESPACE, STEPS)

    def queue_notification(self, event_id: str, channel: str, text: str) -> bool:
        """Idempotent per event id and channel; ``False`` when it was already queued."""
        now = self.clock.now()
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO observer_outbox(event_id, channel, text, created_at, next_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (event_id, channel, text, now, now),
        )
        if cursor.rowcount != 1:
            return False
        self._queued[event_id, channel] = self.clock.monotonic()
        self._changes += 1
        return True

    def queue_alert(self, event_id: str, channel: str, severity: Severity, message: str) -> bool:
        """Queue an alert, and again each time it is worse than the severity last queued for it;
        ``False`` when nothing was queued, or in memory only because the database cannot be
        written. The worse message takes the place of the earlier one, so an undelivered milder
        text is never sent after it, and its attempts start afresh. With nothing to queue it only
        reads: the tick asks again for every open alert, and a locked file must not matter then."""
        key = (event_id, channel)
        with self.db.lock:
            queued = self._row(key)
            if queued is not None and not self._worse(event_id, channel, severity, queued["text"]):
                return False
            text = f"[{severity}] {message}"
            text.encode()  # one that can never be stored must not wait with the others
            now = self.clock.now()
            new_age = (
                queued is None
                or self._over(queued)
                or now - queued["created_at"] > KEEP_AGE_SECONDS
            )
            row = {
                "event_id": event_id,
                "channel": channel,
                "text": text,
                "status": "pending",
                "attempts": 0,
                "created_at": now if new_age else queued["created_at"],
                "next_at": now,
            }
            stored = self._store(row)
            self._changes += 1
            self._reached.pop(key, None)  # nobody has the worse message yet
            if new_age:
                self._queued[key] = self.clock.monotonic()
            return stored

    # --- rows the table does not have yet ------------------------------------------------------

    @property
    def waiting(self) -> bool:
        """Whether rows or outcomes wait in memory until the database can be written."""
        return bool(self._rows.late or self._unrecorded)

    def _store(self, row: Row) -> bool:
        """Write ``row``, after those that wait; ``False`` when it has to wait with them."""
        late = self._rows.late
        others = [other for key, other in late.items() if key != key_of(row)]
        older = bool(others)  # what is being written: those that waited, or ``row``
        try:
            with self.gate.transaction(wait=not late):
                for other in others:
                    self._write_row(other)
                older = False
                self._write_row(row)
                final = self.db.depth == 1
        except Exception as error:
            if cannot_write(error) is None:
                if not older:
                    raise
                self.gate.stuck()  # ``LockedAlerts`` raises it at every tick
            late[key_of(row)] = row
            return False
        if final:
            late.clear()
            for written in (*others, row):
                self._rows.remember(written)
        else:  # in an outer transaction that may still be rolled back
            late[key_of(row)] = row
        return True

    def _write_row(self, row: Row) -> None:
        self.db.execute(
            f"INSERT INTO observer_outbox({', '.join(row)}) VALUES ({', '.join('?' * len(row))})"
            " ON CONFLICT(event_id, channel) DO UPDATE SET text = excluded.text,"
            " status = excluded.status, attempts = excluded.attempts,"
            " created_at = excluded.created_at, next_at = excluded.next_at",
            tuple(row.values()),
        )

    def write_late(self) -> dict[Key, tuple[_Sent, ...]]:
        """Write the rows and outcomes that wait, inside the caller's transaction, which hands
        what this returns to ``stored`` once that is committed; writing the same again would
        change nothing. An outcome that is refused for good stays, and ``deliver`` raises why."""
        for row in self._rows.late.values():
            self._write_row(row)
        written = {}
        for key, sends in self._unrecorded.items():
            try:
                with self.db.transaction():
                    self._write_sends(key)
            except sqlite3.Error as error:
                if cannot_write(error) is not None:
                    raise
            else:
                written[key] = sends
        return written

    def stored(self, written: Mapping[Key, tuple[_Sent, ...]]) -> None:
        """The database holds the rows that waited, and the outcomes ``written``."""
        rows = dict(self._rows.late)
        self._rows.late.clear()
        for key in {**rows, **written}:
            row = rows.get(key) or self._rows.get(key)
            if row is not None:
                self._rows.remember(_after(row, written.get(key, ())))
        for key in written:
            del self._unrecorded[key]
        self._changes += 1  # a milder one no longer waits for the table

    def undelivered_critical(self) -> dict[str, bool]:
        """Of each alert with a critical message in memory: whether a channel still lacks it."""
        found: dict[str, bool] = {}
        for row in self._rows.late.values():
            if _queued_severity(row["text"]) == "critical":
                found[row["event_id"]] = found.get(row["event_id"], False) or not self._over(row)
        return found

    def count_undelivered_late(self) -> int:
        """How many messages in memory no channel has taken: a stop now loses them."""
        return sum(not self._over(row) for row in self._rows.late.values())

    def forget(self, event_ids: Set[str]) -> None:
        """Drop what waits in memory for these alerts."""
        for key in self._rows.forget(event_ids):
            for kept in (self._unrecorded, self._reached, self._queued):
                kept.pop(key, None)
        self._changes += 1

    # --- the severity and the rows -------------------------------------------------------------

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

    def _row(self, key: Key) -> Row | None:
        if key in self._rows.late:
            return self._rows.late[key]
        found = self.gate.rows(
            "SELECT * FROM observer_outbox WHERE event_id = ? AND channel = ?", key
        )
        if found is None:
            return self._rows.get(key)
        if not found:
            return None
        self._rows.remember(dict(found[0]))
        return dict(found[0])

    def _open_rows(self) -> list[Row]:
        """The rows not stored as finished, oldest first, those in memory included; ``_over``
        tells what is not stored yet."""
        with self.db.lock:
            found = self.gate.rows(
                f"SELECT * FROM observer_outbox WHERE status NOT IN {FINISHED!r} "
                "ORDER BY created_at, event_id, channel"
            )
            if found is not None:
                self._rows.remember_unfinished([dict(row) for row in found])
            return self._rows.unfinished()

    def _held_back(self, row: Row) -> bool:
        """Whether a notification waits for the database: only a critical one goes out without."""
        return key_of(row) in self._rows.late and _queued_severity(row["text"]) != "critical"

    def _expired(self, row: Row) -> bool:
        """Whether an undelivered notification is too old to be sent. One that this process queued
        must be that old on the monotonic clock too."""
        if self.clock.now() - row["created_at"] < GIVE_UP_SECONDS:
            return False
        queued = self._queued.get((row["event_id"], row["channel"]))
        return queued is None or self.clock.monotonic() - queued >= GIVE_UP_SECONDS

    def _over(self, row: Row) -> bool:
        """Whether nothing more is to be sent for this text: it was accepted or is given up, also
        while the database could not be told."""
        return (
            row["status"] in FINISHED
            or self._accepted_unrecorded(row["event_id"], row["channel"], row["text"])
            or self._expired(row)
        )

    def _give_up(self) -> sqlite3.Error | None:
        """Mark and log every notification that is too old, on a channel without a sender too;
        returns the error that kept them from being marked. They are not sent either way."""
        with self.db.lock:
            rows = {key_of(row): row for row in self._open_rows()}
            self._queued = {key: at for key, at in self._queued.items() if key in rows}
            old = {
                key: {**row, "status": "given_up", "next_at": NEVER}
                for key, row in rows.items()
                if self._expired(row) and not self._accepted_unrecorded(*key, row["text"])
            }
            self._reached = {
                key: reached
                for key, reached in self._reached.items()
                if key in rows and key not in old
            }
            late = {key: row for key, row in old.items() if key in self._rows.late}
            self._rows.late.update(late)
            self._log_given_up(late)
            in_table = {key: row for key, row in old.items() if key not in late}
            if not in_table:
                return None
            try:
                with self.gate.transaction(wait=False):
                    for key in in_table:
                        self.db.execute(
                            "UPDATE observer_outbox SET status = 'given_up', next_at = ? "
                            "WHERE event_id = ? AND channel = ?",
                            (NEVER, *key),
                        )
            except sqlite3.Error as error:
                return error
            for row in in_table.values():
                self._rows.remember(row)
            self._log_given_up(in_table)
            return None

    @staticmethod
    def _log_given_up(keys: Iterable[Key]) -> None:
        for event_id, channel in keys:
            log.warning(
                "notification %s on channel %s is given up: not delivered within %.0f days",
                event_id,
                channel,
                GIVE_UP_SECONDS / 86400,
            )

    def _delay(self, attempts: int, outcome: str) -> float:
        """How long to wait after attempt number ``attempts`` ended with ``outcome``."""
        if outcome == "unknown" and attempts >= self.max_attempts:
            return max(self.cap_seconds, UNKNOWN_REPEAT_SECONDS)
        exponent = min(max(attempts - 1, 0), MAX_BACKOFF_EXPONENT)
        return min(self.cap_seconds, self.base_seconds * 2**exponent)

    def _plan(self, channels: Mapping[str, NotifyChannel]) -> _Plan:
        changes = self._changes  # before the reading: a change during it is read again
        due = self._due(channels)
        return _Plan(due, self.clock.now(), changes)

    def _holds(self, plan: _Plan) -> bool:
        """Whether ``plan`` still tells what is due: no row was queued, stored or dropped since,
        and no clock step or passing of time can have made others due."""
        return plan.changes == self._changes and 0 <= self.clock.now() - plan.at < PLAN_SECONDS

    def _next(self, plan: _Plan, tried: Collection[Key]) -> _Due | None:
        """What to send next of what ``plan`` holds and was not ``tried``."""
        names = plan.channels(tried)
        if not names:
            return None
        channel = min(names, key=lambda name: self._last_turn.get(name, 0))
        if self._sends.get(channel, 0) % OVERDUE_TURN == OVERDUE_TURN - 1:
            longest = plan.longest_due(channel, tried)
            if longest is not None and self.clock.now() - longest.next_at > self.cap_seconds:
                return longest
        return plan.least_tried(channel, tried)

    def _due(self, channels: Mapping[str, NotifyChannel]) -> list[_Due]:
        """Every notification that may be sent now, oldest first."""
        now = self.clock.now()
        due = []
        for row in self._open_rows():
            event_id, channel, text = row["event_id"], row["channel"], row["text"]
            if channel not in channels or self._over(row) or self._held_back(row):
                continue
            attempts, outcome, next_at = row["attempts"], row["status"], row["next_at"]
            last = self._last_unrecorded(event_id, channel, text)
            if last is not None:  # the row does not know of this send yet
                attempts, outcome, next_at = last.attempts, last.outcome, last.next_at
            # further ahead than any delay: the clock was set back since
            latest = now + self._delay(attempts, outcome) + CLOCK_STEP_SECONDS
            if next_at <= now or next_at > latest:
                due.append(_Due(event_id, channel, text, attempts, next_at))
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
        """Remember the outcome of sending ``text`` until ``_record`` has written it. Beyond
        ``KEPT_SENDS`` the oldest one goes: only the last decides what happens next."""
        now = self.clock.now()
        delay = self._delay(attempts + 1, outcome)
        sent = _Sent(text, outcome, attempts + 1, now, now + delay)
        key = (event_id, channel)
        sends = (*self._unrecorded.get(key, ()), sent)
        for lost in sends[:-KEPT_SENDS]:
            log.warning(
                "attempt %d to send notification %s on channel %s is not recorded: "
                "the database cannot be written",
                lost.attempts,
                event_id,
                channel,
            )
        self._unrecorded[key] = sends[-KEPT_SENDS:]

    def _record(self, event_id: str, channel: str, wait: bool) -> sqlite3.Error | None:
        """Write the sends kept for one notification, all or none; returns the error that kept
        them in memory. A worse message queued since a send has taken its place and stays
        pending: that outcome is not its own. A given-up notification stays given up."""
        key = (event_id, channel)
        with self.db.lock:
            late = self._rows.late.get(key)
            try:
                with self.gate.transaction(wait=wait):
                    if late is not None:  # an outcome without its row would be lost on it
                        self._write_row(late)
                    self._write_sends(key)
            except sqlite3.Error as error:
                return error
            sends = self._unrecorded.pop(key)
            row = self._rows.get(key)
            self._rows.late.pop(key, None)
            if row is not None:
                self._rows.remember(_after(row, sends))
            return None

    def _write_sends(self, key: Key) -> None:
        for sent in self._unrecorded[key]:
            self.db.execute(
                "UPDATE observer_outbox SET status = ?, attempts = ?, next_at = ? "
                "WHERE event_id = ? AND channel = ? AND text = ? AND status != 'given_up'",
                (sent.outcome, sent.attempts, sent.next_at, *key, sent.text),
            )
            self.db.execute(
                "INSERT INTO observer_deliveries(event_id, channel, outcome, at) "
                "VALUES (?, ?, ?, ?)",
                (*key, sent.outcome, sent.at),
            )

    async def _send(self, channel: NotifyChannel, item: _Due) -> Outcome:
        """Send to the recipients who have not accepted this notification yet, where the channel
        can tell them apart, else to all."""
        if not isinstance(channel, PartialChannel):
            return await channel.send(item.text)
        key = (item.event_id, item.channel)
        outcome = await channel.send_missing(item.text, self._reached.setdefault(key, set()))
        if outcome == "accepted":
            self._reached.pop(key, None)
        return outcome

    async def deliver(self, channels: Mapping[str, NotifyChannel]) -> int:
        """Try the due notifications, each once at most, until nothing is due or one it has tried
        is due again (a retry, or a worse message), which the next delivery goes on with by the
        same rules; returns how many were accepted. An outcome that cannot be recorded does not
        keep the others waiting: the first such error is raised at the end.

        The event loop runs after every send and every record, also when a channel answers at
        once, so thousands of notifications hold up nothing else."""
        accepted = 0
        failure: sqlite3.Error | None = None
        # The event loop waits with a write for another connection's lock: no write of an outcome
        # kept from an earlier delivery waits, and after one write has failed, no later one waits.
        for event_id, name in tuple(self._unrecorded):
            if (event_id, name) not in self._unrecorded:
                continue  # stored or dropped while the loop ran
            error = self._record(event_id, name, wait=False)
            failure = _first_failure(failure, error, _delivery(event_id, name))
            await asyncio.sleep(0)
        # even after such a failure: one outcome that is refused for good must not keep the old
        # notifications from being given up
        failure = _first_failure(failure, self._give_up(), "the end of notifications too old")
        tried: set[Key] = set()
        plan: _Plan | None = None
        while True:
            # what was queued during a send does not wait for the rest
            if plan is None or not self._holds(plan):
                plan = self._plan(channels)
                if any(item.key in tried for item in plan.due):
                    break
            item = self._next(plan, tried)
            if item is None:
                break
            event_id, name, text = item.event_id, item.channel, item.text
            tried.add(item.key)
            self._turns += 1
            self._last_turn[name] = self._turns  # before the send, which may be cut off
            try:
                # not wait_for: on 3.11 it drops a cancel of the job that meets a finished send
                async with asyncio.timeout(SEND_LIMIT_SECONDS):
                    outcome = await self._send(channels[name], item)
            except Exception as error:  # TimeoutError too: it may have been sent all the same
                # it may have been sent before the error; log the type only, never the text
                log.warning("channel %s raised %s; outcome unknown", name, type(error).__name__)
                outcome = "unknown"
            self._keep(event_id, name, text, item.attempts, outcome)
            self._sends[name] = self._sends.get(name, 0) + 1
            accepted += outcome == "accepted"
            error = self._record(event_id, name, wait=failure is None)
            failure = _first_failure(failure, error, _delivery(event_id, name))
            await asyncio.sleep(0)  # only now: a cancel here loses no outcome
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
        that was accepted does not count either while that outcome waits in memory, nor does one
        that is given up, nor one that waits for the database and not for its channel (the run
        health counts that as ``alert_write``).
        """
        waiting = (
            row["created_at"]
            for row in self._open_rows()
            if (channels is None or row["channel"] in channels)
            and not self._over(row)
            and not self._held_back(row)
        )
        return min(waiting, default=None)
