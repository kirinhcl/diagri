"""The notifications of alerts that could not be queued because the outbox was locked.

The outbox is in the alert database, so while another program holds that file's write lock no
notification can be queued. They wait here, one per alert and channel, with the worst severity the
alert reached: that is what the outbox would have ended with, also when the alert has got milder
or was closed since. A crash forgets them; at the next start the observer queues the alerts that
are still open.
"""

import sqlite3

from growbridge.archive.db import is_busy
from growbridge.observer.alerts import SEVERITY_ORDER, Severity
from growbridge.observer.outbox import Outbox


class LateNotices:
    """Stands before the outbox for whoever queues alerts (``Runtime._announce``, ``Observer``)."""

    def __init__(self, outbox: Outbox):
        self.outbox = outbox
        # (event id, channel) -> the worst severity and its message, oldest first
        self.waiting: dict[tuple[str, str], tuple[Severity, str]] = {}

    def queue_alert(self, event_id: str, channel: str, severity: Severity, message: str) -> bool:
        """As ``Outbox.queue_alert``; ``False`` too when it has to wait. What waits goes first."""
        try:
            if not self.waiting:
                return self.outbox.queue_alert(event_id, channel, severity, message)
            self._keep(event_id, channel, severity, message)
            with self.outbox.db.transaction(wait=False):
                self.write_waiting()
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise
            self._keep(event_id, channel, severity, message)
            return False
        self.waiting.clear()
        return True

    def _keep(self, event_id: str, channel: str, severity: Severity, message: str) -> None:
        kept = self.waiting.get((event_id, channel))
        if kept is None or SEVERITY_ORDER.index(severity) > SEVERITY_ORDER.index(kept[0]):
            self.waiting[event_id, channel] = (severity, message)

    def write_waiting(self) -> None:
        """Queue what waits, inside the caller's transaction. The caller clears ``waiting`` once
        that is committed; queueing the same again would change nothing."""
        for (event_id, channel), (severity, message) in self.waiting.items():
            self.outbox.queue_alert(event_id, channel, severity, message)
