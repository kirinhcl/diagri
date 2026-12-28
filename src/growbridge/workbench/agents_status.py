"""Zero-token bot status cards for a project (GET /wb/projects/{project_id}/agents).

Every status card is computed purely in Python from the task board, conversation log, budget,
workflow store, and greenhouse locks—never by calling a model. Strict operator authentication and
multi-user project/chamber isolation apply: another operator's project is indistinguishable from a
missing one, and model role tokens are refused.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from growbridge.agents.conversation import ConversationLog
from growbridge.archive.clock import Clock
from growbridge.archive.models import ResearchTask
from growbridge.archive.store import Archive
from growbridge.ports import Actor, ControlPort, Denied
from growbridge.workbench.environment import latest_reading
from growbridge.workbench.events import WorkbenchEventStore
from growbridge.workbench.rounds import PathId, ProjectBudget
from growbridge.workbench.scope import project_read
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.naming import project_name
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState, TaskState
from growbridge.workflow.store import StageRow
from growbridge.workflow.tasks import TaskBoard

Dependency = Callable[..., Awaitable[Actor]]

# Canonical roles: the classic 5 roles active today plus the 3 specialist roles from research-8.
CLASSIC_ROLES: tuple[str, ...] = (
    "orchestrator",
    "planner",
    "researcher",
    "auditor",
    "literature",
)
EXTENDED_ROLES: tuple[str, ...] = (
    "climate",
    "phenotyping",
    "coordinator",
)
CHAMBER_RIGHT_ROLES = frozenset({"climate"})

ACTIVE_TASK_STATES = frozenset(
    {
        TaskState.IN_PROGRESS,
        TaskState.REMOTE_QUEUED,
        TaskState.COMPUTING,
        TaskState.FETCHING,
    }
)
WORKING_DIRECT_STATES = frozenset({TaskState.COMPUTING, TaskState.FETCHING})
INTERRUPTED_STATES = frozenset({TaskState.NEEDS_ATTENTION, TaskState.RECONCILE})
REVIEW_STATES = frozenset({TaskState.NEEDS_REVIEW})

# Priority order when picking the representative stage for a chamber: live/active states first so
# a running or manually taken-over stage is never shadowed by a newer pending or stopped stage.
STAGE_PRIORITY: dict[StageState, int] = {
    StageState.RUNNING: 0,
    StageState.MANUAL: 1,
    StageState.RECOVERY_CHECK: 2,
    StageState.PAUSED: 3,
    StageState.PENDING_REVIEW: 4,
    StageState.STOPPED: 5,
    StageState.ENDED: 6,
}

RECENT_ACTION_LIMIT = 3
ACTION_SUMMARY_CHARS = 160
CONVERSATION_SCAN_LIMIT = 500


def _clip(text: str, limit: int = ACTION_SUMMARY_CHARS) -> str:
    cleaned = " ".join(str(text).split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _budget_snapshot(budget: ProjectBudget | None, project_id: str) -> dict[str, Any] | None:
    if budget is None:
        return None
    try:
        calls_left, cost_left = budget.remaining(project_id)
    except Denied as refusal:
        if refusal.code == "budget":
            return None
        raise
    usage = budget.usage(project_id)
    if usage is None:
        return None
    return {
        "calls_left": calls_left,
        "cost_left": cost_left,
        "used_calls": usage.used_calls,
        "used_cost": usage.used_cost,
        "max_calls": usage.max_calls,
        "max_cost": usage.max_cost,
    }


def _budget_blocked(budget: ProjectBudget | None, snapshot: dict[str, Any] | None) -> bool:
    """Whether model calls for this project are blocked by an unset or exhausted budget."""
    if budget is None:
        return False
    if snapshot is None:
        return True
    return snapshot["calls_left"] <= 0 or snapshot["cost_left"] <= 0


def _project_stages_by_device(workflow: WorkflowService, project_id: str) -> dict[str, StageRow]:
    """Representative stage per device for ``project_id``, preferring active stages over ended."""
    store = workflow.store
    # Public API for live/review stages first.
    live_states = (
        StageState.RUNNING,
        StageState.MANUAL,
        StageState.RECOVERY_CHECK,
        StageState.PAUSED,
        StageState.PENDING_REVIEW,
    )
    candidates: list[StageRow] = [
        row for row in store.stages_in(live_states) if row.project_id == project_id
    ]
    # Also include finished stages of this project via public find_stage lookup.
    seen_ids = {row.stage_id for row in candidates}
    id_rows = store.db.query(
        "SELECT stage_id FROM wf_stages WHERE project_id = ? ORDER BY rowid DESC",
        (project_id,),
    )
    for rec in id_rows:
        stage_id = rec["stage_id"]
        if stage_id in seen_ids:
            continue
        stage = store.find_stage(stage_id)
        if stage is not None:
            candidates.append(stage)
            seen_ids.add(stage_id)

    best: dict[str, StageRow] = {}
    for stage in candidates:
        device_id = stage.device_id
        if not device_id:
            continue
        current = best.get(device_id)
        if current is None:
            best[device_id] = stage
            continue
        new_rank = STAGE_PRIORITY.get(stage.state, len(STAGE_PRIORITY))
        old_rank = STAGE_PRIORITY.get(current.state, len(STAGE_PRIORITY))
        if new_rank < old_rank or (new_rank == old_rank and stage.state_at > current.state_at):
            best[device_id] = stage
    return best


def _control_mode(stage: StageRow | None) -> str:
    if stage is None:
        return "idle"
    if stage.state is StageState.MANUAL:
        return "manual"
    if stage.state is StageState.RUNNING:
        return "stage"
    if stage.state in (
        StageState.PAUSED,
        StageState.RECOVERY_CHECK,
        StageState.PENDING_REVIEW,
    ):
        return stage.state.value
    return "idle"


def _visible_chambers(
    workflow: WorkflowService,
    archive: Archive,
    control: ControlPort,
    clock: Clock,
    actor: Actor,
    project_id: str,
    access: Access | None,
    locks: GreenhouseLocks | None,
    local_device: str,
) -> list[dict[str, Any]]:
    """Chambers associated with this project or held by the caller, strictly access-filtered."""
    stage_by_device = _project_stages_by_device(workflow, project_id)

    device_meta: dict[str, dict[str, Any]] = {}
    if locks is not None:
        for row in locks.overview():
            device_id = row["device_id"]
            if access is None or access.sees_device(actor, device_id):
                device_meta[device_id] = {
                    "greenhouse_id": row["id"],
                    "name": row["name"],
                    "held": row["holder"] == actor.id,
                    "locked_at": row["locked_at"],
                }

    candidate_devices: list[str] = []
    for device_id in stage_by_device:
        if access is None or access.sees_device(actor, device_id):
            if device_id not in candidate_devices:
                candidate_devices.append(device_id)
    for device_id, meta in device_meta.items():
        if meta["held"] and device_id not in candidate_devices:
            candidate_devices.append(device_id)
    if not candidate_devices and local_device:
        if access is None or access.sees_device(actor, local_device):
            candidate_devices.append(local_device)

    now = clock.now()
    caps = control.capabilities()
    local_sample: dict[str, Any] | None = None
    if local_device in candidate_devices:
        raw_latest = latest_reading(archive, caps.outlets, now, caps.light_power_outlet)
        if raw_latest is not None:
            if access is None or access.is_admin(actor):
                local_sample = raw_latest
            else:
                # Fail closed: require a recorded lock timestamp at or before the sample.
                locked_at = access.locks.locked_at(local_device)
                if locked_at is not None and raw_latest["timestamp"] >= locked_at:
                    experiment_id = raw_latest.get("experiment_id")
                    if experiment_id is not None:
                        exp_projects = workflow.store.projects_of_experiment(experiment_id)
                        if not any(access.sees_project(actor, pid) for pid in exp_projects):
                            raw_latest = {**raw_latest, "experiment_id": None}
                    local_sample = raw_latest

    chambers: list[dict[str, Any]] = []
    for device_id in candidate_devices:
        meta = device_meta.get(device_id, {})
        stage = stage_by_device.get(device_id)
        chambers.append(
            {
                "device_id": device_id,
                "greenhouse_id": meta.get("greenhouse_id"),
                "name": meta.get("name") or device_id,
                "stage_id": None if stage is None else stage.stage_id,
                "stage_state": None if stage is None else stage.state.value,
                "control_mode": _control_mode(stage),
                "has_agent_write_right": False,
                "latest": local_sample if device_id == local_device else None,
            }
        )
    return chambers


def _recent_actions_by_role(
    conversation: ConversationLog | None, project_id: str
) -> dict[str, list[dict[str, Any]]]:
    """Newest ``RECENT_ACTION_LIMIT`` actions per role from the tail of the conversation log."""
    if conversation is None:
        return {}
    entries = conversation.recent(
        project_id,
        ("tool", "reply", "status"),
        CONVERSATION_SCAN_LIMIT,
        skip_roles=("user",),
    )
    by_role: dict[str, list[dict[str, Any]]] = {}
    for entry in reversed(entries):
        bucket = by_role.setdefault(entry.role, [])
        if len(bucket) >= RECENT_ACTION_LIMIT:
            continue
        bucket.append(
            {
                "seq": entry.seq,
                "kind": entry.kind,
                "summary": _clip(entry.text),
                "at": entry.at,
                "task_id": entry.task_id,
                "is_error": bool((entry.detail or {}).get("is_error", False)),
            }
        )
    return by_role


def _task_card_view(task: ResearchTask, started_at: float | None) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "question": _clip(task.question, 200),
        "state": task.state.value,
        "started_at": started_at,
        "deadline": task.deadline,
    }


def _build_role_card(
    role: str,
    *,
    role_tasks: list[ResearchTask],
    waiting_map: dict[str, tuple[Any, ...]],
    ready_order: dict[str, int],
    state_since: dict[str, float],
    recent_actions: list[dict[str, Any]],
    budget_view: dict[str, Any] | None,
    budget_blocked: bool,
    chamber_ids: list[str],
) -> dict[str, Any]:
    is_classic = role in CLASSIC_ROLES
    enabled = is_classic or bool(role_tasks) or bool(recent_actions)

    in_progress = [t for t in role_tasks if t.state is TaskState.IN_PROGRESS]
    direct_working = [t for t in role_tasks if t.state in WORKING_DIRECT_STATES]
    remote_queued = [t for t in role_tasks if t.state is TaskState.REMOTE_QUEUED]
    interrupted = [t for t in role_tasks if t.state in INTERRUPTED_STATES]
    review = [t for t in role_tasks if t.state in REVIEW_STATES]
    done = [t for t in role_tasks if t.state in (TaskState.DONE, TaskState.ENDED)]

    ready_in_progress = [t for t in in_progress if not waiting_map.get(t.id)]
    blocked_in_progress = [t for t in in_progress if waiting_map.get(t.id)]

    queue_position: int | None = None
    current_task: ResearchTask | None = None

    if not enabled:
        state = "off"
    elif direct_working:
        state = "working"
        current_task = direct_working[0]
    elif ready_in_progress:
        head = min(ready_in_progress, key=lambda t: ready_order.get(t.id, 10**9))
        pos = ready_order.get(head.id, 0)
        current_task = head
        if budget_blocked:
            state = "waiting"
        elif pos == 0:
            state = "working"
        else:
            state = "queued"
            queue_position = pos
    elif remote_queued:
        state = "queued"
        current_task = remote_queued[0]
        queue_position = 1
    elif interrupted:
        state = "interrupted"
        current_task = interrupted[0]
    elif review or blocked_in_progress:
        state = "waiting"
        current_task = review[0] if review else blocked_in_progress[0]
    else:
        state = "idle"

    started_at: float | None = None
    if current_task is not None:
        started_at = state_since.get(current_task.id)
        if started_at is None:
            matching = [a["at"] for a in recent_actions if a["task_id"] == current_task.id]
            if matching:
                started_at = min(matching)

    last_activity_at: float | None = None
    candidates = [a["at"] for a in recent_actions]
    candidates += [state_since[t.id] for t in role_tasks if t.id in state_since]
    if candidates:
        last_activity_at = max(candidates)

    attention_count = len(interrupted)
    review_count = len(review)
    questions_count = attention_count + review_count

    role_chambers = (
        chamber_ids if role in ("orchestrator", "climate", "phenotyping", "coordinator") else []
    )

    return {
        "role": role,
        "is_lead": role == "orchestrator",
        "enabled": enabled,
        "state": state,
        "queue_position": queue_position,
        "current_task": (
            None if current_task is None else _task_card_view(current_task, started_at)
        ),
        "started_at": started_at,
        "budget_used": (
            None
            if budget_view is None
            else {
                "used_calls": budget_view["used_calls"],
                "used_cost": budget_view["used_cost"],
                "max_calls": budget_view["max_calls"],
                "max_cost": budget_view["max_cost"],
            }
        ),
        "chambers": role_chambers,
        "has_agent_write_right": False,
        "holds_chamber_right": role in CHAMBER_RIGHT_ROLES,
        "recent_actions": recent_actions,
        "pending": {
            "out_of_scope_actions": 0,
            "protocol_deviations": 0,
            "questions": questions_count,
            "attention_tasks": attention_count,
            "review_tasks": review_count,
            "total": questions_count,
        },
        "task_counts": {
            "in_progress": len(ready_in_progress) + len(direct_working) + len(remote_queued),
            "waiting": len(blocked_in_progress) + review_count,
            "done": len(done),
            "needs_attention": attention_count,
            "needs_review": review_count,
        },
        "last_activity_at": last_activity_at,
    }


def compute_project_agents(
    workflow: WorkflowService,
    archive: Archive,
    control: ControlPort,
    clock: Clock,
    actor: Actor,
    project_id: str,
    *,
    tasks: TaskBoard | None = None,
    budget: ProjectBudget | None = None,
    conversation: ConversationLog | None = None,
    access: Access | None = None,
    locks: GreenhouseLocks | None = None,
    local_device: str = "",
    events: WorkbenchEventStore | None = None,
) -> dict[str, Any]:
    """Compute the pure-code status cards payload for ``project_id``."""
    listed = () if tasks is None else tasks.list(project_id)
    waiting_map = {} if tasks is None else tasks.waiting_for(listed)
    state_since = {} if tasks is None else tasks.state_since([t.id for t in listed])

    # Ready in-progress tasks across this project, in FIFO seq order from tasks.list.
    ready_order: dict[str, int] = {}
    for task in listed:
        if task.state is TaskState.IN_PROGRESS and not waiting_map.get(task.id):
            ready_order[task.id] = len(ready_order)

    by_role_tasks: dict[str, list[ResearchTask]] = {}
    for task in listed:
        by_role_tasks.setdefault(task.owner_role, []).append(task)

    recent_by_role = _recent_actions_by_role(conversation, project_id)
    budget_view = _budget_snapshot(budget, project_id)
    blocked = _budget_blocked(budget, budget_view)

    chambers = _visible_chambers(
        workflow,
        archive,
        control,
        clock,
        actor,
        project_id,
        access,
        locks,
        local_device,
    )
    chamber_ids = [c["device_id"] for c in chambers]

    role_order: list[str] = [*CLASSIC_ROLES, *EXTENDED_ROLES]
    for extra in sorted(set(by_role_tasks) | set(recent_by_role)):
        if extra not in role_order:
            role_order.append(extra)

    cards = [
        _build_role_card(
            role,
            role_tasks=by_role_tasks.get(role, []),
            waiting_map=waiting_map,
            ready_order=ready_order,
            state_since=state_since,
            recent_actions=recent_by_role.get(role, []),
            budget_view=budget_view,
            budget_blocked=blocked,
            chamber_ids=chamber_ids,
        )
        for role in role_order
    ]

    autonomy_switch_on = False
    if workflow.autonomy is not None:
        autonomy_switch_on = bool(workflow.autonomy.status(project_id).active)

    return {
        "project_id": project_id,
        "project_name": project_name(workflow.store, project_id),
        "team_spec": "classic-5",
        "harness": {
            "name": "builtin",
            "mode": "single_queue",
            "autonomy_enabled": workflow.autonomy is not None,
            "autonomy_switch_on": autonomy_switch_on,
            "autonomy_level": "L0",
            "switchable": False,
        },
        "budget": budget_view,
        "chambers": chambers,
        "agents": cards,
        "latest_event_seq": 0 if events is None else events.latest_seq(),
        "generated_at": clock.now(),
    }


def add_agent_status_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    archive: Archive,
    control: ControlPort,
    clock: Clock,
    *,
    tasks: TaskBoard | None = None,
    budget: ProjectBudget | None = None,
    conversation: ConversationLog | None = None,
    access: Access | None = None,
    locks: GreenhouseLocks | None = None,
    local_device: str = "",
    events: WorkbenchEventStore | None = None,
) -> None:
    """Mount ``GET /wb/projects/{project_id}/agents`` on ``router``."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/projects/{project_id}/agents")
    async def project_agents(project_id: PathId, actor: Operator):
        unknown = denials.unknown("project", project_id)
        project_read(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown
        return compute_project_agents(
            workflow,
            archive,
            control,
            clock,
            actor,
            project_id,
            tasks=tasks,
            budget=budget,
            conversation=conversation,
            access=access,
            locks=locks,
            local_device=local_device,
            events=events,
        )
