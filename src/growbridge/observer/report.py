"""Daily growth report: template-rendered numbers, optional model narrative (section 8.1)."""

import logging
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from growbridge.archive.db import Database
from growbridge.archive.models import ActionRecord, ActionState, Channel, Model
from growbridge.control.device import changed_nothing
from growbridge.observer.metrics import DailyMetrics

NAMESPACE = "observer_reports"
STEPS = (
    "CREATE TABLE observer_reports("
    "project_id TEXT NOT NULL, report_date TEXT NOT NULL, text TEXT NOT NULL, "
    "PRIMARY KEY(project_id, report_date))",
    "CREATE TABLE observer_report_scopes("
    "project_id TEXT NOT NULL, report_date TEXT NOT NULL,"
    " scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL,"
    " PRIMARY KEY(project_id, report_date, scope_kind, scope_id))",
    "CREATE TABLE observer_device_reports("
    "project_id TEXT NOT NULL, device_id TEXT NOT NULL, report_date TEXT NOT NULL,"
    " text TEXT NOT NULL, PRIMARY KEY(project_id, device_id, report_date))",
)
log = logging.getLogger(__name__)
GAP_LIST_LIMIT = 5
FROZEN_LIST_LIMIT = GAP_LIST_LIMIT
MAX_CATCH_UP_DAYS = 7


class ReportContext(Model):
    project_id: str
    project_name: str
    device_id: str | None = None
    protective_actions: tuple[str, ...] = ()
    manual_interventions: tuple[str, ...] = ()
    frozen_readings: tuple[str, ...] = ()
    observations: tuple[str, ...] = ()  # manual crop observations until cameras exist
    todos: tuple[str, ...] = ()
    treatment_deviation: float | None = None  # fraction of time the actual treatment deviated
    recurring: tuple[str, ...] = ()  # problems that recur at about the same hour (episodes.py)
    stale_evidence: tuple[str, ...] = ()  # cited evidence that no longer stands


def _clock(seconds: float) -> str:
    return f"{int(seconds) // 3600:02d}:{int(seconds) % 3600 // 60:02d}"


def _section(title: str, items: tuple[str, ...]) -> list[str]:
    return [f"{title}:"] + [f"- {item}" for item in items] if items else [f"{title}: none"]


def frozen_line(period: Mapping[str, Any], zone: str, day_start: float, day_end: float) -> str:
    """One report line for a frozen period; a time outside the report day also shows its date.
    A time that cannot be formatted reads "unknown time" for that item only."""
    tz = ZoneInfo(zone)

    def clock(at: float) -> str:
        try:
            moment = datetime.fromtimestamp(at, tz)
        except (OverflowError, OSError, ValueError):
            log.warning(
                "frozen period %s has an unusable timestamp %r", period.get("period_id"), at
            )
            return "unknown time"
        return f"{moment:%H:%M}" if day_start <= at < day_end else f"{moment:%Y-%m-%d %H:%M}"

    line = f"{period['sensor']} stuck at {period['value']:g} from {clock(period['first_at'])}"
    if period["last_at"] is None:
        return line + " (still frozen)"
    line += f" to {clock(period['last_at'])}"
    reason = period.get("close_reason")
    if reason is None:
        return line + " (close reason unrecorded)"  # closed before the reason was kept
    if reason != "value_changed":
        line += " (no longer checked)"  # it ended because the check stopped, not the probe
    return line


def frozen_lines(
    periods: Sequence[Mapping[str, Any]], zone: str, day_start: float, day_end: float
) -> tuple[str, ...]:
    """Report lines for the frozen periods: still-open ones first, then by start. Past
    ``FROZEN_LIST_LIMIT`` a last line names the sensors of the periods left out."""
    ordered = sorted(periods, key=lambda p: (p["last_at"] is not None, p["first_at"]))
    lines = [frozen_line(p, zone, day_start, day_end) for p in ordered[:FROZEN_LIST_LIMIT]]
    dropped = ordered[FROZEN_LIST_LIMIT:]
    if dropped:
        names = ", ".join(dict.fromkeys(p["sensor"] for p in dropped))
        lines.append(f"and {len(dropped)} more ({names})")
    return tuple(lines)


def protection_lines(actions: Sequence[ActionRecord], zone: str) -> tuple[str, ...]:
    """The protection writes, each by the last state archived for it; only a confirmed one reads
    as if the level was set. Writes of one rule on one channel that follow each other with the
    same level and ending share a line with their count and the local time of the first and the
    last. ``actions`` is in archive order, which decides the order, never the clock. A request id
    can be used again after a restore, so ``created_at`` is part of what names a write."""
    protective = (a for a in actions if a.trigger.startswith("protect:"))
    latest = {(a.request_id, a.created_at): a for a in protective}
    groups: list[tuple[str, list[ActionRecord]]] = []
    current: dict[tuple[str, Channel], tuple[str, list[ActionRecord]]] = {}
    for action in latest.values():
        text = f"{action.trigger}: {action.channel.value} -> {action.planned_level}"
        text += _unproven(action)
        source = (action.trigger, action.channel)
        if source in current and current[source][0] == text:
            current[source][1].append(action)
            continue
        current[source] = (text, [action])
        groups.append(current[source])
    return tuple(_protection_line(text, writes, ZoneInfo(zone)) for text, writes in groups)


def _protection_line(text: str, writes: Sequence[ActionRecord], tz: ZoneInfo) -> str:
    if len(writes) == 1:
        return text
    first, last = (datetime.fromtimestamp(w.created_at, tz) for w in (writes[0], writes[-1]))
    return f"{text}, {len(writes)} writes, first at {first:%H:%M}, last at {last:%H:%M}"


def _unproven(action: ActionRecord) -> str:
    """What a protection line adds when the write's own read-back did not show the level."""
    if action.state is ActionState.CONFIRMED:
        return ""
    if action.error_code == "settled_applied":  # unknown at first, then seen on the device
        return " (confirmed later)"
    # a write last archived as pending may have gone out: its later states can be missing
    if action.state is not ActionState.PENDING and changed_nothing(
        action.state, action.error, action.error_code
    ):
        return " (not set)"
    return " (not confirmed)"


def _environment(metrics: DailyMetrics) -> list[str]:
    lines = ["Environment (time-weighted):"]
    for key, mean in sorted(metrics.means.items()):
        outside = metrics.out_of_range_seconds.get(key)
        suffix = f", out of range {outside / 60:.1f} min" if outside is not None else ""
        lines.append(f"- {key}: mean {mean:.2f}{suffix}")
    if metrics.dli is not None:
        share = f"{metrics.dli_coverage * 100:.1f}%"
        partial = (
            f" (partial sum: PPFD measured for {share} of the day, the rest is not counted)"
            if share != "100.0%"
            else ""
        )
        lines.append(f"- DLI: {metrics.dli:.2f} mol/m2/d{partial}")
    return lines


def _coverage(metrics: DailyMetrics) -> list[str]:
    lines = [f"Data coverage: {metrics.coverage * 100:.1f}%"]
    for gap in metrics.gaps[:GAP_LIST_LIMIT]:
        lines.append(f"- gap {_clock(gap.start_offset)}-{_clock(gap.end_offset)}")
    if len(metrics.gaps) > GAP_LIST_LIMIT:
        lines.append(f"- and {len(metrics.gaps) - GAP_LIST_LIMIT} more gaps")
    return lines


def render_daily_report(
    metrics: DailyMetrics, context: ReportContext, narrative: str | None = None
) -> str:
    """Every figure comes from ``metrics``; the narrative is appended verbatim and labelled."""
    deviation = context.treatment_deviation
    lines = [f"Daily report {metrics.date} - {context.project_name}"]
    if context.device_id:
        lines.append(f"Device: {context.device_id}")
    lines.append("")
    lines += _environment(metrics) + [""] + _coverage(metrics) + [""]
    if deviation is not None:
        lines += [f"Treatment deviation: {deviation * 100:.1f}%", ""]
    lines += _section("Protective actions", context.protective_actions) + [""]
    lines += _section("Manual interventions", context.manual_interventions) + [""]
    lines += _section("Frozen readings", context.frozen_readings) + [""]
    lines += _section("Crop observations", context.observations) + [""]
    if context.recurring:
        lines += _section("Recurring", context.recurring) + [""]
    if context.stale_evidence:
        lines += _section("Evidence no longer valid", context.stale_evidence) + [""]
    lines += _section("To do", context.todos)
    if narrative:
        lines += ["", "Narrative (model-written, no new figures):", narrative]
    return "\n".join(lines)


def reports_due(
    now: float,
    report_time: str,
    timezone: str,
    last_date: str | None,
    max_days: int = MAX_CATCH_UP_DAYS,
) -> tuple[str, ...]:
    """Every local date still to report, oldest first, up to yesterday and once ``report_time``
    has passed. After downtime the missed days follow ``last_date``; at most the ``max_days``
    most recent ones are returned. Without history only yesterday is due."""
    local = datetime.fromtimestamp(now, ZoneInfo(timezone))
    hours, minutes = (int(part) for part in report_time.split(":"))
    if (local.hour, local.minute) < (hours, minutes):
        return ()
    yesterday = local.date() - timedelta(days=1)
    first = date.fromisoformat(last_date) + timedelta(days=1) if last_date else yesterday
    first = max(first, yesterday - timedelta(days=max_days - 1))
    count = (yesterday - first).days + 1
    return tuple((first + timedelta(days=i)).isoformat() for i in range(max(count, 0)))


def report_due(now: float, report_time: str, timezone: str, last_date: str | None) -> str | None:
    """The oldest local date still to report, or ``None`` (see ``reports_due``)."""
    days = reports_due(now, report_time, timezone, last_date)
    return days[0] if days else None


class ReportStore:
    def __init__(self, db: Database):
        self.db = db
        db.migrate(NAMESPACE, STEPS)

    def save(
        self,
        project_id: str,
        report_date: str,
        text: str,
        scope: tuple[str, str] | None = None,
    ) -> bool:
        """Idempotent per project and date (and per device when ``scope=('device', id)``)."""
        if scope is not None and scope[0] == "device":
            device_id = scope[1]
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO observer_device_reports"
                "(project_id, device_id, report_date, text) VALUES (?, ?, ?, ?)",
                (project_id, device_id, report_date, text),
            )
            if cursor.rowcount == 1:
                self.db.execute(
                    "INSERT OR IGNORE INTO observer_reports(project_id, report_date, text) "
                    "VALUES (?, ?, ?)",
                    (project_id, report_date, text),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO observer_report_scopes"
                    "(project_id, report_date, scope_kind, scope_id) VALUES (?, ?, ?, ?)",
                    (project_id, report_date, scope[0], scope[1]),
                )
            return cursor.rowcount == 1
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO observer_reports(project_id, report_date, text) "
            "VALUES (?, ?, ?)",
            (project_id, report_date, text),
        )
        if cursor.rowcount == 1 and scope is not None:
            self.db.execute(
                "INSERT OR IGNORE INTO observer_report_scopes"
                "(project_id, report_date, scope_kind, scope_id) VALUES (?, ?, ?, ?)",
                (project_id, report_date, scope[0], scope[1]),
            )
        return cursor.rowcount == 1

    def get(self, project_id: str, report_date: str, device_id: str | None = None) -> str | None:
        if device_id is not None:
            row = self.db.one(
                "SELECT text FROM observer_device_reports"
                " WHERE project_id = ? AND device_id = ? AND report_date = ?",
                (project_id, device_id, report_date),
            )
            if row is not None:
                return row["text"]
            return None
        row = self.db.one(
            "SELECT text FROM observer_reports WHERE project_id = ? AND report_date = ?",
            (project_id, report_date),
        )
        return row["text"] if row else None

    def last_date(self, project_id: str, device_id: str | None = None) -> str | None:
        """Latest saved report date for ``project_id`` (optionally scoped to ``device_id``)."""
        if device_id is not None:
            row = self.db.one(
                "SELECT MAX(report_date) AS latest FROM observer_device_reports"
                " WHERE project_id = ? AND device_id = ?",
                (project_id, device_id),
            )
            return row["latest"] if row else None
        row = self.db.one(
            "SELECT MAX(report_date) AS latest FROM observer_reports WHERE project_id = ?",
            (project_id,),
        )
        return row["latest"] if row else None

    def scope_of(
        self, project_id: str, report_date: str, device_id: str | None = None
    ) -> tuple[str, str] | None:
        """The recorded attribution scope (e.g. ``('device', device_id)``) of a saved report."""
        if device_id is not None:
            row = self.db.one(
                "SELECT 1 FROM observer_device_reports"
                " WHERE project_id = ? AND device_id = ? AND report_date = ?",
                (project_id, device_id, report_date),
            )
            return None if row is None else ("device", device_id)
        row = self.db.one(
            "SELECT scope_kind, scope_id FROM observer_report_scopes"
            " WHERE project_id = ? AND report_date = ? ORDER BY rowid LIMIT 1",
            (project_id, report_date),
        )
        return None if row is None else (str(row["scope_kind"]), str(row["scope_id"]))
