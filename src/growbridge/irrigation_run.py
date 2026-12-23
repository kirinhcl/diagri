"""One planned irrigation: the pump runs at most once per occurrence, and the run is recorded.

A person's "start watering" on the stage page (``workbench/manual_tasks.py``) and the automatic
run (``auto_irrigation.py``) both go through ``run_planned_irrigation``. The request id is derived
from the occurrence, so a retry after a lost answer, a restart mid-run, or a person pressing the
button for an occurrence the system has already run gets that run back instead of starting the
pump again. The control service applies every irrigation check: the pump time limit, the
cooldown, the interlock, the edge guard, and the switch-off that always runs.
"""

from typing import NamedTuple

from growbridge.archive.clock import Clock
from growbridge.archive.ids import content_digest, new_id
from growbridge.archive.models import ActionRecord, ActionState, Channel, TaskRecord
from growbridge.archive.store import Archive
from growbridge.control.device import changed_nothing
from growbridge.planning.manual_tasks import ON_TIME_SECONDS, Occurrence
from growbridge.ports import ActionRequest, ControlPort, Denied, StageRuntime

MAX_ATTEMPTS = 5  # attempts of one occurrence that changed nothing on the device


class PlannedRun(NamedTuple):
    action: ActionRecord  # the occurrence's run, or the attempt that certainly changed nothing
    record: TaskRecord | None  # its task record; None when it changed nothing on the device


def planned_request_id(stage_id: str, task_id: str, due_at: float, attempt: int) -> str:
    """The request id of one attempt of a planned irrigation, the same on every retry."""
    key = content_digest({"stage": stage_id, "task": task_id, "due": round(due_at)})
    return f"planned-{key[:32]}-{attempt}"


def earlier_run(control: ControlPort, stage_id: str, item: Occurrence) -> ActionRecord | None:
    """The occurrence's run if an attempt of it may have changed the device; None otherwise."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        found = control.receipt(planned_request_id(stage_id, item.task_id, item.due_at, attempt))
        if found is None:
            return None
        if not changed_nothing(found.state, found.error, found.error_code):
            return found
    return None


def stopped_by_pump_off(control: ControlPort, stage_id: str, item: Occurrence) -> bool:
    """An operator pressed "pump off" while the occurrence was due (from its due time to the end
    of its on-time window), whether or not a run of it was accepted, or a pump-off command ended
    an attempt of it before its pump started; and no attempt of it may have changed the device:
    the system then does not start it again."""
    stopped = control.operator_pressed_pump_off(item.due_at, item.due_at + ON_TIME_SECONDS)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request_id = planned_request_id(stage_id, item.task_id, item.due_at, attempt)
        found = control.receipt(request_id)
        if found is not None and not changed_nothing(found.state, found.error, found.error_code):
            return False  # the occurrence's run
        stopped = stopped or control.ended_by_pump_off(request_id)
        if found is None:  # the last attempt: ended while the edge armed, it has no receipt
            break
    return stopped


async def run_once(control: ControlPort, request: ActionRequest, item: Occurrence) -> ActionRecord:
    """Run the occurrence's pump cycle at most once. An attempt that certainly changed nothing
    on the device (refused before sending, voided, not sent, rejected) makes way for the next;
    any other is the occurrence's run, returned instead of starting the pump again."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request_id = planned_request_id(request.stage_id or "", item.task_id, item.due_at, attempt)
        earlier = control.receipt(request_id)
        if earlier is None:
            attempt_request = request.model_copy(update={"request_id": request_id})
            return await control.irrigate(attempt_request, item.seconds, planned=True)
        if not changed_nothing(earlier.state, earlier.error, earlier.error_code):
            return earlier
    raise Denied(
        "state",
        f"{MAX_ATTEMPTS} attempts of this irrigation never reached the device",
        reason="irrigation_attempts_exhausted",
        params={"task_id": item.task_id, "stage_id": request.stage_id, "attempts": MAX_ATTEMPTS},
    )


def ran(action: ActionRecord) -> dict | None:
    """The task record a planned run leaves: done for a full confirmed run, partial for one cut
    short or not confirmed, nothing when it certainly changed nothing on the device. A pump not
    confirmed off may still be on, held by the interlock: that is the end's code, before an early
    end's own code or "not confirmed"."""
    if changed_nothing(action.state, action.error, action.error_code):
        return None
    if action.state is ActionState.CONFIRMED and action.ended_early is None:
        return {"outcome": "done", "ran_seconds": action.ran_seconds}
    why = f"the run was not confirmed ({action.state.value}): {action.error or 'no detail'}"
    if action.error_code == "pump_off_unconfirmed":  # the receipt code of the same name
        return {
            "outcome": "partial",
            "ran_seconds": action.ran_seconds,
            "ended_early": action.ended_early or why,
            "ended_early_code": "pump_off_unconfirmed",
            "ended_early_params": {},
        }
    if action.ended_early:
        return {
            "outcome": "partial",
            "ran_seconds": action.ran_seconds,
            "ended_early": action.ended_early,
            "ended_early_code": action.ended_early_code or "other",
            "ended_early_params": action.ended_early_params,
        }
    return {
        "outcome": "partial",
        "ran_seconds": action.ran_seconds,
        "ended_early": why,
        "ended_early_code": "not_confirmed",
        "ended_early_params": {"action_state": action.state.value},
    }


def add_record(
    archive: Archive, stage: StageRuntime, item: Occurrence, operator: str, now: float, **fields
) -> TaskRecord:
    """Append a task record of the occurrence; the latest one counts."""
    record = TaskRecord(
        id=new_id("taskrec"),
        experiment_id=stage.experiment_id,
        stage_id=stage.stage_id,
        task_id=item.task_id,
        kind=item.kind,
        due_at=item.due_at,
        operator=operator,
        recorded_at=now,
        **fields,
    )
    archive.add_task_record(record)
    return record


def record_run(
    archive: Archive,
    stage: StageRuntime,
    item: Occurrence,
    operator: str,
    action: ActionRecord,
    now: float,
    note: str = "",
) -> TaskRecord | None:
    """The run's record (done or partial), or None when it changed nothing on the device."""
    fields = ran(action)
    if fields is None:
        return None
    ran_at = min(now, action.sent_at or now)  # a retry records the earlier run's time
    link = {"note": note, "irrigation_request_id": action.request_id}
    return add_record(archive, stage, item, operator, now, done_at=ran_at, **link, **fields)


async def run_planned_irrigation(
    control: ControlPort,
    archive: Archive,
    stage: StageRuntime,
    item: Occurrence,
    operator: str,
    clock: Clock,
    note: str = "",
    *,
    trigger: str | None = None,
) -> PlannedRun:
    """Run the occurrence's pump cycle under the stage right (at most once) and record it.

    The caller has checked that the stage runs and the occurrence may still run; the control
    service refuses with ``Denied`` whatever else does not hold. The record is written once the
    run has ended, at that time, by ``operator``. ``trigger`` defaults to the person's wording."""
    if stage.right_number is None:
        raise Denied(
            "state",
            "a planned irrigation runs only while the stage is running",
            reason="irrigation_stage_not_running",
            params={"stage_id": stage.stage_id, "state": stage.state.value},
        )
    request = ActionRequest(
        request_id=planned_request_id(stage.stage_id, item.task_id, item.due_at, 1),
        right_number=stage.right_number,
        channel=Channel.PUMP,
        level=1,
        trigger=trigger or f"planned irrigation {item.task_id}" + (f": {note}" if note else ""),
        experiment_id=stage.experiment_id,
        stage_id=stage.stage_id,
        operator=operator,
    )
    action = await run_once(control, request, item)
    record = record_run(archive, stage, item, operator, action, clock.now(), note)
    return PlannedRun(action, record)
