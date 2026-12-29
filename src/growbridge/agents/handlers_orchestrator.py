"""Orchestrator tool handlers (architecture doc §5.2): read state, create or delegate tasks, file
drafts for review. Nothing here controls a stage or the device."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import Field, create_model

from growbridge.agents.handlers_common import (
    MAX_ITEMS,
    Deps,
    ToolInput,
    bound_task,
    clip,
    local_time,
    require_bound,
    require_project,
    require_round_project,
    require_stage_project,
)
from growbridge.agents.handlers_evidence import query_evidence_tool
from growbridge.agents.role_registry import RoleRegistry, default_role_registry
from growbridge.agents.run_end import WEB_READING_ROLES
from growbridge.agents.tools import Tool
from growbridge.archive.ids import file_digest, new_id
from growbridge.archive.models import Budget, ResearchTask
from growbridge.ports import Denied
from growbridge.workflow.tasks import RETRY_MARK

ROLE = "orchestrator"
HISTORY_TAIL = 10
MAX_ARTIFACT_BYTES = 64_000
DEFAULT_TASK_BUDGET = Budget(max_calls=20, max_cost=5.0)
ModelRole = Literal["planner", "researcher", "literature"]
MAX_DEPENDENCIES = 5
TASK_ID_FORMAT = re.compile(r"task_[0-9a-f]{32}")
DEPENDS_ON_NOTE = (
    "depends_on lists ids of tasks of this project that must end first (for example the "
    "literature task whose cards the planner should draw on); the task runs only after each has "
    "ended, in any state, and is then told the cards each one proposed."
)
PLAIN_DEPENDS_ON_NOTE = (
    "depends_on lists ids of tasks of this project that must end first; the task runs only "
    "after each has ended, in any state."
)
AGENTS_NOTE = (
    "The planner designs experiments and run sheets; the researcher analyses frozen data and "
    "writes reports"
)
LITERATURE_NOTE = "; the literature agent searches papers and handbooks and proposes evidence cards"
# Task triggers the system makes itself. A model naming one first would take it, and the system's
# own task would then be silently lost (TaskBoard.create hands back the model's task).
RESERVED_TRIGGER_PREFIXES = (
    "followup:",  # agents/dispatch.py follow_up: the orchestrator's next step after a handoff ends
    "audit:",  # runtime_agents.py _audit_trigger: a stage's daily and end audits
    "goal:",  # workbench/rounds.py: a person's goal for the orchestrator
)
NEW_TRIGGER_NOTE = (
    "trigger_event_id must be a new id for this task, never the id of your own task. It must not "
    f"start with {', '.join(repr(p) for p in RESERVED_TRIGGER_PREFIXES)} or contain "
    f"{RETRY_MARK!r}: those forms are reserved for the system. "
)


class ProjectStateInput(ToolInput):
    project_id: str
    round_id: str | None = None


class RunStatusInput(ToolInput):
    stage_id: str


class CreateTaskInput(ToolInput):
    project_id: str
    owner_role: ModelRole
    question: str
    trigger_event_id: str
    correlation_id: str
    constraints: tuple[str, ...] = ()
    input_refs: tuple[str, ...] = ()
    expected_artifacts: tuple[str, ...] = ()
    budget: Budget = DEFAULT_TASK_BUDGET
    depends_on: tuple[str, ...] = Field((), max_length=MAX_DEPENDENCIES)


class DelegateInput(ToolInput):
    """A full handoff (``roles.Handoff``) plus the project and the receiving role."""

    project_id: str
    to_role: ModelRole
    goal: str
    budget: Budget
    trigger_event_id: str
    correlation_id: str
    constraints: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    expected_artifacts: tuple[str, ...] = ()
    parent_task_id: str | None = None
    depends_on: tuple[str, ...] = Field((), max_length=MAX_DEPENDENCIES)


class TaskStatusInput(ToolInput):
    task_id: str


class ArtifactInput(ToolInput):
    artifact_id: str


def _task_summary(task: ResearchTask) -> dict:
    return {
        "id": task.id,
        "owner_role": task.owner_role,
        "state": task.state.value,
        "question": clip(task.question, 200),
    }


_SAME_TASK_FIELDS = {
    "owner_role",
    "question",
    "constraints",
    "input_refs",
    "parent_task_id",
    "depends_on",
}
# Model roles run one task at a time: a task made here starts only after this run ends, so a
# model that waits for it (polling its status) waits for nothing.
STARTS_LATER = (
    "This task starts after your run ends; it cannot progress while you wait. Do not poll it or "
    "do its work. End your turn now with a short reply to the user; "
)
REPORTED_BACK = "when the task ends you get a follow-up task that tells you how it went."
NOT_REPORTED = (
    "it is a top-level task, so you are not told when it ends (the operator is alerted when it "
    "needs attention)."
)
TASK_REF = "task:"


def _dependency_not_found(task_id: str) -> Denied:
    """The refusal for a dependency that is not a task of this project. It echoes only an id of
    the server's own format: what the model typed otherwise never travels into the console."""
    shown = task_id if TASK_ID_FORMAT.fullmatch(task_id) else "unrecognised"
    return Denied(
        "param",
        f"depends_on names task {shown}, which is not a task of this project; nothing was created.",
        reason="dependency_not_found",
        params={"task_id": shown},
    )


def _checked_dependencies(deps: Deps, project_id: str, wanted: tuple[str, ...]) -> tuple[str, ...]:
    """The ids once each (order kept), every one a task of ``project_id``."""
    unique = tuple(dict.fromkeys(wanted))
    for task_id in unique:
        try:
            found = deps.tasks.get(task_id)
        except Denied:
            raise _dependency_not_found(task_id) from None
        if found.project_id != project_id:
            raise _dependency_not_found(task_id)
    return unique


def _require_literature(deps: Deps, role: str) -> None:
    if role == "literature" and deps.literature is None:
        raise Denied(
            "unavailable",
            "literature search is not set up on this server; nothing was created.",
            reason="unavailable",
            params={},
        )


def _require_model_trigger(trigger_event_id: str) -> None:
    """The system makes some triggers itself: a follow-up, a stage audit, a person's goal
    (``RESERVED_TRIGGER_PREFIXES``) and a person's retry (``<first trigger>:retry:<old id>``). A
    model naming one first would take it, and the system's task would then be lost or refused."""
    if trigger_event_id.startswith(RESERVED_TRIGGER_PREFIXES) or RETRY_MARK in trigger_event_id:
        raise Denied(
            "state",
            f"trigger_event_id {trigger_event_id!r} is reserved for the system: it must not start "
            f"with {', '.join(repr(p) for p in RESERVED_TRIGGER_PREFIXES)} or contain "
            f"{RETRY_MARK!r}; nothing was created. Use a new trigger_event_id.",
            reason="trigger_id_in_use",
        )


def _stored(deps: Deps, task: ResearchTask) -> dict:
    """One task per trigger event: a repeat of the same request returns the first task. A trigger
    that already belongs to a different task is refused, so a model that copied an id (its own
    task's, say) learns that nothing was created instead of being handed someone else's task."""
    _require_model_trigger(task.trigger_event_id)
    stored = deps.tasks.create(task)
    reused = stored.id != task.id
    if reused and stored.id in task.depends_on:
        raise _dependency_not_found(stored.id)
    if reused and stored.model_dump(include=_SAME_TASK_FIELDS) != task.model_dump(
        include=_SAME_TASK_FIELDS
    ):
        raise Denied(
            "state",
            f"trigger_event_id {task.trigger_event_id!r} already belongs to task {stored.id} "
            f"(owner {stored.owner_role}); nothing was created. Use a new trigger_event_id.",
            reason="request_id_reused_for_other_goal",
            params={"task_id": stored.id, "request_id": task.trigger_event_id},
        )
    return {
        "task_id": stored.id,
        "state": stored.state.value,
        "reused": reused,
        "next": STARTS_LATER + (NOT_REPORTED if stored.parent_task_id is None else REPORTED_BACK),
    }


_DEFAULT_TARGETS = ("literature", "planner", "researcher")


def _delegation_models(
    targets: tuple[str, ...],
) -> tuple[type[ToolInput], type[ToolInput]]:
    """Input models for task creation and delegation scoped to ``targets``."""
    if targets == _DEFAULT_TARGETS:
        return CreateTaskInput, DelegateInput
    if not targets:
        raise ValueError("delegating role has no delegatable target roles")
    target_literal: Any = Literal[targets[0]] if len(targets) == 1 else Literal.__getitem__(targets)
    create_cls = create_model(
        "CreateTaskInput",
        __base__=ToolInput,
        project_id=(str, ...),
        owner_role=(target_literal, ...),
        question=(str, ...),
        trigger_event_id=(str, ...),
        correlation_id=(str, ...),
        constraints=(tuple[str, ...], ()),
        input_refs=(tuple[str, ...], ()),
        expected_artifacts=(tuple[str, ...], ()),
        budget=(Budget, DEFAULT_TASK_BUDGET),
        depends_on=(tuple[str, ...], Field((), max_length=MAX_DEPENDENCIES)),
    )
    delegate_cls = create_model(
        "DelegateInput",
        __base__=ToolInput,
        project_id=(str, ...),
        to_role=(target_literal, ...),
        goal=(str, ...),
        budget=(Budget, ...),
        trigger_event_id=(str, ...),
        correlation_id=(str, ...),
        constraints=(tuple[str, ...], ()),
        evidence_refs=(tuple[str, ...], ()),
        expected_artifacts=(tuple[str, ...], ()),
        parent_task_id=(str | None, None),
        depends_on=(tuple[str, ...], Field((), max_length=MAX_DEPENDENCIES)),
    )
    return create_cls, delegate_cls


def build_orchestrator_tools(
    deps: Deps,
    *,
    registry: RoleRegistry | None = None,
    role: str = ROLE,
) -> list[Tool]:
    active = registry if registry is not None else default_role_registry()
    targets = tuple(sorted(active.delegatable_targets(role)))
    create_input_model, delegate_input_model = _delegation_models(targets)
    web_reading_roles = active.web_reading_roles
    # the literature agent is named only while the server can run it and this role can target it
    literature = deps.literature is not None and "literature" in targets
    roles_note = AGENTS_NOTE + (LITERATURE_NOTE if literature else "")
    extra_targets = [t for t in targets if t not in _DEFAULT_TARGETS]
    if extra_targets:
        roles_note += "; additional roles: " + ", ".join(extra_targets)
    depends_note = DEPENDS_ON_NOTE if literature else PLAIN_DEPENDS_ON_NOTE

    def project_state(data: ProjectStateInput) -> dict:
        require_project(deps, data.project_id)
        if data.round_id is not None:
            require_round_project(deps, data.round_id)
        tasks = deps.tasks.list(data.project_id)
        out: dict = {"tasks": [_task_summary(t) for t in tasks[-MAX_ITEMS:]]}
        active = deps.workflow.active_stage()
        own = active is not None and active.project_id == data.project_id
        out["active_stage"] = active.stage_id if own else None  # never another project's stage
        if data.round_id is not None:
            out["round_state"] = deps.workflow.round_state(data.round_id).value
            out["stages"] = [
                {"stage_id": s.stage_id, "state": s.state.value}
                for s in deps.workflow.store.stages_of_round(data.round_id)
            ]
        return out

    def run_status(data: RunStatusInput) -> dict:
        require_stage_project(deps, data.stage_id)
        stage = deps.workflow.stage(data.stage_id)
        return {
            "stage_id": stage.stage_id,
            "state": stage.state.value,
            "experiment_id": stage.experiment_id,
            "started_at": stage.started_at,
            "started_at_local": local_time(stage.started_at, deps.timezone),
            "paused_at": stage.paused_at,
            "paused_at_local": local_time(stage.paused_at, deps.timezone),
            "end_pending": stage.end_pending,
            "history": [
                {**entry, "at_local": local_time(entry["at"], deps.timezone)}
                for entry in list(deps.workflow.history(data.stage_id))[-HISTORY_TAIL:]
            ],
        }

    def create_task(data: Any) -> dict:
        running = require_project(deps, data.project_id)
        active.validate_delegation(role, data.owner_role)
        _require_literature(deps, data.owner_role)
        task = ResearchTask(
            id=new_id("task"),
            project_id=data.project_id,
            depends_on=_checked_dependencies(deps, data.project_id, data.depends_on),
            question=data.question,
            owner_role=data.owner_role,
            budget=data.budget,
            trigger_event_id=data.trigger_event_id,
            correlation_id=data.correlation_id,
            constraints=data.constraints,
            input_refs=data.input_refs,
            expected_artifacts=data.expected_artifacts,
            language=running.language,
        )
        return _stored(deps, task)

    def delegate(data: Any) -> dict:
        running = require_project(deps, data.project_id)
        if data.parent_task_id is not None:
            require_bound(deps, data.parent_task_id)
        active.validate_delegation(role, data.to_role)
        _require_literature(deps, data.to_role)
        task = ResearchTask(
            id=new_id("task"),
            project_id=data.project_id,
            depends_on=_checked_dependencies(deps, data.project_id, data.depends_on),
            question=data.goal,
            owner_role=data.to_role,
            budget=data.budget,
            trigger_event_id=data.trigger_event_id,
            correlation_id=data.correlation_id,
            constraints=data.constraints,
            input_refs=data.evidence_refs,
            expected_artifacts=data.expected_artifacts,
            # a handoff always hangs under the running task, named or not: only then does the
            # dispatcher hand its end back as the follow-up the tool result promises
            parent_task_id=running.id,
            language=running.language,
        )
        return _stored(deps, task)

    def task_status(data: TaskStatusInput) -> dict:
        task = _visible_task(deps, data.task_id)
        artifacts = deps.archive.artifacts(task.id)
        waiting = deps.tasks.waiting_for([task])[task.id]
        return {
            **_task_summary(task),
            "artifacts": [{"id": a.id, "kind": a.kind, "label": a.label} for a in artifacts],
            # ids, enums and a time only: a dependency's text never reaches this run
            "waiting_for": [
                {
                    "task_id": w.task_id,
                    "owner_role": w.owner_role,
                    "state": w.state,
                    "deadline": local_time(w.deadline, deps.timezone),
                }
                for w in waiting
            ],
        }

    def read_artifact(data: ArtifactInput) -> dict:
        return _read(deps, data.artifact_id, web_reading_roles=web_reading_roles)

    return [
        Tool(
            "get_project_state",
            "Read tasks, round and stage states of a project.",
            ProjectStateInput,
            project_state,
        ),
        Tool(
            "get_run_status",
            "Read the state and recent history of one stage.",
            RunStatusInput,
            run_status,
        ),
        Tool(
            "create_research_task",
            "Create a top-level task, not tied to yours: you are not told when it ends, so "
            "prefer delegate_task. " + roles_note + ". " + NEW_TRIGGER_NOTE + depends_note,
            create_input_model,
            create_task,
            writes=True,
        ),
        Tool(
            "delegate_task",
            "Delegate a task under your own (parent_task_id, your task's id if given) with a "
            "full handoff; when it ends you get a follow-up task. "
            + roles_note
            + ". "
            + NEW_TRIGGER_NOTE
            + depends_note,
            delegate_input_model,
            delegate,
            writes=True,
        ),
        Tool(
            "get_task_status",
            "Read a task's state, artifact ids and the dependencies it still waits for.",
            TaskStatusInput,
            task_status,
        ),
        Tool(
            "read_artifact",
            "Read a registered text artifact (checked against its digest).",
            ArtifactInput,
            read_artifact,
        ),
        query_evidence_tool(deps),
    ]


def _visible_task(deps: Deps, task_id: str) -> ResearchTask:
    """The running task, the tasks delegated below it and a task it names as an input (a
    follow-up names the task it follows); nothing else, in any project."""
    bound = bound_task(deps)
    try:
        cursor = deps.tasks.get(task_id)
    except Denied:
        raise Denied(
            "scope", "that task is not available to this run", reason="not_this_run", params={}
        ) from None
    if f"{TASK_REF}{task_id}" in bound.input_refs and cursor.project_id == bound.project_id:
        return cursor
    while cursor.project_id == bound.project_id:
        if cursor.id == bound.id:
            return deps.tasks.get(task_id)
        if cursor.parent_task_id is None:
            break
        cursor = deps.tasks.get(cursor.parent_task_id)
    raise Denied(
        "scope", "that task is not available to this run", reason="not_this_run", params={}
    )


def _own_artifact(
    deps: Deps,
    artifact_id: str,
    *,
    web_reading_roles: frozenset[str] = WEB_READING_ROLES,
):
    """An artifact of a task of the run's project; unknown ids look the same. What a role that
    reads web pages archived (its sources, its no-sources reports) is never read here, wherever
    the file lies: its text is the pages' (design 2026-12-10, §6.5)."""
    artifact = deps.archive.artifact(artifact_id)
    owner = None
    if artifact is not None:
        try:
            owner = deps.tasks.get(artifact.task_id)
        except Denied:
            owner = None
    if (
        artifact is None
        or owner is None
        or owner.project_id != bound_task(deps).project_id
        or owner.owner_role in web_reading_roles
    ):
        raise Denied(
            "scope",
            f"artifact {artifact_id} is not available to this run",
            reason="not_this_run",
            params={},
        )
    return artifact


def _read(
    deps: Deps,
    artifact_id: str,
    *,
    web_reading_roles: frozenset[str] = WEB_READING_ROLES,
) -> dict:
    artifact = _own_artifact(deps, artifact_id, web_reading_roles=web_reading_roles)
    path = deps.archive.root.joinpath(artifact.path).resolve()
    roots = (deps.work_root.resolve(), deps.archive.root.resolve())
    if not any(path.is_relative_to(root) for root in roots) or not path.is_file():
        raise Denied(
            "scope",
            f"artifact {artifact_id} is outside the project data",
            reason="not_this_run",
            params={},
        )
    if file_digest(path) != artifact.sha256:
        raise Denied(
            "state",
            f"artifact {artifact_id} no longer matches its recorded digest",
            reason="artifact_digest_mismatch",
            params={"round_id": None, "artifact_id": artifact_id},
        )
    with path.open("rb") as handle:
        raw = handle.read(MAX_ARTIFACT_BYTES + 1)
    text = raw[:MAX_ARTIFACT_BYTES].decode(errors="replace")
    return {
        "artifact_id": artifact_id,
        "kind": artifact.kind,
        "label": artifact.label,
        "truncated": len(raw) > MAX_ARTIFACT_BYTES,
        "text": text,
    }
