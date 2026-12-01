"""What a pump-off the edge sent by itself changes in the stage records (design 6.3).

``runtime_auto.auto_step`` calls ``EdgePumpOffs.step`` every tick. It takes the edge's new
reports from the control service, which has recorded each one as a control event
``edge_pump_off`` (``control/pump_guard.py``); each report comes once. For a report whose
pump-off ended a run of the pump:

- a system intervention ``edge_pump_off`` (no operator) is recorded on the run's stage while that
  stage is live; detail ``request_id``, ``off_at`` (the edge's clock), ``sent`` and ``error``;
- when the edge did send it, a corrected ``partial`` task record is appended for the planned
  irrigation of that run (after the latest record with its ``irrigation_request_id``):
  ``ended_early_code="edge_pump_off"``, the same ``done_at``, and ``ran_seconds`` from the run's
  start to the edge's ``at`` when the edge's clock makes that plausible (not negative, and not
  after the server received the report); otherwise the earlier ``ran_seconds`` stays. Whoever
  started the run writes its record once the run ends, so the correction waits while the control
  service is irrigating and up to ``SETTLE_SECONDS`` after. With no record by then there is
  nothing to correct (a manual irrigation has none).

A report with no run of the pump behind it stays a control event, with a warning: an unreadable
log line (``sent`` None), a request with no run or one whose run changed nothing on the device
(an arm whose run never started), and a pump-off sent after the pump was confirmed off.
"""

import logging
from dataclasses import dataclass, replace
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.ids import new_id
from growbridge.archive.models import ActionRecord, Channel, TaskRecord
from growbridge.archive.store import Archive
from growbridge.control.device import changed_nothing
from growbridge.ports import ControlPort
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.store import LIVE_STATES

log = logging.getLogger(__name__)

KIND = "edge_pump_off"  # the intervention kind (and, written out, a corrected record's code)
OPERATOR = "system:edge-pump-off"  # who appends a corrected record
ENDED = "the edge switched the pump off when its session with the server ended"
SETTLE_SECONDS = 60.0  # how long a correction waits, after the run, for the run's record


@dataclass(frozen=True)
class _Waiting:
    run: ActionRecord
    event: dict[str, Any]
    since: float  # monotonic: when the run was last seen in flight, or the report came


class EdgePumpOffs:
    def __init__(
        self, workflow: WorkflowService, control: ControlPort, archive: Archive, clock: Clock
    ):
        self._workflow = workflow
        self._control = control
        self._archive = archive
        self._clock = clock
        self._waiting: tuple[_Waiting, ...] = ()

    async def step(self) -> None:
        for event in await self._control.take_edge_events():  # each comes once: never skip one
            try:
                self._take(event)
            except Exception:
                log.exception("could not apply the edge pump-off report %s", event)
        self._correct_waiting()

    def _take(self, event: dict[str, Any]) -> None:
        run = self._run_of(event)
        if run is None:
            log.warning("edge pump-off that ended no run, kept as a control event: %s", event)
            return
        self._intervene(run, event)
        if event["sent"] is True:
            self._waiting += (_Waiting(run, event, self._clock.monotonic()),)
        else:
            log.warning("edge pump-off for %s was not sent: %s", run.request_id, event["error"])

    def _run_of(self, event: dict[str, Any]) -> ActionRecord | None:
        """The run of the pump the report's pump-off belongs to, if it may have run at all."""
        request_id = event.get("request_id")
        if event.get("sent") is None or event.get("after_confirmed_off"):
            return None
        run = self._control.receipt(request_id) if isinstance(request_id, str) else None
        if run is None or run.channel is not Channel.PUMP or run.planned_level != 1:
            return None
        return None if changed_nothing(run.state, run.error, run.error_code) else run

    def _intervene(self, run: ActionRecord, event: dict[str, Any]) -> None:
        stage = self._workflow.active_stage()
        if stage is None or stage.stage_id != run.stage_id or stage.state not in LIVE_STATES:
            return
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
            try:
                if self._correct(item):
                    continue
            except Exception:
                log.exception("could not correct the task record of %s", item.run.request_id)
                continue
            if self._control.irrigating():
                still.append(replace(item, since=mono))
            elif mono - item.since < SETTLE_SECONDS:
                still.append(item)
            else:
                log.info("no task record to correct for the run %s", item.run.request_id)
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
        update = {
            "id": new_id("taskrec"),
            "outcome": "partial",
            "operator": OPERATOR,
            "recorded_at": self._clock.now(),
            "ran_seconds": latest.ran_seconds if ran is None else ran,
            "ended_early": ENDED,
            "ended_early_code": "edge_pump_off",
            "ended_early_params": {},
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
