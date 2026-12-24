"""The autonomy switch of a project (design 2026-12-24, 5.1).

A project's owner allows the model roles, for some days, to fill gaps in the research design
themselves. Nothing in this module changes a protocol, a stage or a device, and no model tool uses
the switch yet. Whatever does later asks ``WorkflowService.autonomy_on``, and asks again right
before it writes (``require_autonomy``): a model run keeps the tool list it started with, and the
switch may end while it runs.

The table is only ever appended to: a row for each switching on (who, when, until when) and one
for its end (when, by whom or why). The state is the last row's.

The answer is no when in doubt: the clock is not synchronised, the record cannot be read, or the
project has another owner than the one who switched it on. The times are the server's. A clock set
back must neither lengthen the switch nor bring an ended one back, so the runtime's tick records
each end (``record_ends``), and a clock that goes back by more than ``CLOCK_TOLERANCE_SECONDS``
ends every switch. Only a change made while the server is stopped can pass unseen, as long as the
clock does not go back to before the switching on.
"""

import logging
import sqlite3
from typing import Any, Literal

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.models import Model
from growbridge.config import Settings
from growbridge.ports import Actor
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.permissions import require_operator

NAMESPACE = "autonomy_switches"
STEPS = (
    "CREATE TABLE autonomy_switches(id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " project_id TEXT NOT NULL, action TEXT NOT NULL CHECK (action IN ('on', 'end')),"
    " actor TEXT NOT NULL, at REAL NOT NULL, until REAL, reason TEXT NOT NULL DEFAULT '',"
    " CHECK (action = 'end' OR until IS NOT NULL))",
    "CREATE INDEX autonomy_switches_project ON autonomy_switches(project_id, id)",
)
DAY = 86400
DEFAULT_DAYS = 14
MAX_DAYS = 30
CLOCK_TOLERANCE_SECONDS = 300  # a smaller step back is an ordinary correction
SYSTEM = "system"  # the actor of an end nobody pressed

EndReason = Literal["switched_off", "expired", "owner_changed", "clock_changed"]

log = logging.getLogger(__name__)


class AutonomyStatus(Model):
    """``unsure`` counts as off: the server cannot tell now whether the date has passed. The
    ``switched_*`` fields and ``until`` are the last switching on's, also after its end."""

    state: Literal["off", "on", "unsure"]
    switched_by: str | None = None
    switched_at: float | None = None
    until: float | None = None
    ended_by: str | None = None  # None: it ended by itself
    ended_at: float | None = None
    end_reason: EndReason | None = None


class ProjectAutonomy:
    def __init__(self, db: Database, clock: Clock, access: Access, notifies: bool = False):
        self.db, self.clock, self.access = db, clock, access
        self.notifies = notifies  # whether any notification channel is set up, for the page
        self._latest = 0.0  # the latest synchronised time ``record_ends`` saw
        db.migrate(NAMESPACE, STEPS)

    # --- reading -------------------------------------------------------------------------------

    def is_on(self, project_id: str) -> bool:
        """Whether autonomy is on for the project now; no when in doubt."""
        try:
            return self.status(project_id).state == "on"
        except sqlite3.Error:
            log.exception("the autonomy switch cannot be read: it counts as off")
            return False

    def status(self, project_id: str) -> AutonomyStatus:
        last = self._last(project_id)
        if last is None:
            return AutonomyStatus(state="off")
        if last["action"] == "on":
            return self._open_status(last)
        begun = self.db.one(
            "SELECT * FROM autonomy_switches WHERE project_id = ? AND action = 'on'"
            " ORDER BY id DESC LIMIT 1",
            (project_id,),
        )
        by = None if last["actor"] == SYSTEM else last["actor"]
        return _ended(begun, last["reason"], last["at"], by)

    def _last(self, project_id: str) -> Any:
        return self.db.one(
            "SELECT * FROM autonomy_switches WHERE project_id = ? ORDER BY id DESC LIMIT 1",
            (project_id,),
        )

    def _open_status(self, row: Any) -> AutonomyStatus:
        now = self.clock.now()
        reason = self._over(row, now)
        if reason is not None:  # the next tick records it
            return _ended(row, reason, now, None)
        in_limits = row["at"] < row["until"] <= row["at"] + MAX_DAYS * DAY + 1
        return AutonomyStatus(
            state="on" if self.clock.synced and in_limits else "unsure", **_begun(row)
        )

    def _over(self, row: Any, now: float) -> EndReason | None:
        """Why the switching on in ``row`` no longer holds, if it does not."""
        if self.access.store.project_owner(row["project_id"]) != row["actor"]:
            return "owner_changed"
        if not self.clock.synced:
            return None  # nothing can be said about the time
        if now < max(row["at"], self._latest) - CLOCK_TOLERANCE_SECONDS:
            return "clock_changed"
        return "expired" if now >= row["until"] else None

    # --- writing -------------------------------------------------------------------------------

    def switch(self, project_id: str, actor: Actor, days: int | None) -> AutonomyStatus:
        """Switch on for ``days`` from now, or off (None). Only the project's owner; the caller
        has asked for the re-authentication. On again while on sets a new date."""
        require_operator(actor, self.clock.now())
        hidden = lambda: denials.unknown("project", project_id)  # noqa: E731
        self.access.require_project(actor, project_id, hidden)
        if days is not None and not 1 <= days <= MAX_DAYS:
            raise ValueError(f"days must be 1 to {MAX_DAYS}, not {days}")
        self.record_ends()  # first: an end that came by itself is not this person's
        now = self.clock.now()
        with self.db.transaction():
            last = self._last(project_id)
            if days is not None:
                self._add(project_id, "on", actor.id, now, until=now + days * DAY)
            elif last is not None and last["action"] == "on":
                self._add(project_id, "end", actor.id, now, reason="switched_off")
        return self.status(project_id)

    def record_ends(self) -> None:
        """Record the end of each switch that no longer holds, once; run on every tick."""
        now = self.clock.now()
        rows = self.db.query(
            "SELECT * FROM autonomy_switches WHERE action = 'on' AND id IN"
            " (SELECT MAX(id) FROM autonomy_switches GROUP BY project_id)"
        )
        over = [(row["project_id"], reason) for row in rows if (reason := self._over(row, now))]
        if over:
            with self.db.transaction():
                for project_id, reason in over:
                    self._add(project_id, "end", SYSTEM, now, reason=reason)
        if self.clock.synced:  # only now: until its ends are stored, a change stays visible
            went_back = now < self._latest - CLOCK_TOLERANCE_SECONDS
            self._latest = now if went_back else max(now, self._latest)

    def _add(
        self,
        project_id: str,
        action: str,
        actor: str,
        at: float,
        until: float | None = None,
        reason: str = "",
    ) -> None:
        self.db.execute(
            "INSERT INTO autonomy_switches(project_id, action, actor, at, until, reason)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (project_id, action, actor, at, until, reason),
        )


def _begun(row: Any) -> dict[str, Any]:
    return {"switched_by": row["actor"], "switched_at": row["at"], "until": row["until"]}


def _ended(begun: Any, reason: EndReason, at: float, by: str | None) -> AutonomyStatus:
    """The end by the date is at that date, whenever the server came to record it."""
    when = begun["until"] if reason == "expired" else at
    return AutonomyStatus(
        state="off", **_begun(begun), ended_by=by, ended_at=when, end_reason=reason
    )


def build_autonomy(
    settings: Settings, db: Database, clock: Clock, access: Access | None, notifies: bool
) -> ProjectAutonomy | None:
    """The switch, or None (and no table) where the deployment or the multi-user rules are off."""
    if access is None or not settings.autonomy_enabled:
        return None
    return ProjectAutonomy(db, clock, access, notifies)
