"""The autonomy switch of a project (design 2026-12-24, 5.1).

A project's owner allows the model roles, for some days, to fill gaps in the research design
themselves. Nothing in this module changes a protocol, a stage or a device, and no model tool uses
the switch yet. A model run keeps the tool list it started with, and the switch may end while it
runs, so a tool in the list is no permission: each change calls
``WorkflowService.require_autonomy`` inside the transaction that stores it, with no await between.

The table is only ever appended to: a row for each switching on (who, when, until when) and one
for its end (when, by whom or why). The state is the last row's.

The answer is no when in doubt: the record cannot be read, the project has changed hands since the
switching on, or the account that switched it on is disabled (it could no longer switch it off,
and nobody else may). A restored backup can lack the end of a switch, so each switching on keeps
the control service's recovery number, which is raised after a restore, and holds only while that
number is the same.

The times are the server's. A clock set back must neither lengthen the switch nor bring an ended
one back, so the runtime's tick records each end (``record_ends``), and a clock that goes back by
more than ``CLOCK_TOLERANCE_SECONDS`` ends every switch. After a smaller step back, a date that
any read or tick has seen pass stays passed. Only a change made while the server is stopped can
pass unseen, as long as the clock does not go back to before the switching on. An unsynchronised
clock (``Clock.synced`` false) also means no, but nothing sets that in a deployment yet: DiAGRI
does not check the host's synchronisation, so today only a clock set back is noticed.
"""

import logging
import sqlite3
from collections.abc import Callable
from typing import Any, Literal

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.models import DEFAULT_SIM_AUTHORITY_LEVEL, AuthorityLevel, Model
from growbridge.config import Settings
from growbridge.control.agent_authority import parse_authority_level
from growbridge.ports import Actor
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.permissions import require_operator
from growbridge.workflow.service import WorkflowService

NAMESPACE = "autonomy_switches"
STEPS = (
    "CREATE TABLE autonomy_switches(id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " project_id TEXT NOT NULL, action TEXT NOT NULL CHECK (action IN ('on', 'end')),"
    " actor TEXT NOT NULL, at REAL NOT NULL, until REAL, reason TEXT NOT NULL DEFAULT '',"
    # the project's last change of owner then (wf_project_owner_events.id, 0 for none)
    " owner_event INTEGER NOT NULL DEFAULT 0,"
    " CHECK (action = 'end' OR until IS NOT NULL))",
    "CREATE INDEX autonomy_switches_project ON autonomy_switches(project_id, id)",
    # the recovery number of a switching on; one without it counts as off
    "ALTER TABLE autonomy_switches ADD COLUMN recovery_number INTEGER",
    # simulated-chamber setpoint authority level (append-only; L3 is never permitted)
    "CREATE TABLE autonomy_sim_levels(id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " project_id TEXT NOT NULL, level TEXT NOT NULL CHECK (level IN ('L0', 'L1', 'L2')),"
    " actor TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE INDEX autonomy_sim_levels_project ON autonomy_sim_levels(project_id, id)",
)
DAY = 86400
DEFAULT_DAYS = 14
MAX_DAYS = 30
CLOCK_TOLERANCE_SECONDS = 300  # a smaller step back is an ordinary correction
SYSTEM = "system"  # the actor of an end nobody pressed

EndReason = Literal[
    "switched_off",
    "expired",
    "owner_changed",
    "account_disabled",
    "clock_changed",
    "recovery_changed",
]
UNREADABLE = (ValueError, TypeError, LookupError)  # what a row of another version raises here

log = logging.getLogger(__name__)


class AutonomyStatus(Model):
    """``unsure`` counts as off: the server cannot trust its clock, or cannot read the record or
    the recovery number, now. The ``switched_*`` fields and ``until`` are the last switching on's,
    also after its end."""

    state: Literal["off", "on", "unsure"]
    switched_by: str | None = None
    switched_at: float | None = None
    until: float | None = None
    ended_by: str | None = None  # None: it ended by itself
    ended_at: float | None = None
    end_reason: EndReason | None = None


class ProjectAutonomy:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        access: Access,
        active: Callable[[str], bool],
        recovery: Callable[[], int],
        notifies: bool = False,
    ):
        self.db, self.clock, self.access = db, clock, access
        self.active = active  # whether an operator's account is active (``Operators.active``)
        self.recovery = recovery  # ``ControlPort.recovery_number``
        self.notifies = notifies  # whether any notification channel is set up, for the page
        self._latest = 0.0  # the latest synchronised time seen
        self._warned: set[str] = set()  # projects whose unreadable row has been logged
        self._number_failed = False  # whether the unreadable recovery number has been logged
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
        try:
            return self._status(project_id)
        except UNREADABLE:
            self._warn_unreadable(project_id)
            return AutonomyStatus(state="unsure")

    def _warn_unreadable(self, project_id: str) -> None:
        """Once for each project: every tick and every page reads the row again."""
        if project_id in self._warned:
            return
        self._warned.add(project_id)
        log.warning("the autonomy switch of project %s is unreadable: it counts as off", project_id)

    def _status(self, project_id: str) -> AutonomyStatus:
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
        now, number = self.clock.now(), self._number()
        self._see(now)
        reason = self._over(row, now, number)
        if reason is not None:  # the next tick records it
            return _ended(row, reason, now, None)
        in_limits = row["at"] < row["until"] <= row["at"] + MAX_DAYS * DAY + 1
        sure = self.clock.synced and number is not None and in_limits
        return AutonomyStatus(state="on" if sure else "unsure", **_begun(row))

    def _number(self) -> int | None:
        """The recovery number now, or None while it cannot be read."""
        try:
            number = self.recovery()
        except (sqlite3.Error, *UNREADABLE):
            if not self._number_failed:  # once: this runs on every tick
                log.exception("the recovery number cannot be read: every autonomy switch is off")
            self._number_failed = True
            return None
        self._number_failed = False
        return number

    def _see(self, now: float) -> None:
        if self.clock.synced:
            self._latest = max(now, self._latest)

    def _over(self, row: Any, now: float, number: int | None) -> EndReason | None:
        """Why the switching on in ``row`` no longer holds, if it does not. ``number`` is the
        recovery number, None while it is unknown."""
        project_id = row["project_id"]
        changed = self._owner_event(project_id) != row["owner_event"]  # also there and back
        if changed or self.access.store.project_owner(project_id) != row["actor"]:
            return "owner_changed"
        if not self.active(row["actor"]):
            return "account_disabled"
        if number is not None and row["recovery_number"] != number:
            return "recovery_changed"
        if not self.clock.synced:
            return None  # nothing can be said about the time
        if now < max(row["at"], self._latest) - CLOCK_TOLERANCE_SECONDS:
            return "clock_changed"
        return "expired" if max(now, self._latest) >= row["until"] else None

    def _owner_event(self, project_id: str) -> int:
        events = self.access.store.owner_events(project_id)  # newest first
        return events[0]["id"] if events else 0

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
            if days is not None:  # an unreadable recovery number raises here: nothing is stored
                until, number = now + days * DAY, self.recovery()
                self._add(project_id, "on", actor.id, now, until=until, number=number)
            elif last is not None and last["action"] == "on":
                self._add(project_id, "end", actor.id, now, reason="switched_off")
        return self.status(project_id)

    def record_ends(self) -> None:
        """Record the end of each switch that no longer holds, once; run on every tick."""
        now, number = self.clock.now(), self._number()
        went_back = now < self._latest - CLOCK_TOLERANCE_SECONDS
        self._see(now)  # first: a date that has passed stays passed if its end cannot be stored
        rows = self.db.query(
            "SELECT * FROM autonomy_switches WHERE action = 'on' AND id IN"
            " (SELECT MAX(id) FROM autonomy_switches GROUP BY project_id)"
        )
        over = []
        for row in rows:
            try:
                reason = self._over(row, now, number)
            except UNREADABLE:  # counts as off already, and must not hold up the others
                self._warn_unreadable(row["project_id"])
                continue
            if reason is not None:
                over.append((row["project_id"], reason))
        if over:
            with self.db.transaction():
                for project_id, reason in over:
                    self._add(project_id, "end", SYSTEM, now, reason=reason)
        if self.clock.synced and went_back:
            self._latest = now  # only now: until its ends are stored, a change stays visible

    def _add(
        self,
        project_id: str,
        action: str,
        actor: str,
        at: float,
        until: float | None = None,
        reason: str = "",
        number: int | None = None,
    ) -> None:
        event = self._owner_event(project_id)
        self.db.execute(
            "INSERT INTO autonomy_switches(project_id, action, actor, at, until, reason,"
            " owner_event, recovery_number) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, action, actor, at, until, reason, event, number),
        )

    # --- simulated-chamber authority level (D-sim-ai-setpoint-autonomy) ------------------------

    def configured_sim_level(self, project_id: str) -> AuthorityLevel:
        """The project's configured simulated-chamber level (defaults to L2 per decision)."""
        try:
            row = self.db.one(
                "SELECT level FROM autonomy_sim_levels WHERE project_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (project_id,),
            )
            if row is None:
                return DEFAULT_SIM_AUTHORITY_LEVEL
            return AuthorityLevel(str(row["level"]))
        except (sqlite3.Error, *UNREADABLE):
            return AuthorityLevel.L0

    def sim_level(self, project_id: str) -> AuthorityLevel:
        """Effective simulated-chamber authority level now.

        Autonomy switch being ON is a necessary condition (D-sim-ai-setpoint-autonomy rule 9):
        when the switch is off or unsure, effective level is always L0.
        """
        if not self.is_on(project_id):
            return AuthorityLevel.L0
        return self.configured_sim_level(project_id)

    def set_sim_level(
        self, project_id: str, actor: Actor, level: AuthorityLevel | str
    ) -> AuthorityLevel:
        """Set a project's simulated-chamber authority level (L0/L1/L2 only; L3 is forbidden).

        Only the project's signed-in owner may change it. Appends to ``autonomy_sim_levels``.
        """
        require_operator(actor, self.clock.now())
        hidden = lambda: denials.unknown("project", project_id)  # noqa: E731
        self.access.require_project(actor, project_id, hidden)
        parsed = parse_authority_level(level)
        now = self.clock.now()
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO autonomy_sim_levels(project_id, level, actor, at) VALUES (?, ?, ?, ?)",
                (project_id, parsed.value, actor.id, now),
            )
        return parsed


def _begun(row: Any) -> dict[str, Any]:
    return {"switched_by": row["actor"], "switched_at": row["at"], "until": row["until"]}


def _ended(begun: Any, reason: EndReason, at: float, by: str | None) -> AutonomyStatus:
    """The end by the date is at that date, whenever the server came to record it."""
    when = begun["until"] if reason == "expired" else at
    return AutonomyStatus(
        state="off", **_begun(begun), ended_by=by, ended_at=when, end_reason=reason
    )


def build_autonomy(
    settings: Settings, flow: WorkflowService, active: Callable[[str], bool], notifies: bool
) -> ProjectAutonomy | None:
    """The switch, or None (and no table) where the deployment or the multi-user rules are off."""
    if flow.access is None or not settings.autonomy_enabled:
        return None
    number = flow.control.recovery_number
    return ProjectAutonomy(flow.db, flow.clock, flow.access, active, number, notifies)
