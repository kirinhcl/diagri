"""What the runtime does about a database that another program holds locked.

Writes on the event loop must not wait for such a lock: the protection rules and the pump's
switch-off run on the same loop. Once the runtime has started, the alert database never waits
(``Database.never_wait``). Alerts and their notifications stay in memory meanwhile (``AlertBook``,
``LateNotices``), and ``LockedAlerts`` stores them as soon as the file is free.

The control ledger does not wait either: a pump-off and a protection write are then recorded in
the spare ledger (``control/late_ledger.py``) and sent. ``LockedLedger`` writes those records into
the ledger once it is free and tells of a lock that lasts.
"""

import logging
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import is_busy
from growbridge.observer.alerts import AlertBook
from growbridge.observer.late_alerts import LateNotices
from growbridge.ports import Denied

log = logging.getLogger(__name__)

LOCKED_KIND = "database_locked"
CONTROL = "control"  # the alert's key and param: the database's name
LOCKED_SECONDS = 60.0  # how long a lock lasts before it is told
CONTROL_MESSAGE = (
    "Another program has held the control records for over a minute. Pump-offs and protection "
    "still work; every other device action is on hold."
)


def waits_for_ledger(error: Exception) -> bool:
    """A refusal for the locked control ledger: a later tick tries again, and ``LockedLedger``
    tells of a lock that lasts, so a step need not fail for a short one."""
    return isinstance(error, Denied) and error.reason == "ledger_locked"


class LockedLedger:
    """A step of every tick, before the executor's: the records of a lock go into the control
    ledger first, so that the interlock can clear in the same tick."""

    def __init__(self) -> None:
        self._told: bool | None = None  # None: the last process may have left the alert open

    def step(self, runtime: Any) -> None:
        """Raises when what waits cannot be written for another reason than the lock."""
        ledger = runtime.control.ledger
        if ledger.catch_up():
            if self._told is not False and runtime.resolve_alert(LOCKED_KIND, CONTROL):
                self._told = False
            return
        since = ledger.db.locked_since
        if self._told or since is None or runtime.clock.monotonic() - since < LOCKED_SECONDS:
            return
        self._told = runtime._alert(  # ``alert`` does not tell whether it was stored
            LOCKED_KIND,
            CONTROL,
            CONTROL_MESSAGE,
            code="database_locked_control",
            params={"database": CONTROL},
        )


class LockedAlerts:
    def __init__(self, book: AlertBook, notices: LateNotices, clock: Clock):
        self.book = book
        self.notices = notices
        self.clock = clock
        self._failing_since: float | None = None  # monotonic; storing failed, lock or not

    def step(self) -> None:
        """Store the alerts and notifications that wait, all or none, and find out whether the
        lock is over. A lock leaves them waiting; any other error too, but it is raised."""
        db = self.book.db
        if not (self.book.late or self.notices.waiting or db.locked_since is not None):
            self._failing_since = None
            return
        try:
            with db.transaction(wait=False):
                self.book.write_late()
                self.notices.write_waiting()
        except Exception as error:
            if self._failing_since is None:
                self._failing_since = self.clock.monotonic()
            if not is_busy(error):
                raise
            return
        if self.book.late:
            log.info("%d alerts kept in memory are stored now", len(self.book.late))
        self.book.late.clear()
        self.notices.waiting.clear()
        self._failing_since = None

    def age(self) -> float:
        """For how many seconds alerts could not be stored; 0 when they can."""
        known = (self.book.db.locked_since, self._failing_since)
        since = [moment for moment in known if moment is not None]
        return self.clock.monotonic() - min(since) if since else 0.0

    def close(self) -> None:
        """The last try before the process stops: it never waits and never raises. The log names
        the alerts that are lost, without their text."""
        try:
            self.step()
        except Exception:
            log.exception("the alerts kept in memory could not be stored")
        if self.book.late:
            names = ", ".join(f"{alert.kind} {alert.key}" for alert in self.book.late.values())
            log.error("%d alerts were not stored and are lost: %s", len(self.book.late), names)
        elif self.notices.waiting:
            log.error("%d notifications were not queued and are lost", len(self.notices.waiting))
