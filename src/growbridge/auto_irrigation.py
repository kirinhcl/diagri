"""A planned irrigation marked automatic runs at its time, when both switches are on.

The runtime's auto step (``runtime_auto.auto_step``) calls ``AutoIrrigation.step`` every tick. It
follows the automatic occurrences of the active stage (irrigation tasks with ``seconds`` and
``automatic``) from their due time to the end of their on-time window, ``ON_TIME_SECONDS`` after
it (``make_up_allowed`` does not extend it):

- An occurrence with a task record is left alone: the system ran it, a person recorded it (done
  by hand, or skipped), or the system has said that it did not run.
- While its window is open, every tick looks at what costs nothing: the local switch
  (``settings.auto_irrigation``), the stage running, device control on, the link, fresh readings,
  no pump interlock. While they hold, at most every ``AUTO_CHECK_SECONDS`` it reads the device
  state and then runs each open occurrence, oldest first, through ``run_planned_irrigation``, so
  every check of a person's "start watering" applies in the control service: the pump time
  limit, the cooldown, the interlock, the edge guard. The run is awaited in the tick (it lasts at
  most ``max_pump_seconds``): a stopped runtime cancels it, the control service still switches
  the pump off, and the pump watchdog sees ``irrigating()`` all along.
- What does not hold is the occurrence's condition that failed last (``CONDITIONS``). A refused
  run is tried again at the next check; a cooldown refusal (another run still running, or too
  soon after the last) is only a wait.
- When the window has passed without a run, the system writes a ``not_run`` task record naming
  that condition, then raises ``auto_irrigation_missed`` (critical, scoped to the stage, keyed by
  the occurrence). Both happen once: the record makes the occurrence handled, across restarts
  too. The alert closes when a later record replaces the ``not_run`` one (a person made the
  watering up), and the observer closes it once the stage is no longer the active one.
- An attempt that may have reached the device is the occurrence's run, and is recorded (done or
  partial) whenever it is found, after the window too: its request ids are derived from the
  occurrence, so a restart never waters twice and never says that a run that happened did not.

An occurrence whose window passed while this process did not follow it (the service was not
running) gets no system record: it stays "missed", like any task nobody recorded.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from growbridge.archive.clock import Clock
from growbridge.archive.models import TaskRecord
from growbridge.archive.store import Archive
from growbridge.config import Settings
from growbridge.executor.freshness import AUTO_CHECK_SECONDS, readings_fresh
from growbridge.irrigation_run import add_record, earlier_run, record_run, run_planned_irrigation
from growbridge.observer.alerts import AlertHook, Scope
from growbridge.planning import manual_tasks
from growbridge.planning.manual_tasks import ON_TIME_SECONDS, Occurrence
from growbridge.ports import ControlPort, Denied, StageRuntime
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState

log = logging.getLogger(__name__)

AUTO_OPERATOR = "system:auto-irrigation"  # the operator of its runs and its task records
MISSED = "auto_irrigation_missed"
CONDITIONS = (  # the not_run_reason values (tasks.notRun.<name> in the console)
    "auto_irrigation_disabled",  # the local switch for automatic irrigation is off
    "stage_not_running",  # the stage was paused, taken over or in its recovery check
    "controls_disabled",  # the local switch for device control is off
    "link_down",  # the link to the device was down
    "readings_stale",  # no fresh reading arrived from the device
    "interlocked",  # the pump interlock was set: an earlier pump-off was not confirmed
    "device_unreadable",  # the device state could not be read
    "edge_guard_unavailable",  # the edge could not pre-store the pump-off
    "irrigation_running",  # another pump run was still running
    "irrigation_too_soon",  # the pump cooldown after the last run had not passed
    "not_sent",  # an attempt certainly changed nothing on the device (not sent, rejected)
    "attempts_exhausted",  # every attempt of the occurrence changed nothing on the device
    "run_refused",  # another refusal of the run (its code and text are in the log)
    "run_failed",  # the run raised an error (in the log, and in the tick's alert)
)
_BY_REASON = {  # a refusal's reason, then its code, names the condition
    "irrigation_running": "irrigation_running",
    "irrigation_too_soon": "irrigation_too_soon",
    "irrigation_attempts_exhausted": "attempts_exhausted",
    "state_unreadable": "device_unreadable",
}
_BY_CODE = {
    "controls_disabled": "controls_disabled",
    "not_connected": "link_down",
    "stale": "readings_stale",
    "interlock": "interlocked",
    "edge_guard": "edge_guard_unavailable",
}
TIME_FORMAT = "%Y-%m-%d %H:%M"  # the due time in an alert's English text, in the sheet's zone

Key = tuple[str, int]  # manual_tasks.key: (task id, due time rounded)


@dataclass
class _Open:
    """An occurrence whose on-time window this process has seen open."""

    failing: str | None = None  # the condition that failed last; None while none has


class AutoIrrigation:
    def __init__(
        self,
        workflow: WorkflowService,
        control: ControlPort,
        archive: Archive,
        clock: Clock,
        alert: AlertHook,
        settings: Settings,
        resolve: Callable[[str, str, Scope | None], bool],
    ):
        self._workflow = workflow
        self._control = control
        self._archive = archive
        self._clock = clock
        self._alert = alert
        self._settings = settings
        self._resolve = resolve
        self._stage_id: str | None = None
        self._open: dict[Key, _Open] = {}
        self._handled: set[Key] = set()  # has a record (records are never removed)
        self._looked: set[Key] = set()  # its window passed with no record, and was dealt with
        self._alerted: set[Key] = set()  # its auto_irrigation_missed alert is open
        self._checked: float | None = None  # the device was last read here (monotonic)
        self._reviewed: float | None = None  # open alerts were last compared with the records

    async def step(self) -> None:
        stage = self._workflow.active_stage()
        if stage is None or stage.started_at is None or stage.window_end() is None:
            return
        if stage.stage_id != self._stage_id:
            self._follow(stage)
        now, mono = self._clock.now(), self._clock.monotonic()
        due = self._due(stage, now)
        review = bool(self._alerted) and _passed(self._reviewed, mono)
        if not due and not review:
            return
        latest = self._latest(stage)
        if review:
            self._reviewed = mono
            self._close_made_up(stage, latest)
        waiting = []
        for item in due:
            key = manual_tasks.key(item.task_id, item.due_at)
            if key in latest:  # ran, recorded by a person, or already said not run
                self._handled.add(key)
                self._open.pop(key, None)
            elif now > item.due_at + ON_TIME_SECONDS:
                self._settle(stage, item, key)
            elif key in self._open or not self._recovered(stage, item, key):
                self._open.setdefault(key, _Open())
                waiting.append(item)
        if waiting:
            await self._try(stage, waiting, mono)

    # --- which occurrences ---------------------------------------------------------------------

    def _follow(self, stage: StageRuntime) -> None:
        """A stage this process has not followed (a new stage, or the first step): nothing of the
        last one carries over; its open missed alerts are those its system not_run records say."""
        self._stage_id = stage.stage_id
        self._open, self._handled, self._looked = {}, set(), set()
        self._alerted = {
            key
            for key, record in self._latest(stage).items()
            if record.outcome == "not_run" and record.operator == AUTO_OPERATOR
        }

    def _due(self, stage: StageRuntime, now: float) -> list[Occurrence]:
        """The automatic occurrences due by now that may still need this step, oldest first."""
        start, end = stage.started_at or 0.0, stage.window_end() or 0.0
        found = manual_tasks.occurrences(stage.run_sheet, start, min(end, now + 1))
        done = self._handled | self._looked
        return [
            item
            for item in found
            if item.automatic
            and item.seconds is not None
            and item.due_at <= now
            and manual_tasks.key(item.task_id, item.due_at) not in done
        ]

    def _latest(self, stage: StageRuntime) -> dict[Key, TaskRecord]:
        records = self._archive.task_records(
            stage.experiment_id, stage.started_at, stage.window_end()
        )
        return manual_tasks.latest(records)

    # --- one check: the conditions, the device, the runs ---------------------------------------

    async def _try(self, stage: StageRuntime, waiting: list[Occurrence], mono: float) -> None:
        quick = self._quick_failure(stage, mono)
        if quick is not None:
            for item in waiting:
                self._fail(item, quick)
            return
        if not _passed(self._checked, mono):
            return
        self._checked = mono
        try:
            await self._control.read_state()
        except Denied as refusal:
            for item in waiting:
                self._fail(item, "device_unreadable", refusal)
            return
        except Exception:
            for item in waiting:
                self._fail(item, "device_unreadable")
            raise  # an error is not a pass; the tick reports it
        for item in waiting:
            await self._run(stage, item)

    def _quick_failure(self, stage: StageRuntime, mono: float) -> str | None:
        """The first condition that does not hold among those that cost no device read."""
        control = self._control
        if not self._settings.auto_irrigation:
            return "auto_irrigation_disabled"
        if stage.state is not StageState.RUNNING or stage.right_number is None:
            return "stage_not_running"
        if not control.controls_enabled():
            return "controls_disabled"
        if not control.connected():
            return "link_down"
        if not readings_fresh(control.readings(), mono, stage.run_sheet.sampling.max_gap_seconds):
            return "readings_stale"
        if control.interlocked():
            return "interlocked"
        return None

    async def _run(self, stage: StageRuntime, item: Occurrence) -> None:
        key = manual_tasks.key(item.task_id, item.due_at)
        log.info("automatic irrigation %s due %s: starting the pump", item.task_id, item.due_at)
        try:
            run = await run_planned_irrigation(
                self._control,
                self._archive,
                stage,
                item,
                AUTO_OPERATOR,
                self._clock,
                trigger=f"automatic irrigation {item.task_id}",
            )
        except Denied as refusal:
            self._fail(item, _condition(refusal), refusal)
            return
        except Exception:
            self._fail(item, "run_failed")
            raise
        if run.record is None:
            self._fail(item, "not_sent")
            return
        self._handled.add(key)
        self._open.pop(key, None)
        log.info("automatic irrigation %s due %s: %s", *key, run.record.outcome)

    def _fail(self, item: Occurrence, condition: str, refusal: Denied | None = None) -> None:
        watch = self._open.setdefault(manual_tasks.key(item.task_id, item.due_at), _Open())
        if watch.failing != condition:
            detail = "" if refusal is None else f" ({refusal.code}/{refusal.reason}: {refusal})"
            log.warning(
                "automatic irrigation %s due %s cannot run yet: %s%s",
                item.task_id,
                item.due_at,
                condition,
                detail,
            )
        watch.failing = condition

    # --- after the window ----------------------------------------------------------------------

    def _recovered(self, stage: StageRuntime, item: Occurrence, key: Key) -> bool:
        """Record the occurrence's run if an attempt of it may have reached the device (an
        earlier process ran it, or its record was not written): True when there was one."""
        action = earlier_run(self._control, stage.stage_id, item)
        if action is None:
            return False
        record = record_run(self._archive, stage, item, AUTO_OPERATOR, action, self._clock.now())
        self._handled.add(key)
        self._open.pop(key, None)
        outcome = None if record is None else record.outcome
        log.info("automatic irrigation %s due %s: earlier run recorded, %s", *key, outcome)
        return True

    def _settle(self, stage: StageRuntime, item: Occurrence, key: Key) -> None:
        """The window has passed with no record: the run if there was one, otherwise not run,
        named by the condition that failed last, when this process followed the occurrence."""
        if not self._recovered(stage, item, key):
            watch = self._open.get(key)
            if watch is not None and watch.failing is not None:
                self._not_run(stage, item, key, watch.failing)
        self._open.pop(key, None)
        self._looked.add(key)

    def _not_run(self, stage: StageRuntime, item: Occurrence, key: Key, condition: str) -> None:
        add_record(
            self._archive,
            stage,
            item,
            AUTO_OPERATOR,
            self._clock.now(),
            outcome="not_run",
            not_run_reason=condition,
        )
        self._handled.add(key)
        due = datetime.fromtimestamp(item.due_at, ZoneInfo(stage.run_sheet.timezone))
        message = (
            f"Automatic irrigation {item.task_id} of stage {stage.stage_id}, due "
            f"{due.strftime(TIME_FORMAT)}, did not run within its on-time window; the "
            f"condition that failed last: {condition}"
        )
        params = {
            "stage_id": stage.stage_id,
            "task_id": item.task_id,
            "due_at": item.due_at,
            "condition": condition,
        }
        log.warning("%s", message)
        scope = _scope(stage.stage_id)
        alert_key = _alert_key(stage.stage_id, key)
        if self._alert(MISSED, alert_key, message, "critical", scope, code=MISSED, params=params):
            self._alerted.add(key)

    def _close_made_up(self, stage: StageRuntime, latest: dict[Key, TaskRecord]) -> None:
        """Close the missed alert of an occurrence whose not_run record a later one replaced
        (a failed close is left to the observer, which closes it once the stage ends)."""
        for key in sorted(self._alerted):
            record = latest.get(key)
            if record is not None and record.outcome == "not_run":
                continue
            self._resolve(MISSED, _alert_key(stage.stage_id, key), _scope(stage.stage_id))
            self._alerted.discard(key)


def _condition(refusal: Denied) -> str:
    return _BY_REASON.get(refusal.reason or "") or _BY_CODE.get(refusal.code, "run_refused")


def _passed(last: float | None, mono: float) -> bool:
    return last is None or mono - last >= AUTO_CHECK_SECONDS


def _scope(stage_id: str) -> Scope:
    return ("stage", stage_id)


def _alert_key(stage_id: str, key: Key) -> str:
    """The occurrence's alert key, as the observer keys a missed task: stage, task, due time."""
    return f"{stage_id}:{key[0]}:{key[1]}"
