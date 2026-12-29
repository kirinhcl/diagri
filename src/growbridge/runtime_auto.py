"""A pause an outage, stale readings or a restart caused ends by itself after a stable window, and
so does one a pump-off-unconfirmed recovery left once the read-back and the edge's report both
confirmed the pump off (reason ``pump_off_cleared``, ``workflow/auto_resume.py``).

The runtime calls ``auto_step`` every tick, right after the recovery check. ``AutoResume`` watches
the active stage while it is paused and ``WorkflowService.auto_resume_reason_for`` (the one gate
for that question) says the pause may end by itself. Every tick it looks at what costs nothing:
the device-control switch, the link, fresh readings, the pump interlock (``readiness.py``, the
same conditions automatic irrigation looks at, with the same names), the clock and the longest
wait. At most every ``AUTO_CHECK_SECONDS`` it asks the workflow again and, while the cheap
conditions hold, reads the device: its state must be readable and no action may stay unsettled.
The stable window starts at the first read where everything holds and starts over whenever any
condition fails; once it has held for the run sheet's ``sampling.interval_seconds`` the stage
goes back to running through ``auto_resume_stage``, which runs every resume check again (a
refusal counts as a failed condition).

A pause that may not end by itself is not asked about again, with one exception: a pause a
pump-off-unconfirmed recovery left on the read-back alone. The recovery check usually leaves on
the tick the link comes back, before this step takes the edge's report, so that pause depends on
evidence that may still come in (``WorkflowService.awaits_pump_off_evidence``); it is asked
about again every ``AUTO_CHECK_SECONDS`` until the evidence holds, the pause ends or reaches
its longest wait.

Alerts, scoped to the stage and keyed by its id:

- ``auto_resume_pending`` (info): a pause that may end by itself; closed when that pause ends.
  When a local switch the run sheet needs is off (device control, automatic irrigation), its
  code is ``auto_resume_blocked`` and it names that switch instead of promising a resume.
- ``auto_resumed`` (info): the system resumed the stage; closed as soon as it is raised (its
  notification is queued then; the stage history's ``auto_resume`` event is the record).
- ``auto_resume_expired`` (critical): the longest wait ran out first. ``condition`` names the
  condition that failed last (``window`` when none failed but the window had not passed yet);
  closed when the stage moves on. The longest wait itself is never named: near its end the
  window cannot complete, and the alert must say what kept the stage paused before that.

The same step also hands the edge's pump-off reports to ``EdgePumpOffs`` (``edge_pump_off.py``),
which records what they change in the stage records, and runs the planned irrigations marked
automatic through ``AutoIrrigation`` (``auto_irrigation.py``).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from growbridge.archive.clock import Clock
from growbridge.auto_irrigation import AutoIrrigation
from growbridge.edge_pump_off import EdgePumpOffs
from growbridge.executor.freshness import AUTO_CHECK_SECONDS
from growbridge.executor.outage import ClockTrust
from growbridge.observer.alerts import AlertHook, Scope
from growbridge.planning.writes import has_automatic_irrigation, needs_device_writes
from growbridge.ports import ControlPort, Denied, StageRuntime
from growbridge.readiness import (
    AUTO_IRRIGATION_DISABLED,
    CONTROLS_DISABLED,
    DEVICE_UNREADABLE,
    INTERLOCKED,
    LINK_DOWN,
    READINGS_STALE,
    device_unready,
    switch_off,
)
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState

if TYPE_CHECKING:
    from growbridge.runtime import Runtime

log = logging.getLogger(__name__)

PENDING, RESUMED, EXPIRED = "auto_resume_pending", "auto_resumed", "auto_resume_expired"
BLOCKED = "auto_resume_blocked"  # the code of a PENDING notice a local switch blocks
EXPIRY_EVENT = "max_wait_expired"
RESUME_EVENT = "auto_resume"
DEADLINE = "max_wait"  # resets the window like any condition, but is never the one named
CONDITIONS = (  # the condition param of auto_resume_expired (autoResume.condition.<name>)
    CONTROLS_DISABLED,  # device control is off and the run sheet writes to the device
    AUTO_IRRIGATION_DISABLED,  # it is off and the run sheet has an automatic irrigation
    LINK_DOWN,
    READINGS_STALE,
    INTERLOCKED,
    "clock",  # the server clock stepped since the window started
    DEVICE_UNREADABLE,
    "unsettled",  # an action on the device is not settled
    "refused",  # the resume checks refused the resume
    "window",  # nothing failed, but the stable window had not passed yet
)
_ATTRIBUTE = "_auto_resume"  # the runtime's AutoResume lives on it (runtime.py has no lines left)
_EDGE = "_edge_pump_offs"  # and so does its EdgePumpOffs
_IRRIGATION = "_auto_irrigation"  # and its AutoIrrigation
# the shutdown hook's budget: with both listeners' drains (cli.GRACEFUL_SHUTDOWN_SECONDS) it
# leaves time for the bridge and runtime stops before systemd's TimeoutStopSec (30 s at least)
SHUTDOWN_HOOK_SECONDS = 12.0

Signature = tuple[str, StageState, float | None] | None


@dataclass
class _Watch:
    """One pause that may end by itself, and where its stable window stands (monotonic)."""

    stage_id: str
    paused_at: float | None
    reason: str
    window: float
    trust: ClockTrust
    since: float | None = None  # the window started here; None while a condition fails
    looked: float | None = None  # the workflow was last asked about the pause here
    read: float | None = None  # the device was last read here
    failing: str | None = None  # the condition that failed last


class AutoResume:
    def __init__(
        self,
        workflow: WorkflowService,
        control: ControlPort,
        clock: Clock,
        alert: AlertHook,
        resolve: Callable[[str, str, Scope | None], bool],
        device_id: str | None = None,
    ):
        self._workflow = workflow
        self._control = control
        self._clock = clock
        self._alert = alert
        self._resolve = resolve
        self._device_id = device_id
        self._watch: _Watch | None = None
        self._passed: tuple[str, float | None] | None = None  # a pause that may not end by itself
        # a pause that waits for the pump-off evidence, and when it was last asked about
        self._awaiting: tuple[tuple[str, float | None], float] | None = None
        self._expired: tuple[str, Signature] | None = None  # open expiry: stage, where it stood
        self._first = True

    async def step(self) -> None:
        stage = (
            self._workflow.active_stage()
            if self._device_id is None
            else self._workflow.active_stage(self._device_id)
        )
        if self._first:
            self._first = False
            self._adopt(stage)
        self._close_settled(stage)
        if self._watch is not None and not _same_pause(self._watch, stage):
            self._end(self._watch, stage)
        if stage is None or stage.state is not StageState.PAUSED:
            return
        watch = self._watch or self._begin(stage)
        if watch is not None:
            await self._observe(watch, stage)

    # --- alerts that outlive a pause -----------------------------------------------------------

    def _adopt(self, stage: StageRuntime | None) -> None:
        """A new process has not seen the pause or resume an earlier one alerted about, so those
        alerts close; an expiry the stage still stands in stays open."""
        if stage is None:
            return
        stage_id, scope = stage.stage_id, _scope(stage.stage_id)
        self._resolve(PENDING, stage_id, scope)
        self._resolve(RESUMED, stage_id, scope)
        if self._expired_last(stage_id):
            self._expired = (stage_id, _signature(stage))
        else:
            self._resolve(EXPIRED, stage_id, scope)

    def _close_settled(self, stage: StageRuntime | None) -> None:
        if self._expired is not None and self._expired[1] != _signature(stage):
            self._resolve(EXPIRED, self._expired[0], _scope(self._expired[0]))
            self._expired = None

    def _expired_last(self, stage_id: str) -> bool:
        history = self._workflow.history(stage_id)
        return bool(history) and history[-1]["event"] == EXPIRY_EVENT

    # --- one pause -----------------------------------------------------------------------------

    def _begin(self, stage: StageRuntime) -> _Watch | None:
        key = (stage.stage_id, stage.paused_at)
        if key == self._passed or self._asked_lately(key):
            return None
        reason = self._workflow.auto_resume_reason_for(stage.stage_id)
        if reason is None:
            self._pass(key)
            return None
        window = stage.run_sheet.sampling.interval_seconds
        watch = _Watch(stage.stage_id, stage.paused_at, reason, window, ClockTrust(self._clock))
        self._watch = watch
        code, message, params = self._notice(stage, reason, window)
        log.info("%s", message)
        scope = _scope(stage.stage_id)
        self._alert(PENDING, stage.stage_id, message, "info", scope, code=code, params=params)
        return watch

    def _pass(self, key: tuple[str, float | None]) -> None:
        """A pause that may not end by itself is not asked about again, unless the pump-off
        evidence it depends on may still come in: that one is asked again later."""
        if self._workflow.awaits_pump_off_evidence(key[0]):
            self._awaiting = (key, self._clock.monotonic())
        else:
            self._passed = key

    def _asked_lately(self, key: tuple[str, float | None]) -> bool:
        """The pause waits for the pump-off evidence and was asked about less than
        ``AUTO_CHECK_SECONDS`` ago."""
        awaiting = self._awaiting
        return (
            awaiting is not None
            and awaiting[0] == key
            and not _due(awaiting[1], self._clock.monotonic())
        )

    def _notice(
        self, stage: StageRuntime, reason: str, window: float
    ) -> tuple[str, str, dict[str, Any]]:
        """The pause notice: it resumes by itself after the window, unless a local switch the
        run sheet needs is off; then it names that switch instead (only a restart changes one,
        so the watch would wait out the longest wait)."""
        stage_id = stage.stage_id
        switch = switch_off(self._control, **_switches(stage))
        if switch is None:
            message = (
                f"Stage {stage_id} paused ({reason}); it resumes by itself once the device has "
                f"stayed reachable for {window:g} s, unless an operator takes it over"
            )
            return (
                PENDING,
                message,
                {"stage_id": stage_id, "reason": reason, "window_seconds": window},
            )
        message = (
            f"Stage {stage_id} paused ({reason}); it does not resume by itself while {switch}: "
            "switch it on in the local configuration and restart the service, or resume the "
            "stage or take it over by hand"
        )
        return BLOCKED, message, {"stage_id": stage_id, "reason": reason, "condition": switch}

    def _end(self, watch: _Watch, stage: StageRuntime | None) -> None:
        """The pause ended other than by this watcher, or may no longer end by itself; when the
        longest wait ran out, say which condition failed last."""
        self._watch = None
        self._pass((watch.stage_id, watch.paused_at))
        self._resolve(PENDING, watch.stage_id, _scope(watch.stage_id))
        if not self._expired_last(watch.stage_id):
            return
        condition = watch.failing or "window"
        message = (
            f"Stage {watch.stage_id} did not resume by itself before its longest wait ran out; "
            f"the condition that failed last: {condition}"
        )
        params = {"stage_id": watch.stage_id, "condition": condition}
        log.warning("%s", message)
        scope = _scope(watch.stage_id)
        self._alert(
            EXPIRED,
            watch.stage_id,
            message,
            "critical",
            scope,
            code="auto_resume_expired",
            params=params,
        )
        self._expired = (watch.stage_id, _signature(stage))

    async def _observe(self, watch: _Watch, stage: StageRuntime) -> None:
        mono = self._clock.monotonic()
        trusted = watch.trust.observe()  # every tick, so a clock step between reads is seen
        failed = self._quick_failure(stage, mono, trusted)
        if failed is not None:
            _fail(watch, failed)
        if _due(watch.looked, mono):
            watch.looked = mono
            if self._workflow.auto_resume_reason_for(stage.stage_id) is None:
                self._end(watch, stage)
                return
        if failed is not None or not _due(watch.read, mono):
            return
        watch.read = mono
        try:
            failed = await self._device_failure(stage)
        except Exception:
            _fail(watch, DEVICE_UNREADABLE)  # an error is not a pass; the tick reports it
            raise
        if failed is not None:
            _fail(watch, failed)
            return
        if watch.since is None:
            watch.since = mono  # the first read where everything holds starts the window
        if mono - watch.since >= watch.window:
            await self._resume(watch)

    def _quick_failure(self, stage: StageRuntime, mono: float, trusted: bool) -> str | None:
        """The first condition that does not hold among those that cost no device read."""
        sheet = stage.run_sheet
        failed = device_unready(
            self._control, mono, sheet.sampling.max_gap_seconds, **_switches(stage)
        )
        if failed is not None:
            return failed
        if not trusted:
            return "clock"
        paused_at = stage.paused_at
        if paused_at is not None and self._clock.now() - paused_at >= sheet.max_wait_seconds:
            return DEADLINE
        return None

    async def _device_failure(self, stage: StageRuntime) -> str | None:
        """Read the device: its state must be readable and no action may stay unsettled."""
        expected = stage.run_sheet.expected_levels(self._clock.now())
        try:
            await self._control.differences(expected)
        except Denied:
            return DEVICE_UNREADABLE
        if await self._control.reconcile_unsettled():
            return "unsettled"
        return None

    async def _resume(self, watch: _Watch) -> None:
        stage_id = watch.stage_id
        try:
            await self._workflow.auto_resume_stage(stage_id, watch.window)
        except Denied as refusal:
            log.warning("stage %s did not resume by itself: %s", stage_id, refusal)
            _fail(watch, "refused")
            return
        self._watch = None
        self._resolve(PENDING, stage_id, _scope(stage_id))
        detail = self._resume_detail(stage_id)
        channels = list(dict.fromkeys(d["channel"] for d in detail.get("differences", [])))
        reason = detail.get("reason", watch.reason)
        message = (
            f"Stage {stage_id} resumed by itself ({reason}); channels put back to the run "
            f"sheet: {', '.join(channels) or 'none'}"
        )
        params = {
            "stage_id": stage_id,
            "reason": reason,
            "gap_seconds": detail.get("gap_seconds"),
            "channels": channels,
        }
        log.info("%s", message)
        scope = _scope(stage_id)
        self._alert(RESUMED, stage_id, message, "info", scope, code="auto_resumed", params=params)
        self._resolve(RESUMED, stage_id, scope)  # a notice: announced, the history keeps it

    def _resume_detail(self, stage_id: str) -> dict[str, Any]:
        rows = self._workflow.history(stage_id)
        found = next((row for row in reversed(rows) if row["event"] == RESUME_EVENT), None)
        return dict(found["detail"]) if found is not None else {}


async def auto_step_cell(runtime: "Runtime", cell: Any) -> None:
    """Run one device cell's AutoResume, EdgePumpOffs and AutoIrrigation steps independently."""
    if cell.auto_resume is None:
        cell.auto_resume = AutoResume(
            runtime.workflow,
            cell.control,
            runtime.clock,
            runtime._alert,
            runtime.resolve_alert,
            device_id=cell.device_id,
        )
    if cell.edge_pump_offs is None:
        cell.edge_pump_offs = EdgePumpOffs(
            runtime.workflow,
            cell.control,
            runtime.archive,
            runtime.clock,
            device_id=cell.device_id,
        )
    if cell.auto_irrigation is None:
        cell.auto_irrigation = AutoIrrigation(
            runtime.workflow,
            cell.control,
            runtime.archive,
            runtime.clock,
            runtime._alert,
            cell.settings,
            runtime.resolve_alert,
            device_id=cell.device_id,
        )
    failure: Exception | None = None
    for part in (cell.auto_resume.step, cell.edge_pump_offs.step, cell.auto_irrigation.step):
        try:
            await part()
        except Exception as error:
            if failure is not None:
                log.exception("a further part of the auto step failed for %s", cell.device_id)
            failure = failure or error
    if failure is not None:
        raise failure


async def auto_step(runtime: "Runtime") -> None:
    """The runtime's auto step: AutoResume, the edge's pump-off reports (``EdgePumpOffs``), then
    the automatic irrigation (``AutoIrrigation``). Each runs even when an earlier one failed; the
    first failure is raised for the tick to report, a later one is logged. All three are made on
    the first tick and kept on the runtime."""
    auto = getattr(runtime, _ATTRIBUTE, None)
    if auto is None:
        auto = AutoResume(
            runtime.workflow, runtime.control, runtime.clock, runtime._alert, runtime.resolve_alert
        )
        setattr(runtime, _ATTRIBUTE, auto)
    edge = getattr(runtime, _EDGE, None)
    if edge is None:
        edge = EdgePumpOffs(runtime.workflow, runtime.control, runtime.archive, runtime.clock)
        setattr(runtime, _EDGE, edge)
    failure: Exception | None = None
    for part in (auto.step, edge.step, _irrigation(runtime).step):
        try:
            await part()
        except Exception as error:  # a cancellation is not caught: a stopped runtime stops here
            if failure is not None:
                log.exception("a further part of the auto step failed")
            failure = failure or error
    if failure is not None:
        raise failure


async def stop_auto(runtime: "Runtime") -> None:
    """End automatic irrigations in flight concurrently across every device cell while bridges are
    still open, so each pump-off reaches its device even if another cell stalls or raises."""
    targets: list[Any] = []
    seen: set[int] = set()
    cells = getattr(runtime, "cells", None) or {}
    for cell in cells.values():
        irrigation = getattr(cell, "auto_irrigation", None)
        if irrigation is not None and id(irrigation) not in seen:
            seen.add(id(irrigation))
            targets.append(irrigation)
    irrigation = getattr(runtime, _IRRIGATION, None)
    if irrigation is not None and id(irrigation) not in seen:
        targets.append(irrigation)
    if not targets:
        return
    results = await asyncio.gather(*(item.stop() for item in targets), return_exceptions=True)
    first_error: BaseException | None = None
    for item, result in zip(targets, results, strict=True):
        if isinstance(result, BaseException):
            if first_error is None:
                first_error = result
            else:
                log.error(
                    "auto irrigation stop failed for %s: %s: %s",
                    getattr(item, "_device_id", None),
                    type(result).__name__,
                    result,
                )
    if first_error is not None:
        raise first_error


def before_bridge_closes(
    runtime: "Runtime", *tasks: "asyncio.Task[Any] | None"
) -> Callable[[], Awaitable[None]]:
    """``serve``'s shutdown hook for the app's lifespan, which runs it before it stops the bridge
    (uvicorn runs the lifespan shutdown on SIGTERM and SIGINT): end every pump run through the
    control service (``close_for_stop``: also a stop without a signal), cancel ``tasks`` (the
    ticker, so no tick starts another automatic run), then ``stop_auto``, then wait until every
    pump run has ended with its pump-off (in the control service's own tasks). It gets
    ``SHUTDOWN_HOOK_SECONDS``: a device that does not answer must not hold the stop until systemd
    kills the service, so it then gives way to the bridge stop and says so."""

    async def close() -> None:
        cells = getattr(runtime, "cells", None) or {}
        controls = [cell.control for cell in cells.values()] if cells else [runtime.control]
        if hasattr(runtime, "close_for_stop"):
            runtime.close_for_stop()
        else:
            for control in controls:
                try:
                    control.close_for_stop()
                except Exception:
                    log.exception("close_for_stop failed")
        running = [task for task in tasks if task is not None]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        first_error: BaseException | None = None
        try:
            await stop_auto(runtime)
        except Exception as error:
            first_error = error
        # a person's run switches its pump off in the control service's own task, which no
        # request cancel reaches: wait for it here, over this open bridge
        results = await asyncio.gather(
            *(control.irrigation_ended() for control in controls), return_exceptions=True
        )
        for control, result in zip(controls, results, strict=True):
            if isinstance(result, BaseException):
                if first_error is None:
                    first_error = result
                else:
                    log.error(
                        "irrigation_ended failed for %s: %s: %s",
                        getattr(control, "device_id", None),
                        type(result).__name__,
                        result,
                    )
        if first_error is not None:
            raise first_error

    async def hook() -> None:
        try:
            await asyncio.wait_for(close(), SHUTDOWN_HOOK_SECONDS)
        except TimeoutError:
            message = "the shutdown hook did not end within %s s; the bridge stops now: an "
            log.error(
                message + "automatic irrigation in flight, its pump may still be on",
                SHUTDOWN_HOOK_SECONDS,
            )

    return hook


def _irrigation(runtime: "Runtime") -> AutoIrrigation:
    irrigation = getattr(runtime, _IRRIGATION, None)
    if irrigation is None:
        irrigation = AutoIrrigation(
            runtime.workflow,
            runtime.control,
            runtime.archive,
            runtime.clock,
            runtime._alert,
            runtime.settings,
            runtime.resolve_alert,
        )
        setattr(runtime, _IRRIGATION, irrigation)
    return irrigation


def _due(last: float | None, mono: float) -> bool:
    return last is None or mono - last >= AUTO_CHECK_SECONDS


def _fail(watch: _Watch, condition: str) -> None:
    watch.since = None
    if condition != DEADLINE:
        watch.failing = condition


def _scope(stage_id: str) -> Scope:
    return ("stage", stage_id)


def _signature(stage: StageRuntime | None) -> Signature:
    return None if stage is None else (stage.stage_id, stage.state, stage.paused_at)


def _same_pause(watch: _Watch, stage: StageRuntime | None) -> bool:
    return (
        stage is not None
        and stage.stage_id == watch.stage_id
        and stage.state is StageState.PAUSED
        and stage.paused_at == watch.paused_at
    )


def _switches(stage: StageRuntime) -> dict[str, bool]:
    """Which local switches the stage's run sheet needs (``readiness.switch_off``)."""
    sheet = stage.run_sheet
    return {"writes": needs_device_writes(sheet), "automatic": has_automatic_irrigation(sheet)}
