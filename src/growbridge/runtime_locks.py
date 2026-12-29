"""What the runtime does about a database that another program holds locked, and about a control
ledger that cannot be written for another reason.

Writes on the event loop must not wait for such a lock: the protection rules and the pump's
switch-off run on the same loop. Once the runtime has started, the alert database never waits
(``Database.never_wait``). While it is locked, or cannot be written for another reason, alerts and
their notifications stay in memory (``AlertBook``, ``Outbox``), critical ones are sent from there,
and ``LockedAlerts`` stores everything as soon as the file can be written.

The control ledger does not wait either: a pump-off and a protection write are then recorded in
the spare ledger (``control/late_ledger.py``) and sent. ``LockedLedger`` writes those records into
the ledger once it is free and tells of a lock that lasts. With a full disk or a damaged file the
control ledger works the same way. How long it has not been written counts for the run health.

The AI roles' records do not wait either: a model run does not start during a lock, and one that
was paid for already stores its work after it (``when_free``). The same holds for the compute
records: the cluster is not asked during a lock, and what it has answered is stored after it.

The workflow records do not wait either: a stage change or a person's operation is refused before
it touches a write right, and what nobody would repeat stays in memory
(``workflow/late_interventions.py``). ``LockedRecords`` tells of a lock that lasts on any of these
three.
"""

import logging
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import LOCKED, Database, cannot_write, is_free
from growbridge.observer.alerts import AlertBook
from growbridge.observer.late_alerts import drop_closed
from growbridge.observer.outbox import Outbox
from growbridge.ports import Denied

log = logging.getLogger(__name__)

LOCKED_KIND = "database_locked"
# the alert's key and param: the database's name
CONTROL, AGENTS, WORKFLOW, COMPUTE = "control", "agents", "workflow", "compute"
LOCKED_SECONDS = 60.0  # how long a lock lasts before it is told
CONTROL_MESSAGE = (
    "Another program has held the control records for over a minute. Pump-offs and protection "
    "still work; every other device action is on hold."
)
AGENTS_MESSAGE = (
    "Another program has held the AI roles' records for over a minute. Device control still works; "
    "the AI roles' work is paused and continues by itself afterwards."
)
WORKFLOW_MESSAGE = (
    "Another program has held the workflow records for over a minute. Pump-offs and protection "
    "still work; stage changes and operator actions cannot be saved."
)
COMPUTE_MESSAGE = (
    "Another program has held the compute records for over a minute. Device control still works; "
    "submitting and fetching compute jobs, and what the AI roles do with their tools, are paused "
    "and continue by themselves afterwards."
)
RECORDS = {  # what ``LockedRecords`` watches: the alert's code, message and severity
    AGENTS: ("database_locked_agents", AGENTS_MESSAGE, "warning"),
    COMPUTE: ("database_locked_compute", COMPUTE_MESSAGE, "warning"),
    WORKFLOW: ("database_locked_workflow", WORKFLOW_MESSAGE, "critical"),
}
UNWRITABLE_KIND = "ledger_unwritable"
UNWRITABLE_MESSAGE = (
    "The control records cannot be written. Pump-offs still work; protection works only while a "
    "record of it can be kept; every other device action is on hold."
)
SPARE_KIND = "spare_ledger"
SPARE_MESSAGE = (
    "The spare control records cannot be read and may hold records that were not taken over. While "
    "device control is on, the pump-off interlock is set until a pump-off is confirmed."
)


def waits_for_ledger(error: Exception) -> bool:
    """A refusal for the locked control ledger: a later tick tries again, and ``LockedLedger``
    tells of a lock that lasts, so a step need not fail for a short one."""
    return isinstance(error, Denied) and error.reason == "ledger_locked"


class _Told:
    """One alert about a database: told once, again when its params change, and closed. One that
    could not be stored or closed is tried again at the next step."""

    def __init__(
        self,
        kind: str,
        code: str,
        message: str,
        severity: str = "critical",
        key: str = CONTROL,
    ):
        self.kind, self.code, self.message, self.severity = kind, code, message, severity
        self.key = key
        self.params: dict[str, str] | None = {"?": ""}  # the last process may have left it open

    def show(
        self,
        runtime: Any,
        params: dict[str, str] | None,
        scope: tuple[str, str] | None = None,
    ) -> None:
        """Open with ``params``, or closed (None)."""
        if params == self.params:
            return
        if params is None:
            done = runtime.resolve_alert(self.kind, self.key, scope)
        else:  # ``alert`` does not tell whether it was stored
            args = (self.kind, self.key, self.message, self.severity, scope)
            done = runtime._alert(*args, code=self.code, params=params)
        if done:
            self.params = params


class LockedLedger:
    """A step of every tick, before the executor's: the records that wait go into the control
    ledger first, so that the interlock can clear in the same tick. It tells of a lock that lasts,
    and at once of a full disk, an I/O error or a damaged file, since those do not pass by
    themselves. The alert database may be on the same disk: an alert that cannot be stored holds
    nothing up; it stays in memory, or is tried again."""

    def __init__(self) -> None:
        self._failing_since: float | None = None  # monotonic: what waits is not all written
        self._locked = _Told(LOCKED_KIND, "database_locked_control", CONTROL_MESSAGE)
        self._unwritable = _Told(UNWRITABLE_KIND, "ledger_unwritable", UNWRITABLE_MESSAGE)
        self._spare = _Told(SPARE_KIND, "spare_ledger_unread", SPARE_MESSAGE, "warning")

    def step(self, runtime: Any, cell: Any = None) -> None:
        """Raises when what waits cannot be written because of a mistake of the program."""
        control = runtime.control if cell is None else cell.control
        scope = (
            ("device", cell.device_id)
            if cell is not None and getattr(runtime, "is_multi_device", False)
            else None
        )
        ledger = control.ledger
        if self._failing_since is None:
            self._failing_since = runtime.clock.monotonic()  # also when ``catch_up`` raises
        free = ledger.catch_up()
        if free:
            self._failing_since = None
        self._spare.show(runtime, {} if ledger.spare_unread else None, scope)
        cause = None if free else ledger.unwritable
        self._unwritable.show(runtime, None if cause is None else {"cause": cause}, scope)
        since = ledger.db.locked_since
        if free or cause is not None:
            self._locked.show(runtime, None, scope)
        elif since is not None and runtime.clock.monotonic() - since >= LOCKED_SECONDS:
            self._locked.show(runtime, {"database": CONTROL}, scope)

    def age(self, now: float) -> float:
        """For how many seconds the ledger could not be written, for whatever reason; 0 when it
        can. ``now`` is on the monotonic clock."""
        return 0.0 if self._failing_since is None else now - self._failing_since


class LockedRecords:
    """Tells of a lock that lasts on the AI roles', the compute or the workflow records.

    The AI roles' and the compute records: a warning, since device control needs none of them and
    the work that waits (``when_free``) goes on by itself; counted from the first write that met
    the lock. The workflow records: critical, since a stage cannot pause or end meanwhile. A quiet
    stage writes nothing there, so every step looks for a lock itself: a person hears of it before
    they need to act."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._told = _Told(LOCKED_KIND, *RECORDS[name], key=name)

    def _database(self, runtime: Any) -> Database | None:
        if self.name == WORKFLOW:
            return runtime.workflow.db
        if self.name == AGENTS:
            return runtime.agents_db
        return None if runtime.compute is None else runtime.compute.db

    def step(self, runtime: Any) -> None:
        looks = self.name == WORKFLOW
        db = self._database(runtime)
        # with no work waiting, nothing but this look would find out that the lock is over
        if db is None or (db.locked_since is None and not looks) or is_free(db):
            self._told.show(runtime, None)
            return
        since = db.locked_since
        if since is not None and runtime.clock.monotonic() - since >= LOCKED_SECONDS:
            self._told.show(runtime, {"database": self.name})


class LockedAlerts:
    """``book`` and ``outbox`` share one ``WriteGate``."""

    def __init__(self, book: AlertBook, outbox: Outbox, clock: Clock):
        self.book = book
        self.outbox = outbox
        self.clock = clock
        self._logged: str | None = None  # the cause the log has named since the last success

    def step(self, now: bool = False) -> None:
        """Store the alerts, notifications and outcomes that wait, all or none, and find out
        whether a lock is over. While the file cannot be written they go on waiting; after any
        other error too, but it is raised. ``now``: try even while the file rests."""
        book, outbox, gate = self.book, self.outbox, self.book.gate
        db = book.db
        with db.lock:  # an alert raised from a thread waits: it is not cleared unstored
            waits = book.late or outbox.waiting or db.locked_since is not None
            if not waits and db.damaged is None:
                gate.since = None
                return
            try:
                with gate.transaction(wait=False, now=now):
                    book.write_late()
                    written = outbox.write_late()
            except Exception as error:
                gate.stuck()
                drop_closed(book, outbox)
                cause = cannot_write(error)
                if cause is None:
                    raise
                if cause not in (LOCKED, self._logged):  # a lock is logged where it is met
                    log.warning("alerts cannot be stored and are kept in memory (%s)", cause)
                    self._logged = cause
                return
            self._logged = None
            if book.late:
                log.info("%d alerts kept in memory are stored now", len(book.late))
            book.stored()
            outbox.stored(written)
            if outbox.waiting:  # an outcome that is refused for good: ``deliver`` raises why
                gate.stuck()
            else:
                gate.since = None

    def age(self) -> float:
        """For how many seconds alerts, notifications or outcomes could not be stored, for
        whatever reason; 0 when they can."""
        known = (self.book.db.locked_since, self.book.gate.since)
        since = [moment for moment in known if moment is not None]
        return self.clock.monotonic() - min(since) if since else 0.0

    def close(self) -> None:
        """The last try before the process stops: it never waits and never raises. The log names
        the alerts that are lost, without their text."""
        try:
            self.step(now=True)
        except Exception:
            log.exception("the alerts kept in memory could not be stored")
        if self.book.late:
            names = ", ".join(f"{alert.kind} {alert.key}" for alert in self.book.late.values())
            log.error("%d alerts were not stored and are lost: %s", len(self.book.late), names)
        lost = self.outbox.count_undelivered_late()
        if lost:
            log.error("%d notifications were not queued and are lost", lost)
