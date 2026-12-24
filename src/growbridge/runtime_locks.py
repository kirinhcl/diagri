"""What the runtime does about a database that another program holds locked.

Writes on the event loop must not wait for such a lock: the protection rules and the pump's
switch-off run on the same loop. Once the runtime has started, the alert database never waits
(``Database.never_wait``). Alerts and their notifications stay in memory meanwhile (``AlertBook``,
``LateNotices``), and ``LockedAlerts`` stores them as soon as the file is free.
"""

import logging

from growbridge.archive.clock import Clock
from growbridge.archive.db import is_busy
from growbridge.observer.alerts import AlertBook
from growbridge.observer.late_alerts import LateNotices

log = logging.getLogger(__name__)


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
