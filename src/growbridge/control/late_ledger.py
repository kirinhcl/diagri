"""The control ledger while another program holds its write lock.

A device command is recorded before it is sent, so a locked ledger would hold back the pump's
switch-off too. ``LateLedger`` then keeps some facts in a spare ledger, ``control_late.sqlite3``
next to the ledger, and writes them into the ledger once the lock is gone:

- the intents of a pump-off and of a protection write, and an operator's press of "pump off";
- that a queued action is void;
- the result of any command that was already sent;
- that the interlock is set, and the events of the interlock, a pump-off and an edge guard.

Everything else is refused (``ledger_locked``): rights, safety rules, recovery numbers, clearing
the interlock, the on-site check, the pump cooldown and the intent of every other command.

When the spare ledger cannot be written either, a pump-off is still sent and its facts stay in
memory and in the log; a protection write is not sent (``NotRecorded``). Voids and results stay in
memory too: they permit no command, and the ledger must learn them.

What waits is read together with the ledger and covers it. Until it is written into the ledger,
every later fact waits behind it, so their order stays. The merge is one transaction that also
stores the batch's id: a spare ledger that a crash left full after the merge is only emptied.
"""

import json
import logging
import sqlite3
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

from growbridge.archive.db import Database, is_busy
from growbridge.archive.ids import new_id
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.control import refusals, rights
from growbridge.control.ledger import (
    FLAG_INTERLOCK,
    INTERLOCK,
    PUMP_OFF,
    PUMP_OFF_COMMAND,
    Event,
    Ledger,
)
from growbridge.control.pump_guard import LEFT_ARMED

log = logging.getLogger(__name__)

META_BATCH = "late_batch"  # in the spare ledger: the id of what it holds
META_MERGED = "late_batches_merged"  # in the ledger: ids the spare ledger may still show
MERGED_KEPT = 20  # of those, at most
LATE_EVENTS = frozenset({INTERLOCK, PUMP_OFF, PUMP_OFF_COMMAND, LEFT_ARMED})
UNSENT = (ActionState.PENDING, ActionState.MAYBE_SENT)  # stored before the bytes leave


class NotRecorded(Exception):
    """Neither ledger took a record that must be stored before its command is sent."""


class Reach(Enum):
    """How far a write may go to be kept while the ledger is locked."""

    LEDGER = 1  # nowhere else: it is refused
    SPARE = 2  # into the spare ledger, or it fails
    MEMORY = 3  # into the spare ledger, else memory and the log: it never fails for a lock


class _Action(NamedTuple):
    record: ActionRecord
    fingerprint: str

    def write(self, ledger: Ledger) -> None:
        ledger.put_action(self.record, self.fingerprint)

    def text(self) -> str:
        return self.record.model_dump_json()


class _Happened(NamedTuple):
    at: float
    kind: str
    detail: dict[str, Any]

    def write(self, ledger: Ledger) -> None:
        Ledger.event(ledger, self.kind, self.detail, self.at)

    def text(self) -> str:
        return f"{self.kind} at {self.at}: {json.dumps(self.detail, sort_keys=True, default=str)}"


class _Interlocked(NamedTuple):
    def write(self, ledger: Ledger) -> None:
        ledger.set_meta(FLAG_INTERLOCK, "1")

    def text(self) -> str:
        return "the interlock is set"


Fact = _Action | _Happened | _Interlocked


@dataclass
class _Waiting:
    """What the ledger does not hold yet."""

    batch: str = field(default_factory=lambda: new_id("late"))
    actions: dict[str, _Action] = field(default_factory=dict)  # by request id, oldest first
    events: list[_Happened] = field(default_factory=list)
    interlock: bool = False

    def __bool__(self) -> bool:
        return bool(self.actions or self.events or self.interlock)

    def add(self, fact: Fact) -> None:
        if isinstance(fact, _Action):
            self.actions[fact.record.request_id] = fact
        elif isinstance(fact, _Happened):
            self.events.append(fact)
        else:
            self.interlock = True

    def write(self, ledger: Ledger) -> None:
        facts: list[Fact] = [*self.actions.values(), *self.events]
        for fact in facts + ([_Interlocked()] if self.interlock else []):
            fact.write(ledger)


class LateLedger(Ledger):
    """Rights, safety rules and flags other than the interlock are written inside
    ``transaction``, which refuses them while the ledger is locked."""

    def __init__(self, db: Database):
        super().__init__(db)
        self._waiting = _Waiting()
        self._spare_batch = ""  # the id of what the spare ledger's file holds
        self._spare_differs = False  # it holds something else than what waits
        self.spare = _open_spare(db.path)
        if self.spare is not None:
            # who drops the ledger's database without ``close`` need not know of this one
            weakref.finalize(db, self.spare.db.close)
            self._recall(self.spare)

    # --- the lock -----------------------------------------------------------------------------

    def catch_up(self) -> bool:
        """Write what waits into the ledger and find out whether a known lock is over; it never
        waits. True when the ledger takes writes and nothing waits. Raises any other error."""
        if not self._waiting and self.db.locked_since is None:
            self._empty_spare()
            return True
        try:
            with self.db.transaction(wait=False):
                self._write_waiting()
        except sqlite3.Error as error:
            if not is_busy(error):
                raise
            return False
        self._merged()
        return True

    def require_free(self) -> None:
        """Refuse at once while the ledger is known to be locked."""
        if not self.catch_up():
            raise refusals.ledger_locked()

    @contextmanager
    def transaction(self, late: bool = False) -> Iterator[None]:
        """Several writes as one step, refused as a whole while the ledger is locked. ``late``:
        run the block all the same, each of its writes then goes as far as it may."""
        begun = False
        try:
            self._merge()
            with self.db.transaction():
                begun = True
                yield
            return
        except sqlite3.Error as error:
            if begun or not self._goes_to_spare(error):
                raise
            if not late:
                self._refuse(error)
        yield

    def close(self) -> None:
        """The last try to write what waits before the process stops; it never raises."""
        try:
            self.catch_up()
        except Exception:
            log.exception("what waits for the control ledger could not be written")
        if self._waiting and (self.spare is None or self._spare_differs):
            log.error("control records kept only in memory are lost; the log above has them")
        if self.spare is not None:
            self.spare.db.close()

    def _goes_to_spare(self, error: Exception) -> bool:
        """The one place that decides whether an error of the ledger sends a fact to the spare
        ledger: another program's lock does. So does any failure while facts from a lock still
        wait: they go first, and a pump-off must not fail because they cannot be written."""
        return is_busy(error) or bool(self._waiting)

    @staticmethod
    def _refuse(error: sqlite3.Error) -> NoReturn:
        """End a write that may go nowhere else: refused for a lock, else with the error."""
        if not is_busy(error):
            raise error
        raise refusals.ledger_locked() from error

    # --- what may wait ------------------------------------------------------------------------

    def insert_action(self, record: ActionRecord, fingerprint: str) -> None:
        def fact() -> Fact:
            if self.action(record.request_id) is not None:
                raise sqlite3.IntegrityError(f"{record.request_id} is recorded already")
            return _Action(record, fingerprint)

        insert = super().insert_action
        self._store(lambda: insert(record, fingerprint), fact, _reach(record))

    def update_action(self, record: ActionRecord) -> None:
        def fact() -> Fact:
            found = self.action(record.request_id)
            return _Action(record, "" if found is None else found[1])

        update = super().update_action
        self._store(lambda: update(record), fact, _reach(record))

    def set_flag(self, key: str, value: bool) -> None:
        reach = Reach.MEMORY if key == FLAG_INTERLOCK and value else Reach.LEDGER
        self._store(lambda: self.set_meta(key, "1" if value else "0"), _Interlocked, reach)

    def event(self, kind: str, detail: dict[str, Any], at: float) -> None:
        happened = _Happened(at, kind, detail)
        reach = Reach.MEMORY if kind in LATE_EVENTS else Reach.LEDGER
        self._store(lambda: happened.write(self), lambda: happened, reach)

    def _store(self, write: Callable[[], None], fact: Callable[[], Fact], reach: Reach) -> None:
        """``write`` it into the ledger, after what waits, or keep the ``fact`` as far as it may
        go. Inside a transaction the ledger's lock is held already."""
        if self.db.depth:
            write()
            return
        try:
            self._merge()
            write()
        except sqlite3.Error as error:
            if not self._goes_to_spare(error):
                raise
            if reach is Reach.LEDGER:
                self._refuse(error)
            self._keep(fact(), reach, error)

    def _keep(self, fact: Fact, reach: Reach, cause: sqlite3.Error) -> None:
        if not self._store_in_spare(fact):
            if reach is not Reach.MEMORY:
                raise NotRecorded("neither the control ledger nor the spare one took it") from cause
            log.error("a control record is kept only in memory and here: %s", fact.text())
            self._spare_differs = True
        self._waiting.add(fact)

    # --- the spare ledger ---------------------------------------------------------------------

    def _recall(self, spare: Ledger) -> None:
        """Take over what an earlier process left waiting. A spare ledger that cannot be read is
        not used."""
        merged = self.meta(META_MERGED).split()
        try:
            batch = spare.meta(META_BATCH)
            waiting = _read(spare, batch) if batch and batch not in merged else _Waiting()
        except Exception:
            log.exception("the spare control ledger could not be read; it is not used")
            spare.db.close()
            self.spare = None
            return
        self._spare_batch = batch
        self._spare_differs = batch in merged  # the process ended before it was emptied
        if waiting:
            log.warning("records of a lock wait in the spare control ledger")
            self._waiting = waiting

    def _store_in_spare(self, fact: Fact) -> bool:
        """False when it took nothing, whatever the database's error."""
        spare, waiting = self.spare, self._waiting
        if spare is None:
            return False
        try:
            with spare.db.transaction():
                if self._spare_differs:
                    _empty(spare)
                    waiting.write(spare)
                spare.set_meta(META_BATCH, waiting.batch)
                fact.write(spare)
        except sqlite3.Error as error:
            log.warning("the spare control ledger cannot be written: %s", error)
            return False
        self._spare_batch, self._spare_differs = waiting.batch, False
        return True

    def _merge(self) -> None:
        if self._waiting:
            with self.db.transaction():
                self._write_waiting()
            self._merged()

    def _write_waiting(self) -> None:
        """Inside a transaction of the ledger. The ids kept are those the spare ledger's file may
        show to a later process: a batch merged before that could not be emptied, or anything
        while the file cannot be read."""
        if not self._waiting:
            return
        self._waiting.write(self)
        before = self.meta(META_MERGED).split()
        still = [batch for batch in before if self.spare is None or batch == self._spare_batch]
        kept = [*still[-MERGED_KEPT:], self._waiting.batch]
        self.set_meta(META_MERGED, " ".join(dict.fromkeys(kept)))

    def _merged(self) -> None:
        """What waited is in the ledger now, or nothing did."""
        if self._waiting:
            log.info("the control ledger holds the records of the lock now")
            self._waiting, self._spare_differs = _Waiting(), True
        self._empty_spare()

    def _empty_spare(self) -> None:
        """Remove what is merged. A failure is tried again: the merged id keeps it unread."""
        if not self._spare_differs:
            return
        if self.spare is not None:
            try:
                with self.spare.db.transaction():
                    _empty(self.spare)
            except sqlite3.Error as error:
                log.warning("the spare control ledger could not be emptied: %s", error)
                return
        self._spare_batch, self._spare_differs = "", False

    # --- reading both -------------------------------------------------------------------------

    def action(self, request_id: str) -> tuple[ActionRecord, str] | None:
        waiting = self._waiting.actions.get(request_id)
        if waiting is None:
            return super().action(request_id)
        return waiting.record, waiting.fingerprint

    def actions_in(
        self, *states: ActionState, right_number: int | None = None
    ) -> list[ActionRecord]:
        waiting = self._waiting.actions
        stored = super().actions_in(*states, right_number=right_number)
        found = [record for record in stored if record.request_id not in waiting]
        late = (item.record for item in waiting.values() if item.record.state in states)
        return found + [r for r in late if right_number in (None, r.right_number)]

    def flag(self, key: str) -> bool:
        return (key == FLAG_INTERLOCK and self._waiting.interlock) or super().flag(key)

    def timed_events(self, *kinds: str) -> list[Event]:
        late = [(e.at, e.kind, e.detail) for e in self._waiting.events if e.kind in kinds]
        return super().timed_events(*kinds) + late

    def events(self, kind: str) -> list[dict[str, Any]]:
        return super().events(kind) + [e.detail for e in self._waiting.events if e.kind == kind]


def _reach(record: ActionRecord) -> Reach:
    """How far this state of an action may go while the ledger is locked."""
    if record.settled_at is not None:  # settled afterwards, by a read-back or on site
        return Reach.LEDGER
    if record.state not in UNSENT:  # void, or the result of a command that was sent
        return Reach.MEMORY
    if _stops_water(record):
        return Reach.MEMORY
    return Reach.SPARE if record.right_kind is RightKind.PROTECTION else Reach.LEDGER


def _stops_water(record: ActionRecord) -> bool:
    """A pump-off of the interlock, the watchdog, a protection rule or a person. Not a stage's, a
    care rule's or a device test's: those can be tried again after the lock."""
    if record.channel is not Channel.PUMP or record.planned_level != 0 or record.outlet is not None:
        return False
    return record.right_kind is RightKind.PROTECTION or rights.persons_pump_off_record(record)


def _open_spare(path: str) -> Ledger | None:
    """The spare ledger next to the ledger ``path``; None when it cannot be opened, which counts
    as one that cannot be written and never stops a start."""
    if path == ":memory:":
        return None
    main, db = Path(path), None
    try:
        db = Database(main.with_name(f"{main.stem}_late{main.suffix}"))
        spare = Ledger(db)
        db.never_wait()
        return spare
    except sqlite3.Error:
        log.exception("the spare control ledger could not be opened")
        if db is not None:
            db.close()
        return None


def _read(spare: Ledger, batch: str) -> _Waiting:
    actions = spare.db.query("SELECT record, fingerprint FROM control_actions ORDER BY rowid")
    events = spare.db.query("SELECT at, kind, detail FROM control_events ORDER BY id")
    waiting = _Waiting(batch=batch, interlock=spare.flag(FLAG_INTERLOCK))
    for row in actions:
        record = ActionRecord.model_validate_json(row["record"])
        waiting.add(_Action(record, str(row["fingerprint"])))
    for row in events:
        waiting.add(_Happened(float(row["at"]), str(row["kind"]), json.loads(row["detail"])))
    return waiting


def _empty(spare: Ledger) -> None:
    for table in ("control_actions", "control_events", "control_meta"):
        spare.db.execute(f"DELETE FROM {table}")
