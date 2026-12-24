"""The control ledger while it cannot be written: another program holds its write lock, the disk is
full, the file is read-only or damaged, or the disk reports an error.

A device command is recorded before it is sent, so such a ledger would hold back the pump's
switch-off too. ``LateLedger`` then keeps some facts in a spare ledger, ``control_late.sqlite3``
next to the ledger and with room of its own (``late_space``), and writes them into the ledger once
it can be written again:

- the intents of a pump-off and of a protection write, and an operator's press of "pump off";
- that a queued action is void;
- the result of any command that was already sent;
- that the interlock is set, and the events of the interlock, a pump-off and an edge guard.

Everything else is refused (``ledger_locked``, ``ledger_unwritable``): rights, safety rules,
recovery numbers, clearing the interlock, the on-site check, the pump cooldown and the intent of
every other command.

When the spare ledger cannot be written either, a pump-off is still sent and its facts stay in
memory and in the log; a protection write is not sent (``NotRecorded``). Voids and results stay in
memory too: they permit no command, and the ledger must learn them.

What waits is read together with the ledger and covers it. Until it is written into the ledger,
every later fact waits behind it, so their order stays. The merge is one transaction that also
stores the batch's id: a spare ledger that a crash left full after the merge is only emptied. Every
write tries it first; with more than ``FEW`` facts one that failed is not repeated in the same tick
(``_wait_for_turn``).

Unreadable is never safe: an interlock that cannot be read is set, and the old write path has then
not stopped. A ledger that was once found damaged is not written again by this process. Nothing in
memory or in the spare ledger ever clears the interlock. With device control off, an unreadable
interlock alone sends no pump-off (``interlocked``).
"""

import logging
import sqlite3
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn, TypeVar

from growbridge.archive.db import LOCKED, Database, cannot_write
from growbridge.archive.ids import new_id
from growbridge.archive.models import ActionRecord, ActionState, Channel
from growbridge.control import late_facts, refusals
from growbridge.control.late_facts import Action, Fact, Happened, Interlocked, Reach, Waiting
from growbridge.control.late_space import reserve
from growbridge.control.ledger import (
    FLAG_INTERLOCK,
    FLAG_TRANSPORT_STOPPED,
    INTERLOCK,
    PUMP_OFF,
    PUMP_OFF_COMMAND,
    Event,
    Ledger,
)
from growbridge.control.pump_guard import LEFT_ARMED
from growbridge.ports import Denied

log = logging.getLogger(__name__)
T = TypeVar("T")

META_BATCH = "late_batch"  # in the spare ledger: the id of what it holds
META_MERGED = "late_batches_merged"  # in the ledger: ids the spare ledger may still show
MERGED_KEPT = 20  # of those, at most
META_PROBE = "write_probe"  # written only to find out whether the ledger takes a write
META_CLEAN_STOP = "clean_stop"  # "1": the last process ended with everything in the ledger
UNCLEAN_START = "unclean_start"  # the event of a start that did not find that
STARTUP = "startup"  # the event of every start
PROBE_SECONDS = 10.0  # between two such writes while nothing waits
MEMORY_ACTIONS = 5000  # actions kept in memory alone, at most
FEW = 500  # facts that every write may try to write at once: it takes about 2 ms
TURN_SECONDS = 0.9  # after a failed try to write more; shorter than the pause between two ticks
LATE_EVENTS = frozenset({INTERLOCK, PUMP_OFF, PUMP_OFF_COMMAND, LEFT_ARMED})
UNREADABLE = {FLAG_INTERLOCK: True, FLAG_TRANSPORT_STOPPED: False}  # what a flag then counts as


class NotRecorded(Exception):
    """Neither ledger took a record that must be stored before its command is sent."""


class LateLedger(Ledger):
    """Rights, safety rules and flags other than the interlock are written inside
    ``transaction``, which refuses them while the ledger cannot be written."""

    def __init__(
        self,
        db: Database,
        monotonic: Callable[[], float] = time.monotonic,
        reserve_bytes: int = 0,
        controls: bool = True,
    ):
        """``controls``: device control is on. While it is off, a doubt about the last run alone
        sets no interlock, since that would send a pump-off; the doubt is kept for a start with
        it on."""
        super().__init__(db)
        self._controls = controls
        self._doubt = False  # this run knows of a doubt it did not act on
        self._interlock_known = False  # as this run last read it, or set it since
        self._monotonic = monotonic
        self.unwritable: str | None = None  # why the ledger cannot be written; None also for a lock
        self._probe_at = 0.0  # monotonic: when to find out again
        self._waiting = Waiting()
        self._missing = Waiting()  # of what waits, what the spare ledger does not hold
        self._spare_batch = ""  # the id of what the spare ledger's file holds
        self._spare_old = False  # all that it holds is merged: it must be emptied first
        self._begun = False  # ``begin_run`` was stored: ``close`` says how the run ended
        self._failed: sqlite3.Error | None = None  # why many facts could not be merged this tick
        self._failed_at = 0.0  # monotonic
        self._takes_little = False  # after that a small write succeeded, or a second try failed
        self._spare_failed = False  # the spare ledger did not take many facts this tick
        self._lost = False  # facts were given up, so the run does not end cleanly
        self.spare_unread = False  # the spare ledger was there, but could not be read
        self.spare = self._open_spare(db.path)
        if self.spare is not None:
            # who drops the ledger's database without ``close`` need not know of this one
            weakref.finalize(db, self.spare.db.close)
            self._recall(self.spare)
        if self.spare is not None:
            reserve(self.spare.db, reserve_bytes)
        if self.spare_unread and controls:  # it may have held an interlock
            self._keep_in_memory(Interlocked())

    # --- whether the ledger can be written ----------------------------------------------------

    def catch_up(self) -> bool:
        """Write what waits into the ledger and find out whether it can be written again; it never
        waits. True when it takes writes and nothing waits. Only a real write counts after a full
        disk or the like, at most every ``PROBE_SECONDS``: an empty transaction works on a full
        disk too. Raises an error that says nothing about the file.

        Every tick begins with it, so here many facts are tried again (``_wait_for_turn``); asked
        once more in the same tick, it does as any write does."""
        if self._failed is None or self._monotonic() - self._failed_at >= TURN_SECONDS:
            self._next_turn()
        if self.db.damaged is not None:
            self._note(self.db.damaged)
            return False
        if not self._waiting and self.db.locked_since is None and self.unwritable is None:
            self._empty_spare()
            return True
        probe = self.unwritable is not None and not self._waiting
        if probe and self._monotonic() < self._probe_at:
            return False
        try:
            self._wait_for_turn()
        except sqlite3.Error as error:
            self._note(error)
            if cannot_write(error) is None:
                raise
            return False
        try:
            with self.db.transaction(wait=False):
                self._write_waiting()
                if probe:
                    self._write_probe()
        except sqlite3.Error as error:
            self._merge_failed(error)
            if cannot_write(error) is None:
                raise
            return False
        if self.unwritable is not None:
            log.info("the control ledger can be written again")
            self.unwritable = None
        self._merged()
        return True

    def require_free(self) -> None:
        """Refuse now if the ledger cannot be written, also when nothing has met that yet."""
        with self.transaction():
            self._write_probe()

    def _write_probe(self) -> None:
        self.set_meta(META_PROBE, str(self._monotonic()))

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Several writes as one step, refused as a whole while the ledger cannot be written."""
        if self.db.depth:  # a part of a step: the whole of it decides
            with self.db.transaction():
                yield
            return
        try:
            self._merge()
            self._require_sound()
            with self.db.transaction():
                yield
        except sqlite3.Error as error:
            if not self._goes_to_spare(error):
                raise
            self._refuse(error)

    def run_late(self, step: Callable[[], T]) -> T:
        """``step`` as one transaction; while the ledger cannot be written, ``step`` once more
        without one: each of its writes then goes as far as it may."""
        try:
            with self.transaction():
                return step()
        except Denied:  # nothing of it is in the ledger
            return step()
        except sqlite3.Error:
            if not self._waiting:
                raise
            return step()

    def _goes_to_spare(self, error: Exception) -> bool:
        """The one place that decides whether an error of the ledger sends a fact to the spare
        ledger: one that says the file cannot be written now. So does any failure while facts
        still wait: they go first, and a pump-off must not fail because they cannot be written."""
        return cannot_write(error) is not None or bool(self._waiting)

    def _refuse(self, error: sqlite3.Error) -> NoReturn:
        """End a write that may go nowhere else: refused, or with an error of the program."""
        self._note(error)
        refusal = refusals.ledger_refusal(error)
        if refusal is None:
            raise error
        raise refusal from error

    def _note(self, error: sqlite3.Error) -> None:
        """Remember why the ledger cannot be written. A lock is noted by ``Database``."""
        cause = cannot_write(error)
        if cause is None or cause == LOCKED:
            return
        if self.unwritable != cause:
            log.error("the control ledger cannot be written (%s): %s", cause, error)
        self.unwritable, self._probe_at = cause, self._monotonic() + PROBE_SECONDS

    def _require_sound(self) -> None:
        """Raise the damage found earlier: another write could make it worse."""
        if self.db.damaged is not None:
            again = sqlite3.DatabaseError(*self.db.damaged.args)
            again.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
            raise again

    # --- a process's start and end ------------------------------------------------------------

    def begin_run(self, at: float) -> None:
        """Part of the start's transaction. A process that did not say that it ended properly may
        have lost what was only in its memory, an interlock too: the interlock is set. A ledger
        no process has used yet has nothing to lose. With device control off nothing is set, and
        the mark then stays as it is after this run too, until a start with it on."""
        if self._begun:  # the same process starts again
            return
        self.interlocked()  # known from here on, should the ledger become unreadable
        mark = self.meta(META_CLEAN_STOP)
        unclean = mark != "1" and bool(mark or self.events(STARTUP))
        self._doubt = not self._controls and (unclean or self.spare_unread)
        if self._doubt:
            log.warning("the last run may have lost records; nothing is sent while control is off")
        elif unclean:
            log.warning("the last run did not end properly: the pump is switched off once more")
            self.set_flag(FLAG_INTERLOCK, True)
            self.event(UNCLEAN_START, {}, at)
        self.set_meta(META_CLEAN_STOP, "0")

    def run_begun(self) -> None:
        """The start's transaction is stored."""
        self._begun = True

    def close(self) -> None:
        """The last try to write what waits before the process stops; it never raises."""
        self._probe_at = 0.0
        self._next_turn()
        try:
            if self.catch_up() and self._begun and not (self._lost or self._doubt):
                self.set_meta(META_CLEAN_STOP, "1")
        except Exception:
            log.exception("the control ledger could not be written at the stop")
        if self._missing:
            log.error("control records kept only in memory are lost; the log above has them")
        if self.spare is not None:
            self.spare.db.close()

    # --- what may wait ------------------------------------------------------------------------

    def insert_action(self, record: ActionRecord, fingerprint: str) -> None:
        def fact() -> Fact:
            found = self._known(record.request_id)
            # the same one: its insert reported an I/O error and is in the file all the same
            if found is not None and found != (record, fingerprint):
                raise sqlite3.IntegrityError(f"{record.request_id} is recorded already")
            return Action(record, fingerprint)

        insert = super().insert_action
        self._store(lambda: insert(record, fingerprint), fact, late_facts.reach(record))

    def update_action(self, record: ActionRecord) -> None:
        def fact() -> Fact:
            found = self._known(record.request_id)
            return Action(record, "" if found is None else found[1])

        update = super().update_action
        self._store(lambda: update(record), fact, late_facts.reach(record))

    def set_flag(self, key: str, value: bool) -> None:
        interlock = key == FLAG_INTERLOCK and value
        reach = Reach.MEMORY if interlock else Reach.LEDGER
        try:
            self._store(lambda: self.set_meta(key, "1" if value else "0"), Interlocked, reach)
        except Exception:
            if interlock and not self.db.depth:  # whatever the error, the interlock holds
                self._keep_in_memory(Interlocked())
            raise

    def event(self, kind: str, detail: dict[str, Any], at: float) -> None:
        reach = Reach.MEMORY if kind in LATE_EVENTS else Reach.LEDGER
        write = super().event
        self._store(lambda: write(kind, detail, at), lambda: Happened(at, kind, detail), reach)

    def _known(self, request_id: str) -> tuple[ActionRecord, str] | None:
        """What is known of an action; one that cannot be read counts as new."""
        try:
            return self.action(request_id)
        except sqlite3.Error as error:
            log.warning("action %s could not be looked up: %s", request_id, error)
            return None

    def _store(self, write: Callable[[], None], fact: Callable[[], Fact], reach: Reach) -> None:
        """``write`` it into the ledger, after what waits, or keep the ``fact`` as far as it may
        go. Inside a transaction the whole of it decides."""
        if self.db.depth:
            write()
            return
        try:
            self._merge()
            self._require_sound()
            write()
        except sqlite3.Error as error:
            if not self._goes_to_spare(error):
                raise
            if reach is Reach.LEDGER:
                self._refuse(error)
            self._note(error)
            self._keep(fact(), reach, error)

    def _keep(self, fact: Fact, reach: Reach, cause: sqlite3.Error) -> None:
        fact = self._waiting.numbered(fact)
        if self._store_in_spare(fact):
            self._waiting.add(fact)
        elif reach is Reach.MEMORY:
            self._keep_in_memory(fact)
        else:
            raise NotRecorded("neither the control ledger nor the spare one took it") from cause

    def _keep_in_memory(self, fact: Fact) -> None:
        log.error("a control record is kept only in memory and here: %s", fact.text())
        self._waiting.add(fact)
        self._missing.add(fact)
        while len(self._missing.actions) > MEMORY_ACTIONS:
            self._give_up_one()

    def _give_up_one(self) -> None:
        """Memory is full: the oldest confirmed pump-off goes first, else the oldest pump-off,
        else the oldest action. The interlock is never given up."""
        items = [item.record for item in self._missing.actions.values()]
        offs = [record for record in items if late_facts.stops_water(record)]
        confirmed = (record for record in offs if record.state is ActionState.CONFIRMED)
        gone = next(confirmed, (offs or items)[0]).request_id
        self._missing.drop(gone)
        self._waiting.drop(gone)
        self._lost = True
        log.error("memory is full: 1 control record was given up; the log above has %s", gone)

    # --- the spare ledger ---------------------------------------------------------------------

    def _open_spare(self, path: str) -> Ledger | None:
        """The spare ledger next to the ledger ``path``; None when it cannot be opened, which
        counts as one that cannot be written and never stops a start."""
        if path == ":memory:":
            return None
        main, db = Path(path), None
        file = main.with_name(f"{main.stem}_late{main.suffix}")
        there = file.exists()
        try:
            db = Database(file)
            spare = Ledger(db)
            db.never_wait()
            return spare
        except sqlite3.Error:
            log.exception("the spare control ledger could not be opened")
            self.spare_unread = there
            if db is not None:
                db.close()
            return None

    def _recall(self, spare: Ledger) -> None:
        """Take over what an earlier process left waiting. A spare ledger that cannot be read is
        not used."""
        merged = self.meta(META_MERGED).split()
        try:
            batch = spare.meta(META_BATCH)
            left = bool(batch) and batch not in merged
            waiting = late_facts.read(spare, batch) if left else Waiting()
        except Exception:
            log.exception("the spare control ledger could not be read; it is not used")
            spare.db.close()
            self.spare, self.spare_unread = None, True
            return
        self._spare_batch = batch
        self._spare_old = batch in merged  # the process ended before it was emptied
        if waiting:
            log.warning("records wait in the spare control ledger")
            self._waiting = waiting

    def _store_in_spare(self, fact: Fact) -> bool:
        """False when it took nothing, whatever the database's error."""
        if self.spare is None:
            return False
        if self._spare_old:
            return self._write_spare([*self._waiting.facts(), fact])
        if self._write_spare([*self._missing.facts(), fact]):
            return True
        if not self._missing:
            return False
        # what is missing may be too much for a full disk: this fact alone may still fit
        missing = self._missing
        if not self._write_spare([fact]):
            return False
        if isinstance(fact, Action):  # an older state must not be written over it later
            missing.actions.pop(fact.record.request_id, None)
        self._missing = missing
        return True

    def _write_spare(self, facts: list[Fact]) -> bool:
        """All of ``facts`` or none; False when none. Many are tried once in a tick, and then a
        fact alone, as whenever they do not fit."""
        spare, many = self.spare, len(facts) > FEW
        assert spare is not None
        if many and self._spare_failed:
            return False
        try:
            with spare.db.transaction():
                if self._spare_old:
                    late_facts.empty(spare)
                late_facts.write(spare, facts, numbers=True)
                spare.set_meta(META_BATCH, self._waiting.batch)
        except sqlite3.Error as error:
            self._spare_failed |= many and cannot_write(error) != LOCKED
            log.warning("the spare control ledger cannot be written: %s", error)
            return False
        self._spare_batch, self._spare_old = self._waiting.batch, False
        self._missing = Waiting()
        return True

    def _merge(self) -> None:
        if not self._waiting:
            return
        self._require_sound()
        self._wait_for_turn()
        try:
            with self.db.transaction():
                self._write_waiting()
        except sqlite3.Error as error:
            self._merge_failed(error)
            raise
        self._merged()

    def _merge_failed(self, error: sqlite3.Error) -> None:
        """A commit that reported an I/O error may be in the file after a power cut, this batch's
        id with it. What is added from now on must not pass as merged then: a new id."""
        self._note(error)
        if not self._waiting or cannot_write(error) == LOCKED:
            return
        self._waiting.batch = new_id("late")
        if self._waiting.size() > FEW:
            second, self._failed = self._failed is not None, error
            self._failed_at = self._monotonic()
            self._takes_little = second or self._takes_a_write()

    def _takes_a_write(self) -> bool:
        try:
            with self.db.transaction():
                self._write_probe()
        except sqlite3.Error:
            return False
        return True

    def _wait_for_turn(self) -> None:
        """Writing many facts failed in this tick: it is not tried again before the next one, or a
        single pump-off would hold the event loop with five more tries. A small write asks instead
        whether the ledger can be written again; then all is tried once more. A ledger that took a
        small write right after the failure (a disk with a little room) cannot be asked that way.
        Raises while there is no new try."""
        if self._failed is None:
            return
        if self._takes_little:
            again = type(self._failed)(*self._failed.args)
            again.sqlite_errorcode = getattr(self._failed, "sqlite_errorcode", 0)
            raise again
        with self.db.transaction():
            self._write_probe()

    def _next_turn(self) -> None:
        """All that waits may be tried again, in the ledger and in the spare one."""
        self._failed, self._spare_failed = None, False

    def _write_waiting(self) -> None:
        """Inside a transaction of the ledger. The ids kept are those the spare ledger's file may
        show to a later process: a batch merged before that could not be emptied, or anything
        while the file cannot be read."""
        if not self._waiting:
            return
        late_facts.write(self, self._waiting.facts())
        before = self.meta(META_MERGED).split()
        still = [batch for batch in before if self.spare is None or batch == self._spare_batch]
        shown = [self._spare_batch] if self._spare_batch else []
        kept = [*still[-MERGED_KEPT:], *shown, self._waiting.batch]
        self.set_meta(META_MERGED, " ".join(dict.fromkeys(kept)))

    def _merged(self) -> None:
        """What waited is in the ledger now, or nothing did."""
        if self._waiting:
            log.info("the control ledger holds the records that waited now")
            self._waiting, self._missing = Waiting(), Waiting()
            self._spare_old = True
            self._next_turn()
        self._empty_spare()

    def _empty_spare(self) -> None:
        """Remove what is merged. A failure is tried again: the merged id keeps it unread."""
        if not self._spare_old:
            return
        if self.spare is not None:
            try:
                with self.spare.db.transaction():
                    late_facts.empty(self.spare)
            except sqlite3.Error as error:
                log.warning("the spare control ledger could not be emptied: %s", error)
                return
        self._spare_batch, self._spare_old = "", False

    # --- reading both -------------------------------------------------------------------------

    def damaged(self) -> bool:
        """The ledger's file is damaged, so what is read from it may be incomplete."""
        return self.db.damaged is not None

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
        """A flag that cannot be read, or stands in a damaged file, counts as ``UNREADABLE``
        says."""
        if key == FLAG_INTERLOCK and self._waiting.interlock:
            return True
        if key not in UNREADABLE:
            return super().flag(key)
        try:
            found = super().flag(key)
        except sqlite3.Error as error:
            self._note(error)
            log.warning("the flag %s cannot be read: %s", key, error)
            return UNREADABLE[key]
        return UNREADABLE[key] if self.damaged() else found

    def set_meta(self, key: str, value: str) -> None:
        if key == FLAG_INTERLOCK and value == "1":  # by any way: a step, a start or a merge
            self._interlock_known = True
        super().set_meta(key, value)

    def interlocked(self) -> bool:
        """Whether the interlock holds, and with it whether its pump-off is sent. With device
        control off, a ledger that cannot be read is not enough: then an interlock this run knows
        to be set counts, or a pump action without a known result."""
        if self._controls or self._waiting.interlock:
            return self.flag(FLAG_INTERLOCK)
        try:
            found = super().flag(FLAG_INTERLOCK)
        except sqlite3.Error as error:
            self._note(error)
            log.warning("the interlock cannot be read: %s", error)
            return self._interlock_known or self._pump_unsettled()
        if self.damaged():  # what is read may be old or incomplete: it can only add to it
            return found or self._interlock_known or self._pump_unsettled()
        self._interlock_known = found
        return found

    def _pump_unsettled(self) -> bool:
        """A pump action without a known result, as far as the actions can be read."""
        states = (ActionState.MAYBE_SENT, ActionState.UNKNOWN)
        try:
            records = self.actions_in(*states)
        except Exception as error:  # a damaged row too
            log.warning("the pump's actions cannot be read: %s", error)
            waiting = (item.record for item in self._waiting.actions.values())
            records = [record for record in waiting if record.state in states]
        return any(r.channel is Channel.PUMP and r.settled_at is None for r in records)

    def timed_events(self, *kinds: str) -> list[Event]:
        late = [(e.at, e.kind, e.detail) for e in self._waiting.events if e.kind in kinds]
        return super().timed_events(*kinds) + late

    def events(self, kind: str) -> list[dict[str, Any]]:
        return super().events(kind) + [e.detail for e in self._waiting.events if e.kind == kind]
