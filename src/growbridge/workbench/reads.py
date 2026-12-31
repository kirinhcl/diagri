"""Read-only workbench routes for the browser console, under ``/wb``.

Operators only: no login is refused with ``session`` and a model role with ``model_role``. None of
these routes writes. The inbox gathers what waits for a person, at most ``INBOX_LIMIT`` items of
each kind, oldest first (alerts: most urgent first); a kind whose service is not mounted is simply
empty. Rounds and tasks are fetched with that limit and the number cut comes from a COUNT query.
A stage's readings are reused for 15 s per (stage, points, stage state), so the page's refresh
does not scan the whole stage window every time.
"""

import asyncio
import copy
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection
from dataclasses import asdict
from typing import Annotated, Any
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, Query

from growbridge.archive.clock import Clock
from growbridge.archive.readings import DEFAULT_POINTS, MAX_POINTS, bucketed_samples_in_thread
from growbridge.archive.store import Archive
from growbridge.compute.service import ComputeService
from growbridge.config import Settings
from growbridge.export.readiness import export_state
from growbridge.observer.alerts import Alert, AlertBook, awaits_reading
from growbridge.observer.device_notes import DeviceNotes
from growbridge.ports import Actor, ControlPort, Denied
from growbridge.workbench.autonomy import autonomy_view
from growbridge.workbench.device_notes import add_device_note_routes
from growbridge.workbench.environment import (
    add_environment_routes,
    powered_readings,
    resolve_device_target,
)
from growbridge.workbench.rounds import PathId, ProjectBudget
from growbridge.workbench.rulebook import add_rulebook_routes
from growbridge.workbench.scope import project_read, stage_read, visible_task
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.listing import (
    count_rounds_awaiting_choice,
    project_detail,
    project_summaries,
    rounds_awaiting_choice,
)
from growbridge.workflow.naming import STAGE_NAME_KEYS, project_name, round_names, stage_names
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState, TaskState
from growbridge.workflow.store import StageRow, WorkflowStore
from growbridge.workflow.tasks import TaskBoard

INBOX_LIMIT = 50
READINGS_CACHE_SECONDS = 15.0  # the stage page's refresh interval
READINGS_CACHE_SIZE = 64  # (stage, points) answers kept at most
SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}
PROJECT_LIMIT = 200
TASK_LIMIT = 100
Dependency = Callable[..., Awaitable[Actor]]
STAGE_KINDS = {
    StageState.PENDING_REVIEW: "stage_review",
    StageState.MANUAL: "stage_manual",
    StageState.RECOVERY_CHECK: "stage_recovery",
    StageState.PAUSED: "stage_paused",
}
ATTENTION_TASKS = (TaskState.NEEDS_ATTENTION, TaskState.NEEDS_REVIEW)
FINISHED_STAGES = (StageState.ENDED, StageState.STOPPED)


def _item(kind, ident, project_id, round_id, since, detail, names=None) -> dict[str, Any]:
    """An inbox item; ``names`` (project name, round number, ...) sit flat beside the ids."""
    return {
        "kind": kind,
        "id": ident,
        "project_id": project_id,
        "round_id": round_id,
        **(names or {}),
        "since": since,
        "detail": detail,
    }


def _by_age(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items.sort(key=lambda item: (item["since"] is not None, item["since"] or 0.0))
    return items


def _urgency(item: dict[str, Any]) -> tuple[bool, int, float]:
    """Alerts survive the cap by severity first (a mild unread alert never pushes out a critical one
    asked about again), then never-read before re-asked, then by how recently they were raised."""
    detail = item["detail"]
    severity = SEVERITY_RANK.get(detail["severity"], len(SEVERITY_RANK))
    return (severity, not detail["never_read"], -detail["last_at"])


def _cap(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """At most ``INBOX_LIMIT`` of each kind (oldest first; alerts most urgent first), the
    survivors oldest first, and how many items of each kind were cut."""
    kept: list[dict[str, Any]] = []
    truncated: dict[str, int] = {}
    for kind in sorted({item["kind"] for item in items}):
        of_kind = [item for item in items if item["kind"] == kind]
        ranked = sorted(of_kind, key=_urgency) if kind == "alert" else _by_age(list(of_kind))
        kept += ranked[:INBOX_LIMIT]
        if len(ranked) > INBOX_LIMIT:
            truncated[kind] = len(ranked) - INBOX_LIMIT
    return _by_age(kept), truncated


def _stage_items(workflow: WorkflowService, keep: Callable[[str], bool]) -> list[dict[str, Any]]:
    """Stages waiting for a person, of the projects ``keep`` accepts."""
    store = workflow.store
    found: list[dict[str, Any]] = []
    for state, kind in STAGE_KINDS.items():
        for row in (r for r in store.stages_in((state,)) if keep(r.project_id)):
            entered = store.entered(row.stage_id, state)
            since = entered["at"] if entered else row.state_at
            detail = {"state": state.value, "device_id": row.device_id}
            names = stage_names(store, row)
            found.append(
                _item(kind, row.stage_id, row.project_id, row.round_id, since, detail, names)
            )
    return found


def _choice_since(workflow: WorkflowService, row: dict[str, Any]) -> tuple[float, str]:
    """A round waits for a choice from when the stage named in ``awaiting_choice`` stopped. When
    that stage is gone or not stopped, the round's creation time is shown and labelled as such."""
    stage = workflow.store.find_stage(row["awaiting_choice"])
    if stage is not None and stage.state is StageState.STOPPED:
        return stage.state_at, "stage_stopped"
    return row["created_at"], "round_created"


def _round_items(workflow: WorkflowService, owner: str | None) -> list[dict[str, Any]]:
    items = []
    for row in rounds_awaiting_choice(workflow.store, INBOX_LIMIT, only_owner=owner):
        since, since_from = _choice_since(workflow, row)
        detail = {"awaiting_choice": row["awaiting_choice"], "since_from": since_from}
        round_id = row["round_id"]
        names = {**dict.fromkeys(STAGE_NAME_KEYS), **round_names(workflow.store, round_id)}
        items.append(
            _item("round_choice", round_id, row["project_id"], round_id, since, detail, names)
        )
    return items


def _catalog_items(workflow: WorkflowService, owner: str | None) -> list[dict[str, Any]]:
    """Each pending catalog proposal, for the one who confirms them (``owner`` None)."""
    if owner is not None:
        return []
    items = []
    for record in workflow.catalog_proposals.records():
        if record.state != "pending":
            continue
        proposal = record.proposal
        entry = proposal.entry
        detail = {"variable_id": entry.id, "label_en": entry.label_en, "label_zh": entry.label_zh}
        since, project_id = proposal.at, proposal.origin.project_id
        items.append(_item("catalog_proposal", proposal.id, project_id, None, since, detail))
    return items


def _alert_items(
    alerts: AlertBook | None, now: float, trusted: bool, keep: Callable[[Alert], bool]
) -> list[dict[str, Any]]:
    if alerts is None:
        return []
    items = [
        _item(
            "alert",
            alert.event_id,
            None,
            None,
            alert.first_at,
            {
                "alert_kind": alert.kind,
                "severity": alert.severity,
                "message": alert.message,
                "code": alert.code,
                "params": alert.params,
                "count": alert.count,
                "last_at": alert.last_at,
                "never_read": alert.read_at is None or alert.read_severity is None,
            },
        )
        for alert in alerts.open()
        if keep(alert)
        and awaits_reading(
            alert, now, trusted
        )  # unread, worse than when read, or read over a day ago
    ]
    return items


def _compute_items(
    compute: ComputeService | None, keep: Callable[[str], bool]
) -> list[dict[str, Any]]:
    if compute is None:
        return []
    return [
        _item("compute_stuck", job["attempt_id"], None, None, job["since"], dict(job))
        for job in compute.overview()["stuck"]
        if keep(job["task_id"])
    ]


def _task_items(
    tasks: TaskBoard | None, store: WorkflowStore, owner: str | None
) -> list[dict[str, Any]]:
    if tasks is None:
        return []
    found = tasks.in_states(ATTENTION_TASKS, INBOX_LIMIT, only_owner=owner)
    since = tasks.state_since([task.id for task in found])
    names = {ident: project_name(store, ident) for ident in {task.project_id for task in found}}
    return [
        _item(
            "task",
            task.id,
            task.project_id,
            None,
            since.get(task.id),
            {"question": task.question, "state": task.state.value, "owner_role": task.owner_role},
            {"project_name": names[task.project_id]},
        )
        for task in found
    ]


def _budget_view(budget: ProjectBudget | None, project_id: str) -> dict[str, Any] | None:
    if budget is None:
        return None
    try:
        calls, cost = budget.remaining(project_id)
    except Denied as refusal:
        if refusal.code == "budget":
            return None
        raise
    used = budget.usage(project_id)
    if used is None:
        return None
    return {
        "calls_left": calls,
        "cost_left": cost,
        "used_calls": used.used_calls,
        "used_cost": used.used_cost,
        "max_calls": used.max_calls,
        "max_cost": used.max_cost,
    }


def _stage(workflow: WorkflowService, stage_id: str) -> StageRow:
    row = workflow.store.find_stage(stage_id)
    if row is None:
        raise Denied(
            "state",
            f"unknown stage {stage_id}",
            reason="record_not_found",
            params={"record_kind": "stage", "record_id": stage_id},
        )
    return row


class InboxView:
    """What one caller's inbox keeps; everything when multi-user is off or for administrators."""

    def __init__(self, access: Access | None, actor: Actor, tasks: TaskBoard | None):
        self.access, self.actor, self.tasks = access, actor, tasks
        self.owner = None if access is None else access.owner_filter(actor)

    def project(self, project_id: str) -> bool:
        return self.access is None or self.access.sees_project(self.actor, project_id)

    def alert(self, alert: Alert) -> bool:
        return self.access is None or self.access.sees_alert(self.actor, alert)

    def task(self, task_id: str) -> bool:
        return visible_task(self.access, self.actor, self.tasks, task_id)


class ReadingsCache:
    """A stage's readings per key (stage, points and the stage state the answer depends on), reused
    for ``seconds`` of the injected monotonic clock: the stage page asks every 15 s, and each answer
    scans the whole stage window. At most ``size`` answers are kept; the one used least recently
    goes first. Callers get a copy, so none can change the shared entry.

    Callers of one key take turns, so pages that ask at once share one read. When a read fails or
    its caller is cancelled, nothing is kept and the next in turn reads for itself."""

    def __init__(
        self, clock: Clock, seconds: float = READINGS_CACHE_SECONDS, size: int = READINGS_CACHE_SIZE
    ):
        self.clock = clock
        self.seconds = seconds
        self.size = size
        self._entries: OrderedDict[tuple[Any, ...], tuple[float, dict[str, Any]]] = OrderedDict()
        # a lock lives only while a caller holds or awaits it
        self._turns: WeakValueDictionary[tuple[Any, ...], asyncio.Lock] = WeakValueDictionary()

    def __len__(self) -> int:
        return len(self._entries)

    async def get(
        self, key: tuple[Any, ...], compute: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        turn = self._turns.setdefault(key, asyncio.Lock())
        async with turn:
            now = self.clock.monotonic()
            kept = self._entries.get(key)
            if kept is not None and now - kept[0] < self.seconds:
                self._entries.move_to_end(key)
                return copy.deepcopy(kept[1])
            value = await compute()
            self._entries[key] = (now, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.size:
                self._entries.popitem(last=False)
            return copy.deepcopy(value)


def _empty_readings() -> dict[str, Any]:
    return {
        "samples": [],
        "window": None,
        "total_samples": 0,
        "flagged_total": 0,
        "downsampled": False,
    }


def add_read_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    archive: Archive,
    control: ControlPort,
    clock: Clock,
    *,
    tasks: TaskBoard | None = None,
    budget: ProjectBudget | None = None,
    alerts: AlertBook | None = None,
    compute: ComputeService | None = None,
    max_pump_seconds: float,
    access: Access | None = None,
    notes: DeviceNotes | None = None,
    device_id: str = "",
    local_devices: Collection[str] | None = None,
    settings: Settings | None = None,
) -> None:
    devices_known = tuple(local_devices) if local_devices is not None else (device_id,)
    _inbox_routes(router, operator, workflow, tasks, alerts, compute, clock, access)
    _project_routes(router, operator, workflow, tasks, budget, access, archive)
    _stage_read_routes(router, operator, workflow, archive, clock, access, control)
    environment = (router, operator, workflow, archive, control, clock, alerts, access)
    add_environment_routes(
        *environment,
        max_pump_seconds=max_pump_seconds,
        device_id=device_id,
        local_devices=devices_known,
        settings=settings,
    )
    add_device_note_routes(router, operator, notes, access, device_id, local_devices=devices_known)
    add_rulebook_routes(router, operator, workflow)

    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/safety")
    async def safety(
        actor: Operator,
        greenhouse_id: str | None = None,
        target_device_id: Annotated[str | None, Query(alias="device_id")] = None,
    ):
        target, _ = resolve_device_target(
            actor,
            access,
            device_id,
            devices_known,
            greenhouse_id=greenhouse_id,
            device_id=target_device_id,
            settings=settings,
            require_lock=True,
        )
        dev_control = workflow.control_for(target)
        config = dev_control.safety()
        return {
            "safety": None if config is None else config.model_dump(mode="json"),
            # also when nothing is in force (after a recovery): a new set must go above it
            "highest_version": dev_control.highest_safety_version(),
        }


def _inbox_routes(router, operator, workflow, tasks, alerts, compute, clock, access=None) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/inbox")
    async def inbox(actor: Operator):
        """Each kind is filtered to what the caller may see before it is capped or counted."""
        view = InboxView(access, actor, tasks)
        kept, truncated = _cap(
            _stage_items(workflow, view.project)
            + _alert_items(alerts, clock.now(), clock.synced, view.alert)
            + _compute_items(compute, view.task)
            + _catalog_items(workflow, view.owner)
        )
        fetched = {
            "round_choice": _round_items(workflow, view.owner),
            "task": _task_items(tasks, workflow.store, view.owner),
        }
        counts = {
            "round_choice": count_rounds_awaiting_choice(workflow.store, only_owner=view.owner),
            "task": 0
            if tasks is None
            else tasks.count_in_states(ATTENTION_TASKS, only_owner=view.owner),
        }
        for kind, items in fetched.items():
            kept += items
            if counts[kind] > INBOX_LIMIT:
                truncated[kind] = counts[kind] - INBOX_LIMIT
        return {"items": _by_age(kept), "truncated": truncated}


def _with_export(store, archive, detail: dict) -> dict:
    """Each round's export state from table lookups only, and whether any round can export."""
    rounds = [
        {**row, "export": export_state(store, archive, row["round_id"]).model_dump(mode="json")}
        for row in detail["rounds"]
    ]
    ready = any(row["export"]["ready"] for row in rounds)
    return {**detail, "rounds": rounds, "export_ready": ready}


def _project_routes(router, operator, workflow, tasks, budget, access=None, archive=None) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/projects")
    async def projects(actor: Operator):
        owner = None if access is None else access.owner_filter(actor)
        return {"projects": project_summaries(workflow.store, PROJECT_LIMIT, only_owner=owner)}

    @router.get("/projects/{project_id}")
    async def project(project_id: PathId, actor: Operator):
        unknown = denials.unknown("project", project_id)
        project_read(access, actor, project_id, lambda: unknown)
        detail = project_detail(workflow.store, project_id, workflow.checks)
        if detail is None:
            raise Denied(
                "state",
                f"unknown project {project_id}",
                reason="record_not_found",
                params={"record_kind": "project", "record_id": project_id},
            )
        listed = () if tasks is None else tasks.list(project_id)[:TASK_LIMIT]
        waiting = {} if tasks is None else tasks.waiting_for(listed)
        switch = {}  # left out where the deployment has no such switch
        if workflow.autonomy is not None:
            switch = {"autonomy": autonomy_view(workflow.autonomy, project_id, actor)}
        return {
            **_with_export(workflow.store, archive, detail),
            **switch,
            "budget": _budget_view(budget, project_id),
            "tasks": [
                {
                    **task.model_dump(mode="json"),
                    "waiting_for": [asdict(w) for w in waiting.get(task.id, ())],
                }
                for task in listed
            ],
        }


def _stage_read_routes(
    router, operator, workflow, archive, clock, access=None, control=None
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    cache = ReadingsCache(clock)

    def _visible(stage_id: str, actor: Actor) -> StageRow:
        stage_read(access, actor, stage_id, lambda: denials.unknown("stage", stage_id))
        return _stage(workflow, stage_id)

    @router.get("/stages/{stage_id}/readings")
    async def readings(
        stage_id: PathId,
        actor: Operator,
        points: Annotated[int, Query(ge=2, le=MAX_POINTS)] = DEFAULT_POINTS,
    ):
        row = _visible(stage_id, actor)
        if row.started_at is None:
            return _empty_readings()
        started_at = row.started_at
        end = row.state_at if row.state in FINISHED_STAGES else clock.now()

        async def compute() -> dict[str, Any]:
            window = (row.experiment_id, started_at, end, points)
            found = await bucketed_samples_in_thread(archive, *window)
            dev_control = workflow.control_for(row.device_id) if row.device_id else control
            outlet = None if dev_control is None else dev_control.capabilities().light_power_outlet
            return powered_readings(found, outlet)

        # The key holds all that the window depends on: an answer read while the stage changed
        # state stays under the old state, and the next request reads the new window.
        key = (stage_id, points, row.state, row.state_at, started_at, row.experiment_id)
        answer = await cache.get(key, compute)
        _visible(stage_id, actor)  # the stage may have been hidden from the caller meanwhile
        return answer

    @router.get("/stages/{stage_id}/measurements")
    async def measurements(stage_id: PathId, actor: Operator):
        row = _visible(stage_id, actor)
        found = archive.measurements(row.experiment_id, include_corrected=True)
        return {"measurements": [record.model_dump(mode="json") for record in found]}

    @router.get("/stages/{stage_id}/history")
    async def history(stage_id: PathId, actor: Operator):
        row = _visible(stage_id, actor)
        mine = [
            entry
            for entry in workflow.store.interventions(row.experiment_id)
            if entry["stage_id"] == stage_id
        ]
        return {"history": workflow.store.history(stage_id), "interventions": mine}
