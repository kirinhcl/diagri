"""A planned irrigation marked automatic runs at its time, when both switches are on.

The runtime's auto step (``runtime_auto.auto_step``) calls ``AutoIrrigation.step`` every tick. It
follows the automatic occurrences of the active stage (irrigation tasks with ``seconds`` and
``automatic``) from their due time to the end of their on-time window, ``ON_TIME_SECONDS`` after
it (``make_up_allowed`` does not extend it):

- An occurrence with a task record is left alone: the system ran it, a person recorded it (done
  by hand, or skipped), or the system has said that it did not run.
- While its window is open, every tick looks at what costs nothing: the local switch
  (``settings.auto_irrigation``), the stage running, device control on, the link, fresh readings,
  no pump interlock, no pump run in flight (a person's: its occurrence is recorded once it has
  ended, by its own run). While they hold, at most every ``AUTO_CHECK_SECONDS`` it reads the device
  state and then starts one open occurrence (the one tried least recently, then the oldest)
  through ``run_planned_irrigation``, so every check of a person's "start watering" applies in
  the control service: the pump time limit, the cooldown, the interlock, the edge guard.
- The run goes on beside the tick, as a task: the tick returns at once and the runtime keeps
  ticking (the executor, its protection rules and the pump watchdog, which sees ``irrigating()``
  all along; the heartbeat and run health). One automatic run is in flight at a time; while it
  is, a step only looks whether it has ended, and takes its result on the tick after it has.
  ``stop`` (called through ``runtime_auto.stop_auto`` before the runtime stops) cancels a run in
  flight and waits for it, so the control service switches the pump off over the bridge that is
  still open.
- What does not hold is the occurrence's condition that failed last (``CONDITIONS``). A refused
  run is tried again at the next check; a cooldown refusal (another run still running, or too
  soon after the last) is only a wait.
- "Pump off" pressed by an operator while an occurrence is due and its pump has not started stops
  it, whether a run of it was accepted or it still waited (for the next check, the link, a
  reading, the cooldown): the next check must not switch the water on again. This is looked at
  every tick and once more directly before a run starts. A pump-off command of the schedule that
  ended an accepted run before its pump started stops it too. The occurrence is recorded
  ``not_run`` at once (``STOPPED_BY_PUMP_OFF``; no alert when an operator pressed), read from the
  control ledger, so it holds across a restart; a person may still run it. A press before the due
  time changes nothing, and a run that the interlock, the watchdog or a protection write ended is
  tried again.
- No run starts once the window has passed, also when it passed while the device was read.
- When the window has passed without a run, the system writes a ``not_run`` task record naming
  that condition (``WINDOW_PASSED`` when none had failed, ``STOPPED_BY_PUMP_OFF`` when an operator
  pressed "pump off" after the window, during that last read). Unless that condition is a
  deliberate state (``DELIBERATE``: an operator paused the stage or took it over, or automatic
  irrigation is switched off) or an operator's pump-off, it then raises
  ``auto_irrigation_missed`` (critical, scoped to the stage, keyed by the occurrence). Both happen
  once: the record makes the occurrence handled, across restarts too. The alert closes when a
  later record replaces the ``not_run`` one (a person made the watering up), and the observer
  closes it once the stage is no longer the active one.
- An attempt that may have reached the device is the occurrence's run, and is recorded (done or
  partial) whenever it is found, after the window too: its request ids are derived from the
  occurrence, so a restart never waters twice and never says that a run that happened did not.

An occurrence whose window passed while this process did not follow it (the service was not
running) gets no system record: it stays "missed", like any task nobody recorded.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from growbridge.archive.clock import Clock
from growbridge.archive.models import TaskRecord
from growbridge.archive.store import Archive
from growbridge.config import Settings
from growbridge.executor.freshness import AUTO_CHECK_SECONDS
from growbridge.irrigation_run import (
    PlannedRun,
    add_record,
    earlier_run,
    record_run,
    run_planned_irrigation,
    stopped_by_pump_off,
)
from growbridge.observer.alerts import AlertHook, Scope
from growbridge.planning import manual_tasks
from growbridge.planning.manual_tasks import ON_TIME_SECONDS, Occurrence
from growbridge.ports import ControlPort, Denied, StageRuntime
from growbridge.readiness import (
    CONTROLS_DISABLED,
    DEVICE_UNREADABLE,
    INTERLOCKED,
    LINK_DOWN,
    READINGS_STALE,
    device_unready,
)
from growbridge.workflow.auto_resume import paused_by_operator
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState

log = logging.getLogger(__name__)

AUTO_OPERATOR = "system:auto-irrigation"  # the operator of its runs and its task records
MISSED = "auto_irrigation_missed"
CONDITIONS = (  # the not_run_reason values (tasks.notRun.<name> in the console)
    "auto_irrigation_disabled",  # the local switch for automatic irrigation is off
    "stage_not_running",  # an operator paused the stage or took it over (deliberate)
    "stage_paused",  # the system paused the stage or put it into its recovery check
    # readiness.py: AutoResume looks at the next five too, and names them the same
    CONTROLS_DISABLED,  # the local switch for device control is off
    LINK_DOWN,  # the link to the device was down
    READINGS_STALE,  # no fresh reading arrived from the device
    INTERLOCKED,  # the pump interlock was set: an earlier pump-off was not confirmed
    DEVICE_UNREADABLE,  # the device state could not be read
    "edge_guard_unavailable",  # the edge could not pre-store the pump-off
    "irrigation_running",  # another pump run was still running
    "irrigation_too_soon",  # the pump cooldown after the last run had not passed
    "not_sent",  # an attempt certainly changed nothing on the device (not sent, rejected)
    "attempts_exhausted",  # every attempt of the occurrence changed nothing on the device
    "run_refused",  # another refusal of the run (its code and text are in the log)
    "run_failed",  # the run raised an error (in the log, and in the tick's alert)
)
# not a condition that failed: the pump was switched off while the occurrence was due and before its
# pump started, so the system does not start it again (a person may, where that is allowed)
STOPPED_BY_PUMP_OFF = "pump_off_command"  # the task_end code of the same end
# nor is this one: no check had failed when the window passed (the last device read took too long)
WINDOW_PASSED = "window_passed"
# states a person or the configuration chose: the not_run record says so, but no alert is raised
# (an operator's pump-off is one too, see ``_deliberate``)
DELIBERATE = frozenset({"stage_not_running", "auto_irrigation_disabled"})
WAIT_CODE = "cooldown"  # a refusal that is only a wait: another run, or too soon after the last
_BY_REASON = {  # a refusal's reason, then its code, names the condition
    "irrigation_running": "irrigation_running",
    "irrigation_too_soon": "irrigation_too_soon",
    "irrigation_attempts_exhausted": "attempts_exhausted",
    "state_unreadable": DEVICE_UNREADABLE,
}
_BY_CODE = {
    "controls_disabled": CONTROLS_DISABLED,
    "not_connected": LINK_DOWN,
    "stale": READINGS_STALE,
    "interlock": INTERLOCKED,
    "edge_guard": "edge_guard_unavailable",
}
TIME_FORMAT = "%Y-%m-%d %H:%M"  # the due time in an alert's English text, in the sheet's zone

Key = tuple[str, int]  # manual_tasks.key: (task id, due time rounded)


@dataclass
class _Open:
    """An occurrence whose on-time window this process has seen open."""

    failing: str | None = None  # the condition that failed last; None while none has
    tried: float = float("-inf")  # a run of it was last started here (monotonic)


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
        device_id: str | None = None,
    ):
        self._workflow = workflow
        self._control = control
        self._archive = archive
        self._clock = clock
        self._alert = alert
        self._settings = settings
        self._resolve = resolve
        self._device_id = device_id
        self._stage_id: str | None = None
        self._open: dict[Key, _Open] = {}
        self._handled: set[Key] = set()  # has a record (records are never removed)
        self._looked: set[Key] = set()  # its window passed with no record, and was dealt with
        self._alerted: set[Key] = set()  # its auto_irrigation_missed alert is open
        self._checked: float | None = None  # the device was last read here (monotonic)
        self._reviewed: float | None = None  # open alerts were last compared with the records
        self._run: tuple[asyncio.Task[PlannedRun | None], Occurrence] | None = None  # in flight
        self._stopped = False

    def running(self) -> bool:
        """An automatic run is in flight: started and not ended (its result is taken by the next
        step after it ends)."""
        return self._run is not None and not self._run[0].done()

    async def stop(self) -> None:
        """Start no run from now on, and end the one in flight while the bridge is still open:
        cancelled, its pump run ends and switches the pump off in the control service's own
        task, which this waits for. A pump-off not confirmed leaves the interlock set: it is
        then sent once more through the dedicated path. Calling it again does nothing. A pump
        that may have been left on leaves a log line: a run that failed before its result was
        taken, and a pump-off at the stop that was not confirmed."""
        self._stopped = True
        if self._run is None:
            return
        task, item = self._run
        self._run = None
        key = _key(item)
        task.cancel()
        (outcome,) = await asyncio.gather(task, return_exceptions=True)
        if isinstance(outcome, Denied) and outcome.code == WAIT_CODE:
            message = "automatic irrigation %s due %s: refused before the stop (%s), a wait"
            log.info(message, *key, outcome.reason)
        elif isinstance(outcome, Exception):  # a cancellation is not one: that is the stop itself
            message = "automatic irrigation %s due %s: the run failed before the stop: %s"
            log.error(message, *key, outcome, exc_info=outcome)
        else:
            log.info("automatic irrigation %s due %s: stopped with the runtime", *key)
        # the cancel ended the pump run; its pump-off goes on in the control service's own task
        await self._control.irrigation_ended()
        if self._control.interlocked():
            await self._pump_off_at_stop(key)

    async def _pump_off_at_stop(self, key: Key) -> None:
        try:
            confirmed = await self._control.pump_off("interlock")
        except Exception:
            message = "automatic irrigation %s due %s: the pump-off at the stop failed; the "
            log.exception(message + "pump may still be on", *key)
            return
        if not confirmed:
            message = "automatic irrigation %s due %s: the pump-off at the stop was not confirmed; "
            log.warning(message + "the pump may still be on", *key)

    async def step(self) -> None:
        if self._stopped or not self._collect():
            return  # one automatic run at a time: while it is in flight, nothing else starts
        stage = (
            self._workflow.active_stage()
            if self._device_id is None
            else self._workflow.active_stage(self._device_id)
        )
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
        # a run in flight now is a person's (one of ours is collected first): its receipt says
        # nothing yet about how that run ended, so no earlier run is recorded from it
        recover = not self._control.irrigating()
        for item in due:
            key = _key(item)
            if key in latest:  # ran, recorded by a person, or already said not run
                self._handled.add(key)
                self._open.pop(key, None)
            elif not recover:
                self._open.setdefault(key, _Open())
                waiting.append(item)  # the check names the run in flight (irrigation_running)
            elif stopped_by_pump_off(self._control, stage.stage_id, item):
                self._not_run(stage, item, key, STOPPED_BY_PUMP_OFF)  # at once, not at the end
                self._open.pop(key, None)
            elif _window_passed(item, now):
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
            if record.outcome == "not_run"
            and record.operator == AUTO_OPERATOR
            and not self._deliberate(record.not_run_reason, record.due_at)
        }

    def _deliberate(self, condition: str | None, due_at: float) -> bool:
        """A person or the configuration chose that the occurrence does not run. A pump-off is a
        person's when an operator pressed it since the due time; otherwise the schedule sent it."""
        if condition == STOPPED_BY_PUMP_OFF:
            return self._control.operator_pressed_pump_off(due_at, self._clock.now())
        return condition in DELIBERATE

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
            and _key(item) not in done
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
                self._fail(item, DEVICE_UNREADABLE, refusal)
            return
        except Exception:
            for item in waiting:
                self._fail(item, DEVICE_UNREADABLE)
            raise  # an error is not a pass; the tick reports it
        if self._stopped:
            return  # the runtime began to stop while the device was read
        first = min(waiting, key=lambda item: (self._open[_key(item)].tried, item.due_at))
        self._start(stage, first, mono)
        for item in waiting:
            if item is not first:  # they wait for the next check after this run
                self._fail(item, "irrigation_running")

    def _quick_failure(self, stage: StageRuntime, mono: float) -> str | None:
        """The first condition that does not hold among those that cost no device read."""
        control = self._control
        if not self._settings.auto_irrigation:
            return "auto_irrigation_disabled"
        if stage.state is not StageState.RUNNING or stage.right_number is None:
            return "stage_not_running" if self._held_by_a_person(stage) else "stage_paused"
        failed = device_unready(control, mono, stage.run_sheet.sampling.max_gap_seconds)
        if failed is not None:
            return failed
        if control.irrigating():
            return "irrigation_running"  # a person's run: the control service would refuse it
        return None

    def _held_by_a_person(self, stage: StageRuntime) -> bool:
        """Taken over, or paused by an operator: a person chose that no watering runs now."""
        if stage.state is StageState.MANUAL:
            return True
        paused = stage.state is StageState.PAUSED
        return paused and paused_by_operator(self._workflow.history(stage.stage_id))

    def _start(self, stage: StageRuntime, item: Occurrence, mono: float) -> None:
        self._open[_key(item)].tried = mono
        log.info("automatic irrigation %s due %s: starting the pump", *_key(item))
        name = f"automatic irrigation {item.task_id}"
        self._run = (asyncio.create_task(self._water(stage, item, name), name=name), item)

    async def _water(
        self, stage: StageRuntime, item: Occurrence, trigger: str
    ) -> PlannedRun | None:
        """The run, or None when "pump off" was pressed or the on-time window passed since the step
        looked (the device was read meanwhile). Nothing is awaited between this look and the
        control service accepting the run; a press after that ends the accepted run."""
        if stopped_by_pump_off(self._control, stage.stage_id, item):
            return None
        now = self._clock.now()
        if _window_passed(item, now):  # the next step records it as not run
            if self._control.operator_pressed_pump_off(item.due_at, now):
                self._open[_key(item)].failing = STOPPED_BY_PUMP_OFF  # pressed after the window
            return None
        return await run_planned_irrigation(
            self._control, self._archive, stage, item, AUTO_OPERATOR, self._clock, trigger=trigger
        )

    def _collect(self) -> bool:
        """Take the result of the run in flight once it has ended (its record, written when the
        run ended, makes the occurrence handled): True when no run is in flight any more."""
        if self._run is None:
            return True
        task, item = self._run
        if not task.done():
            return False
        self._run = None
        key = _key(item)
        if task.cancelled():
            self._fail(item, "run_failed")
            return True
        error = task.exception()
        if isinstance(error, Denied):
            self._fail(item, _condition(error), error)
        elif error is not None:
            self._fail(item, "run_failed")
            raise error  # the tick reports it; the next check finds the run by its receipt
        run = task.result() if error is None else None
        if run is None:
            return True  # refused above, or stopped by a pump-off: this step records that
        if run.record is None:
            self._fail(item, "not_sent")
            return True
        self._handled.add(key)
        self._open.pop(key, None)
        log.info("automatic irrigation %s due %s: %s", *key, run.record.outcome)
        return True

    def _fail(self, item: Occurrence, condition: str, refusal: Denied | None = None) -> None:
        watch = self._open.setdefault(_key(item), _Open())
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
        named by the condition that failed last (``WINDOW_PASSED`` when none had), when this
        process followed the occurrence."""
        if not self._recovered(stage, item, key):
            watch = self._open.get(key)
            if watch is not None:
                self._not_run(stage, item, key, watch.failing or WINDOW_PASSED)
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
        stopped = condition == STOPPED_BY_PUMP_OFF
        deliberate = self._deliberate(condition, item.due_at)
        if stopped and deliberate:
            log.info("automatic irrigation %s due %s: pump-off pressed, not tried again", *key)
            return
        due = datetime.fromtimestamp(item.due_at, ZoneInfo(stage.run_sheet.timezone))
        why = (
            "did not run: a pump-off that no operator pressed ended it before its pump started"
            if stopped
            else "did not run: its on-time window passed before a check of the device had ended"
            if condition == WINDOW_PASSED
            else "did not run within its on-time window; the condition that failed last: "
            + condition
        )
        message = (
            f"Automatic irrigation {item.task_id} of stage {stage.stage_id}, due "
            f"{due.strftime(TIME_FORMAT)}, {why}"
        )
        params = {
            "stage_id": stage.stage_id,
            "task_id": item.task_id,
            "due_at": item.due_at,
            "not_run_reason": condition,
        }
        log.warning("%s", message)
        if deliberate:
            return  # an operator paused or took over the stage, or automatic irrigation is off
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


def _key(item: Occurrence) -> Key:
    return manual_tasks.key(item.task_id, item.due_at)


def _window_passed(item: Occurrence, now: float) -> bool:
    return now > item.due_at + ON_TIME_SECONDS


def _condition(refusal: Denied) -> str:
    return _BY_REASON.get(refusal.reason or "") or _BY_CODE.get(refusal.code, "run_refused")


def _passed(last: float | None, mono: float) -> bool:
    return last is None or mono - last >= AUTO_CHECK_SECONDS


def _scope(stage_id: str) -> Scope:
    return ("stage", stage_id)


def _alert_key(stage_id: str, key: Key) -> str:
    """The occurrence's alert key, as the observer keys a missed task: stage, task, due time."""
    return f"{stage_id}:{key[0]}:{key[1]}"
