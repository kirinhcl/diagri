"""The facts that the control ledger may learn late (``late_ledger.py``): what they are, how far
each may go, and how they are written into a ledger exactly once."""

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, NamedTuple

from growbridge.archive.ids import new_id
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.control import rights
from growbridge.control.ledger import FLAG_INTERLOCK, INTERLOCK, PUMP_OFF, Ledger

UNSENT = (ActionState.PENDING, ActionState.MAYBE_SENT)  # stored before the bytes leave


class Reach(Enum):
    """How far a write may go to be kept while the ledger cannot be written."""

    LEDGER = 1  # nowhere else: it is refused
    SPARE = 2  # into the spare ledger, or it fails
    MEMORY = 3  # into the spare ledger, else memory and the log: it never fails


class Action(NamedTuple):
    record: ActionRecord
    fingerprint: str

    def text(self) -> str:
        return self.record.model_dump_json()


class Happened(NamedTuple):
    at: float
    kind: str
    detail: dict[str, Any]

    def text(self) -> str:
        return f"{self.kind} at {self.at}: {_json(self.detail)}"


class Interlocked(NamedTuple):
    def text(self) -> str:
        return "the interlock is set"


Fact = Action | Happened | Interlocked


@dataclass
class Waiting:
    """Facts a ledger does not hold yet."""

    batch: str = field(default_factory=lambda: new_id("late"))
    actions: dict[str, Action] = field(default_factory=dict)  # by request id, oldest first
    events: list[Happened] = field(default_factory=list)
    interlock: bool = False

    def __bool__(self) -> bool:
        return bool(self.actions or self.events or self.interlock)

    def add(self, fact: Fact) -> None:
        if isinstance(fact, Action):
            self.actions[fact.record.request_id] = fact
        elif isinstance(fact, Happened):
            self.events.append(fact)
        else:
            self.interlock = True

    def facts(self) -> list[Fact]:
        return [*self.actions.values(), *self.events, *([Interlocked()] if self.interlock else [])]

    def drop(self, request_id: str) -> None:
        """Forget an action and its events. Never the interlock, nor the first event of one: that
        tells which action the interlock began with."""
        self.actions.pop(request_id, None)
        first = next((event for event in self.events if event.kind == INTERLOCK), None)
        self.events = [
            event
            for event in self.events
            if event is first
            or event.kind not in (PUMP_OFF, INTERLOCK)
            or event.detail.get("request_id") != request_id
        ]


def write(ledger: Ledger, facts: Iterable[Fact]) -> None:
    """Inside a transaction of ``ledger``. An action replaces what the ledger knows of it, and an
    event it already holds is not written again: a commit that reported an I/O error may have
    reached the file all the same."""
    items = list(facts)
    held = _events_since(ledger, [item.at for item in items if isinstance(item, Happened)])
    for fact in items:
        if isinstance(fact, Action):
            ledger.put_action(fact.record, fact.fingerprint)
        elif isinstance(fact, Interlocked):
            ledger.set_meta(FLAG_INTERLOCK, "1")
        elif (key := (fact.at, fact.kind, _json(fact.detail))) not in held:
            held.add(key)
            Ledger.event(ledger, fact.kind, fact.detail, fact.at)


def _events_since(ledger: Ledger, times: list[float]) -> set[tuple[float, str, str]]:
    if not times:
        return set()
    rows = ledger.db.query(
        "SELECT at, kind, detail FROM control_events WHERE at >= ?", (min(times),)
    )
    return {(float(row["at"]), str(row["kind"]), str(row["detail"])) for row in rows}


def read(ledger: Ledger, batch: str) -> Waiting:
    """Everything a spare ledger holds. Raises when anything in it cannot be read."""
    actions = ledger.db.query("SELECT record, fingerprint FROM control_actions ORDER BY rowid")
    events = ledger.db.query("SELECT at, kind, detail FROM control_events ORDER BY id")
    waiting = Waiting(batch=batch, interlock=ledger.flag(FLAG_INTERLOCK))
    for row in actions:
        record = ActionRecord.model_validate_json(row["record"])
        waiting.add(Action(record, str(row["fingerprint"])))
    for row in events:
        waiting.add(Happened(float(row["at"]), str(row["kind"]), json.loads(row["detail"])))
    return waiting


def empty(ledger: Ledger) -> None:
    for table in ("control_actions", "control_events", "control_meta"):
        ledger.db.execute(f"DELETE FROM {table}")


def reach(record: ActionRecord) -> Reach:
    """How far this state of an action may go while the ledger cannot be written."""
    if record.settled_at is not None:  # settled afterwards, by a read-back or on site
        return Reach.LEDGER
    if record.state not in UNSENT:  # void, or the result of a command that was sent
        return Reach.MEMORY
    if stops_water(record):
        return Reach.MEMORY
    return Reach.SPARE if record.right_kind is RightKind.PROTECTION else Reach.LEDGER


def stops_water(record: ActionRecord) -> bool:
    """A pump-off of the interlock, the watchdog, a protection rule or a person. Not a stage's, a
    care rule's or a device test's: those can be tried again once the ledger can be written."""
    if record.channel is not Channel.PUMP or record.planned_level != 0 or record.outlet is not None:
        return False
    return record.right_kind is RightKind.PROTECTION or rights.persons_pump_off_record(record)


def _json(detail: dict[str, Any]) -> str:
    """As ``Ledger.event`` stores it."""
    return json.dumps(detail, sort_keys=True, default=str)
