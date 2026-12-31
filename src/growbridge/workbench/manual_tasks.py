"""The manual tasks of a stage: what is due, what was done, and the planned irrigation.

- ``GET /wb/stages/{stage_id}/manual-tasks`` lists each daily occurrence the run sheet plans in
  the stage window, with its state, its deadline (``deadline_at``) and the record that counts.
- ``POST /wb/stages/{stage_id}/manual-tasks`` records that an occurrence was done (at a stated
  time, never in the future) or skipped. Records are appended; the latest one counts.
- ``POST /wb/stages/{stage_id}/manual-tasks/irrigate`` runs a planned irrigation (an irrigation
  task with ``seconds``) and records it: done for a full confirmed run, partial (with the
  seconds it ran and why) for one cut short or not confirmed. It is started by a person on the
  LAN entry, like every irrigation, but under the stage right: the stage keeps running and no
  takeover (an intervention) is needed. The control service applies all the irrigation checks:
  the pump time limit, the cooldown, the interlock, and the switch-off that always runs. The
  pump runs at most once per occurrence (``irrigation_run.py``, shared with the automatic run):
  the request id is derived from the occurrence, so a retry after a lost answer gets the first
  run back instead of starting the pump again. An occurrence the system did not run
  (``not_run``) may still be run here while its deadline allows (a task that may be made up).
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import Field

from growbridge.archive.clock import Clock
from growbridge.archive.models import TaskRecord
from growbridge.archive.store import Archive
from growbridge.irrigation_run import MAX_ATTEMPTS as MAX_ATTEMPTS  # re-exported
from growbridge.irrigation_run import add_record, run_planned_irrigation
from growbridge.irrigation_run import planned_request_id as planned_request_id  # re-exported
from growbridge.planning import manual_tasks
from growbridge.ports import Actor, ControlPort, Denied, StageRuntime
from growbridge.workbench.common import Body
from growbridge.workbench.scope import stage_read, stage_write
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState


class TaskOutcome(Body):
    task_id: str = Field(min_length=1, max_length=100)
    due_at: float
    outcome: Literal["done", "skipped"]
    done_at: float | None = None  # when it was done; default now (only for "done")
    note: str = Field(default="", max_length=200)


class PlannedIrrigation(Body):
    task_id: str = Field(min_length=1, max_length=100)
    due_at: float
    note: str = Field(default="", max_length=200)


def _window(stage: StageRuntime) -> tuple[float, float]:
    """The stage's actual window, as its snapshot uses it (``StageRuntime.window_end``)."""
    end = stage.window_end()
    if stage.started_at is None or end is None:
        raise Denied(
            "state",
            "the stage has not started; no manual task is due yet",
            reason="stage_not_started",
            params={"stage_id": stage.stage_id},
        )
    return stage.started_at, end


def _occurrence(
    workflow: WorkflowService, stage_id: str, task_id: str, due_at: float
) -> tuple[StageRuntime, manual_tasks.Occurrence]:
    stage = workflow.stage(stage_id)
    start, end = _window(stage)
    wanted = manual_tasks.key(task_id, due_at)
    for item in manual_tasks.occurrences(stage.run_sheet, start, end):
        if manual_tasks.key(item.task_id, item.due_at) == wanted:
            return stage, item
    raise Denied(
        "scope",
        f"the run sheet plans no task {task_id} due at that time",
        reason="no_such_occurrence",
        params={"task_id": task_id, "due_at": due_at},
    )


def _due(item: manual_tasks.Occurrence, now: float) -> None:
    opens_at = item.due_at - manual_tasks.EARLY_SECONDS
    if now < opens_at:
        raise Denied(
            "state",
            "this task is not due yet",
            reason="manual_task_not_due",
            params={"task_id": item.task_id, "due_at": item.due_at, "opens_at": opens_at},
        )


def _check_irrigation(archive: Archive, stage: StageRuntime, item, now: float) -> None:
    """The pump runs at most once per occurrence (a later "skipped" record does not undo a run),
    never after the occurrence's deadline, and not for an occurrence already done."""
    start, end = _window(stage)
    deadline_at = manual_tasks.deadline(item, end)
    if now > deadline_at:
        raise Denied(
            "state",
            "this irrigation is past its deadline",
            reason="irrigation_past_deadline",
            params={"task_id": item.task_id, "due_at": item.due_at, "deadline_at": deadline_at},
        )
    which = {"task_id": item.task_id, "due_at": item.due_at}
    wanted = manual_tasks.key(item.task_id, item.due_at)
    records = archive.task_records(stage.experiment_id, start, end)
    mine = [r for r in records if manual_tasks.key(r.task_id, r.due_at) == wanted]
    if any(record.irrigation_request_id is not None for record in mine):
        raise Denied(
            "state",
            "the pump already ran, or may have, for this irrigation",
            reason="irrigation_already_ran",
            params=which,
        )
    if _current(archive, stage, item, now)["status"] in ("done", "late"):
        raise Denied(
            "state",
            "this irrigation is already recorded as done",
            reason="irrigation_already_done",
            params=which,
        )


def _row(item, record: TaskRecord | None, state: str, end: float) -> dict:
    return {
        **item.model_dump(mode="json"),
        "deadline_at": manual_tasks.deadline(item, end),  # a run or an on-time record until then
        "status": state,
        "record": None if record is None else record.model_dump(mode="json"),
    }


def _current(archive: Archive, stage: StageRuntime, item, now: float) -> dict:
    start, end = _window(stage)
    records = archive.task_records(stage.experiment_id, start, end)
    ((_, record, state),) = manual_tasks.statuses([item], records, now, end)
    return _row(item, record, state, end)


def add_manual_task_routes(
    router: APIRouter,
    operator,
    on_site,
    workflow: WorkflowService,
    archive: Archive,
    control: ControlPort,
    clock: Clock,
    access: Access | None = None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    OnSite = Annotated[Actor, Depends(on_site)]  # noqa: N806

    @router.get("/stages/{stage_id}/manual-tasks")
    async def list_tasks(stage_id: str, actor: Operator):
        stage_read(access, actor, stage_id, lambda: denials.unknown("stage", stage_id))
        stage = workflow.stage(stage_id)
        body = {
            "stage_id": stage.stage_id,
            "stage_state": stage.state.value,
            "timezone": stage.run_sheet.timezone,
            "on_time_seconds": manual_tasks.ON_TIME_SECONDS,
            "early_seconds": manual_tasks.EARLY_SECONDS,
            "now": clock.now(),
            "occurrences": [],
        }
        if stage.started_at is None:
            return body
        start, end = _window(stage)
        items = manual_tasks.occurrences(stage.run_sheet, start, end)
        records = archive.task_records(stage.experiment_id, start, end)
        rows = manual_tasks.statuses(items, records, body["now"], end)
        body["occurrences"] = [_row(item, record, state, end) for item, record, state in rows]
        return body

    @router.post("/stages/{stage_id}/manual-tasks")
    async def record_task(stage_id: str, body: TaskOutcome, actor: Operator):
        stage_write(access, actor, stage_id)
        stage, item = _occurrence(workflow, stage_id, body.task_id, body.due_at)
        now = clock.now()
        _due(item, now)
        done_at = None
        if body.outcome == "done":
            done_at = now if body.done_at is None else body.done_at
            if done_at > now or done_at < item.due_at - manual_tasks.EARLY_SECONDS:
                raise Denied(
                    "param",
                    "done_at must be in the past and at most an hour before the task",
                    reason="done_at_window",
                    params={"window_seconds": manual_tasks.EARLY_SECONDS},
                )
        elif body.done_at is not None:
            raise Denied("param", "a skipped task has no done_at", reason="skipped_has_time")
        add_record(
            archive,
            stage,
            item,
            actor.id,
            now,
            outcome=body.outcome,
            done_at=done_at,
            note=body.note.strip(),
        )
        return _current(archive, stage, item, now)

    @router.post("/stages/{stage_id}/manual-tasks/irrigate")
    async def irrigate(stage_id: str, body: PlannedIrrigation, actor: OnSite):
        stage_write(access, actor, stage_id)
        stage, item = _occurrence(workflow, stage_id, body.task_id, body.due_at)
        if item.kind != "irrigation" or item.seconds is None:
            raise Denied(
                "scope",
                "this task is not a planned irrigation (it has no seconds)",
                reason="not_irrigation",
                params={"task_id": item.task_id},
            )
        if stage.state is not StageState.RUNNING or stage.right_number is None:
            raise Denied(
                "state",
                "a planned irrigation runs only while the stage is running",
                reason="irrigation_stage_not_running",
                params={"stage_id": stage.stage_id, "state": stage.state.value},
            )
        now = clock.now()
        _due(item, now)
        _check_irrigation(archive, stage, item, now)
        note = body.note.strip()
        target_control = workflow.control_for(stage.run_sheet.device_id)
        run = await run_planned_irrigation(
            target_control, archive, stage, item, actor.id, clock, note
        )
        task = None
        if run.record is not None:
            task = _current(archive, stage, item, run.record.recorded_at)
        return {"action": run.action.model_dump(mode="json"), "task": task}
