"""What a pump-off the edge sent by itself changes in the stage records (design 6.3).

``runtime_auto.auto_step`` calls ``EdgePumpOffs.step`` every tick. It takes the edge's new
reports from the control service, which has recorded each one as a control event
``edge_pump_off`` (``control/pump_guard.py``). For a report whose pump-off ended a run of the
pump:

- a system intervention ``edge_pump_off`` (no operator) is recorded on the run's stage while that
  stage is live; detail ``request_id``, ``off_at`` (the edge's clock), ``sent`` and ``error``;
- when the edge did send it and the run was a planned irrigation (under the stage right, the only
  runs with a task record), a corrected ``partial`` task record is appended after the latest
  record with its ``irrigation_request_id``: ``ended_early_code="edge_pump_off"`` with the edge's
  off time as ``off_at``, the same ``done_at`` (when the run started), and ``ran_seconds`` from the
  run's start to the edge's ``at`` when the edge's clock makes that plausible (not negative, and
  not after the server received the report); otherwise the earlier ``ran_seconds`` stays. No
  correction is made when that plausible clock puts the pump-off more than
  ``CLOCK_SLACK_SECONDS`` after the server confirmed the run's pump-off (the receipt's
  ``confirmed_at``): it ended no part of the run.

Whoever started the run writes its record once the run ends, possibly much later (a retry after a
lost answer returns the earlier run and records it then). So a correction waits for that record
as long as the run's stage is live: every tick while a run is in flight, else every
``RECHECK_SECONDS`` (and so is a correction whose write failed). Both writes are idempotent:
a stage already holding the intervention, or a run whose latest record is already the
correction, is left as it is. The waiting list lives in
memory, so on its first step after a start ``EdgePumpOffs`` replays every recorded report whose
run's stage is still live; nothing a restart interrupted is lost, and nothing is written twice.

A report with no run of the pump behind it stays a control event, with a warning: an unreadable
log line (``sent`` None), a request with no run or one whose run changed nothing on the device
(an arm whose run never started), and a pump-off sent after the pump was confirmed off.
"""

import logging
from dataclasses import dataclass, replace
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.ids import new_id
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind, TaskRecord
from growbridge.archive.store import Archive
from growbridge.control.device import changed_nothing
from growbridge.ports import ControlPort, StageRuntime
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.store import LIVE_STATES

log = logging.getLogger(__name__)

KIND = "edge_pump_off"  # the intervention kind (and, written out, a corrected record's code)
OPERATOR = "system:edge-pump-off"  # who appends a corrected record
ENDED = "the edge switched the pump off when its session with the server ended"
RECHECK_SECONDS = 10.0  # how often a late run record is looked for, once no run is in flight
CLOCK_SLACK_SECONDS = 2.0  # how far the edge's clock may differ from the server's


@dataclass(frozen=True)
class _Waiting:
    run: ActionRecord
    event: dict[str, Any]
    check_at: float = 0.0  # monotonic: when to look for the run's record again


class EdgePumpOffs:
    def __init__(
        self,
        workflow: WorkflowService,
        control: ControlPort,
        archive: Archive,
        clock: Clock,
        device_id: str | None = None,
    ):
        self._workflow = workflow
        self._control = control
        self._archive = archive
        self._clock = clock
        self._device_id = device_id
        self._waiting: tuple[_Waiting, ...] = ()
        self._replayed = False

    async def step(self) -> None:
        if not self._replayed:  # the reports an earlier process took but may not have applied
            recorded = self._control.recorded_edge_events()  # a failed read is tried next step
            self._replayed = True
            for event in recorded:
                self._apply(event, replay=True)
        for event in await self._control.take_edge_events():  # each comes once: never skip one
            self._apply(event)
        self._correct_waiting()

    def _apply(self, event: dict[str, Any], replay: bool = False) -> None:
        try:
            self._take(event, replay)
        except Exception:
            log.exception("could not apply the edge pump-off report %s", event)

    def _take(self, event: dict[str, Any], replay: bool) -> None:
        run = self._run_of(event)
        if run is None:
            if not replay:
                log.warning("edge pump-off that ended no run, kept as a control event: %s", event)
            return
        stage = self._live_stage(run)
        if replay and stage is None:
            return  # its stage is over: the replay stays bounded by the live stage
        if stage is not None:
            self._intervene(stage, run, event)
        if event["sent"] is not True:
            if not replay:
                log.warning("edge pump-off for %s was not sent: %s", run.request_id, event["error"])
            return
        if run.right_kind is RightKind.STAGE:  # a planned irrigation: it has a task record
            self._waiting += (_Waiting(run, event),)

    def _run_of(self, event: dict[str, Any]) -> ActionRecord | None:
        """The run of the pump the report's pump-off belongs to, if it may have run at all."""
        request_id = event.get("request_id")
        if event.get("sent") is None or event.get("after_confirmed_off"):
            return None
        run = self._control.receipt(request_id) if isinstance(request_id, str) else None
        if run is None or run.channel is not Channel.PUMP or run.planned_level != 1:
            return None
        return None if changed_nothing(run.state, run.error, run.error_code) else run

    def _live_stage(self, run: ActionRecord) -> StageRuntime | None:
        stage = (
            self._workflow.active_stage()
            if self._device_id is None
            else self._workflow.active_stage(self._device_id)
        )
        if stage is None or stage.stage_id != run.stage_id or stage.state not in LIVE_STATES:
            return None
        return stage

    def _intervene(self, stage: StageRuntime, run: ActionRecord, event: dict[str, Any]) -> None:
        rows = self._workflow.interventions(stage.experiment_id)
        if any(r["kind"] == KIND and r.get("request_id") == run.request_id for r in rows):
            return  # recorded before a restart
        detail = {
            "request_id": run.request_id,
            "off_at": event["at"],
            "sent": event["sent"],
            "error": event["error"],
        }
        try:
            self._workflow.record_intervention(stage.stage_id, KIND, detail)
        except Exception:
            log.exception("could not record the edge_pump_off intervention of %s", run.request_id)

    def _correct_waiting(self) -> None:
        mono, still = self._clock.monotonic(), []
        for item in self._waiting:
            if mono < item.check_at:
                still.append(item)
                continue
            failed = False
            try:
                if self._correct(item):
                    continue
            except Exception:  # tried again, like a record not written yet
                log.exception("could not correct the task record of %s", item.run.request_id)
                failed = True
            if self._live_stage(item.run) is None:
                log.warning(
                    "the edge pump-off of %s reached no task record: its stage is over",
                    item.run.request_id,
                )
                continue
            soon = self._control.irrigating() and not failed
            later = 0.0 if soon else RECHECK_SECONDS
            still.append(replace(item, check_at=mono + later))
        self._waiting = tuple(still)

    def _correct(self, item: _Waiting) -> bool:
        """Append the corrected record; False while the run has no record yet."""
        run = item.run
        if run.experiment_id is None:
            return True  # no experiment: no task record to correct
        records = self._archive.task_records(run.experiment_id)
        mine = [record for record in records if record.irrigation_request_id == run.request_id]
        if not mine:
            return False
        latest, ran = mine[-1], _edge_ran(item.event, run)
        if latest.ended_early_code == "edge_pump_off":
            return True  # corrected before a restart
        receipt = self._control.receipt(run.request_id) or run
        if _after_confirmed_off(item.event, receipt):
            message = (
                "the edge pump-off of %s at %s (edge clock) came after the run was confirmed off "
                "at %s (server clock): no correction"
            )
            log.warning(message, run.request_id, item.event.get("at"), receipt.confirmed_at)
            return True
        update = {
            "id": new_id("taskrec"),
            "outcome": "partial",
            "operator": OPERATOR,
            "recorded_at": self._clock.now(),
            "ran_seconds": latest.ran_seconds if ran is None else ran,
            "ended_early": ENDED,
            "ended_early_code": "edge_pump_off",
            "ended_early_params": {"off_at": item.event.get("at")},
        }
        self._archive.add_task_record(TaskRecord(**{**latest.model_dump(), **update}))
        return True


def _edge_ran(event: dict[str, Any], run: ActionRecord) -> float | None:
    """Seconds from the run's start to the edge's pump-off, when the edge's clock makes that
    plausible: not negative, and not after the server received the report."""
    at, sent_at = event.get("at"), run.sent_at
    if at is None or sent_at is None:
        return None
    ran = at - sent_at
    return ran if 0 <= ran <= event["received_at"] - sent_at else None


def _after_confirmed_off(event: dict[str, Any], run: ActionRecord) -> bool:
    """The edge's plausible clock puts its pump-off clearly after the server confirmed the run's
    pump-off (a confirmed run's ``confirmed_at`` comes once its pump-off is confirmed)."""
    at, confirmed = event.get("at"), run.confirmed_at
    if at is None or confirmed is None or run.state is not ActionState.CONFIRMED:
        return False
    return confirmed + CLOCK_SLACK_SECONDS < at <= event["received_at"]
