"""The daily report as a background job of the tick.

The samples of the day and of the week before it take about a second to read, so a thread reads
them, and the tick, with the protection rules and the pump's timing, goes on meanwhile. Everything
else is quick and read on the event loop afterwards; each report is then saved together with its
notifications, with no ``await`` in between. Nothing here writes to a device.
"""

import asyncio
import logging
import threading
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from growbridge.archive.snapshot import Stopped, in_thread, until_stopped
from growbridge.archive.store import Archive
from growbridge.observer import episodes
from growbridge.observer.metrics import DailyMetrics, compute_daily_metrics, day_bounds
from growbridge.observer.report import (
    ReportContext,
    frozen_lines,
    protection_lines,
    render_daily_report,
    reports_due,
)
from growbridge.planning.evidence_validity import report_stale_evidence
from growbridge.ports import StageRuntime

RETRY_SECONDS = 300.0  # how long a failed report waits before the tick may start it again
log = logging.getLogger(__name__)


async def daily_report(runtime: Any) -> None:
    """Make every report that is due, oldest first. The stage and the days are those of the start,
    also when the stage ends meanwhile: it ran the device on the days reported. A failure keeps
    the reports already made and is tried again after ``RETRY_SECONDS``."""
    try:
        await _make_due_reports(runtime)
    except (Exception, asyncio.CancelledError):  # the job's time limit cancels it
        runtime.background.hold("report", RETRY_SECONDS)
        raise


async def _make_due_reports(runtime: Any) -> None:
    if hasattr(runtime.workflow, "active_stages"):
        stages = runtime.workflow.active_stages()
    else:
        one = runtime.workflow.active_stage()
        stages = () if one is None else (one,)
    if not stages:
        return
    multi = bool(getattr(runtime, "is_multi_device", False))
    had_failure = False
    for stage in stages:
        device_id = stage.run_sheet.device_id
        try:
            await _make_stage_reports(runtime, stage, multi=multi)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if not multi:
                raise
            log.exception(
                "daily report failed for stage %s on device %s", stage.stage_id, device_id
            )
            runtime.alert(
                "tick_step",
                "report",
                f"report ({device_id}): {type(error).__name__}: {error}",
                scope=("device", device_id),
                code="tick_step",
                params={"step": "report"},
            )
            had_failure = True
        else:
            if multi:
                runtime.resolve_alert("tick_step", "report", ("device", device_id))
    if had_failure:
        runtime.background.hold("report", RETRY_SECONDS)


async def _make_stage_reports(runtime: Any, stage: StageRuntime, *, multi: bool = False) -> None:
    settings = runtime.settings
    device_id = stage.run_sheet.device_id
    if multi and hasattr(runtime.reports, "last_date"):
        last = runtime.reports.last_date(stage.project_id, device_id=device_id)
    else:
        row = runtime.reports.db.one(
            "SELECT MAX(report_date) AS latest FROM observer_reports WHERE project_id = ?",
            (stage.project_id,),
        )
        last = row["latest"] if row else None
    now = runtime.clock.now()
    scope = ("device", device_id)
    for target in reports_due(now, settings.report_time, settings.report_timezone, last):
        text = await report_text(runtime, stage, date.fromisoformat(target))
        _save(runtime, stage.project_id, target, text, scope=scope, multi=multi)


def _save(
    runtime: Any,
    project_id: str,
    target: str,
    text: str,
    scope: tuple[str, str] | None = None,
    *,
    multi: bool = False,
) -> None:
    """The report and its notifications, all or nothing (both live in the observer database)."""
    with runtime.reports.db.transaction():
        if not runtime.reports.save(project_id, target, text, scope=scope):
            return
        if multi and scope is not None and scope[0] == "device":
            event = f"report:{project_id}:{scope[1]}:{target}"
        else:
            event = f"report:{project_id}:{target}"
        for channel in runtime.observer.notify_channels:
            runtime.outbox.queue_notification(event, channel, text)


async def report_text(runtime: Any, stage: StageRuntime, day: date) -> str:
    """The report of ``day``: its samples are read in a thread, the rest at once afterwards."""
    zone = runtime.settings.report_timezone
    start, end = day_bounds(day, zone)
    windows = _gap_windows(runtime, stage, end)
    metrics, gaps = await in_thread(
        lambda stop: _read_samples(runtime.archive, stage, day, zone, windows, stop)
    )
    # every state of a request keeps its created_at: a write is on the day it was requested
    actions = runtime.archive.actions_between(stage.experiment_id, start, end)
    protective = protection_lines(actions, zone)
    interventions = tuple(
        f"{item['kind']} ({item['operator'] or 'system'}) at "
        f"{datetime.fromtimestamp(item['at'], ZoneInfo(zone)):%H:%M}"
        for item in runtime.workflow.interventions(stage.experiment_id)
        if start <= item["at"] < end
    )
    multi = bool(getattr(runtime, "is_multi_device", False))
    device_id = stage.run_sheet.device_id
    frozen_rows = (
        runtime.archive.frozen_periods(start, end, device_id=device_id)
        if multi
        else runtime.archive.frozen_periods(start, end)
    )
    frozen = frozen_lines(frozen_rows, zone, start, end)
    row = runtime.workflow.db.one("SELECT name FROM wf_projects WHERE id = ?", (stage.project_id,))
    recurring = (
        ()
        if gaps is None
        else episodes.report_recurring(
            runtime, stage, end, zone, gaps=gaps, device_id=device_id if multi else None
        )
    )
    context = ReportContext(
        project_id=stage.project_id,
        project_name=row["name"] if row else stage.project_id,
        device_id=device_id if multi else None,
        protective_actions=protective,
        manual_interventions=interventions,
        frozen_readings=frozen,
        recurring=recurring,
        stale_evidence=report_stale_evidence(runtime, stage),
    )
    return render_daily_report(metrics, context)


def _gap_windows(
    runtime: Any, stage: StageRuntime, end: float
) -> tuple[episodes.GapWindow, ...] | None:
    """Where to look for the week's data gaps; None, logged, when that cannot be told."""
    try:
        store = runtime.workflow.store
        multi = bool(getattr(runtime, "is_multi_device", False))
        device_id = stage.run_sheet.device_id if multi else None
        windows = episodes.stage_windows(store, stage.project_id, end, device_id=device_id)
        since = end - episodes.EPISODE_DAYS * episodes.DAY
        return episodes.gap_windows(store, windows, since, end)
    except Exception:
        log.exception("the recurring section of the daily report could not be built")
        return None


def _read_samples(
    archive: Archive,
    stage: StageRuntime,
    day: date,
    zone: str,
    windows: tuple[episodes.GapWindow, ...] | None,
    stop: threading.Event,
) -> tuple[DailyMetrics, tuple[episodes.Episode, ...] | None]:
    """The day's figures and the week's data gaps, as the archive is at one moment. Gaps that
    cannot be read are None: the report then only lacks its recurring section."""
    start, end = day_bounds(day, zone)
    gap = stage.run_sheet.sampling.max_gap_seconds
    with archive.at_one_time() as view:
        # from one gap earlier: the last reading before midnight still holds when the day begins
        rows = view.iter_samples(stage.experiment_id, start - gap, end)
        metrics = compute_daily_metrics(list(until_stopped(rows, stop)), day, zone, gap, {})
        if windows is None:
            return metrics, None
        try:
            return metrics, episodes.gaps_in(view, windows, stop)
        except Stopped:
            raise
        except Exception:
            log.exception("the recurring section of the daily report could not be built")
            return metrics, None
