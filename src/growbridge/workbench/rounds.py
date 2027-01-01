"""Workbench routes that start and steer a research round (architecture §5.2), under ``/wb``.

An operator creates a project, saves a research protocol and creates a round; sets the project's
model call budget; states a research goal, which becomes the first orchestrator task; reads a
stage's run sheet with its validation findings before approving it; chooses what follows a
stopped stage; and aborts a round. Every route here needs an operator session: a model role is
refused with ``model_role``, reads included.
"""

import asyncio
import json
import pathlib
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import Annotated, Any, Literal, Protocol

from fastapi import APIRouter, Depends, Path, Query
from pydantic import Field, StrictInt, StringConstraints

from growbridge.agents.budget import BudgetUsage
from growbridge.agents.conversation import ConversationLog
from growbridge.archive.ids import file_digest, new_id
from growbridge.archive.models import (
    Artifact,
    Budget,
    ResearchProtocol,
    ResearchTask,
    non_finite_paths,
)
from growbridge.archive.store import Archive
from growbridge.export.readiness import export_state
from growbridge.planning.evidence_validity import evidence_review, past_review
from growbridge.planning.measurement_tasks import check_measurement_tasks
from growbridge.planning.rule_links import with_rules
from growbridge.ports import Actor, Denied, Finding, StageRuntime
from growbridge.research.notes import TEXT_LANGUAGE
from growbridge.research.round_cards import round_card_sources, round_card_state
from growbridge.workbench.common import REQUEST_ID, Body, rejected
from growbridge.workbench.kept import kept
from growbridge.workbench.scope import project_read, project_write, stage_read
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.design_checks import check_json
from growbridge.workflow.naming import round_names, round_phases, sheet_places, stage_place
from growbridge.workflow.service import Choice, WorkflowService
from growbridge.workflow.stage_places import places_after_choice
from growbridge.workflow.states import StageState
from growbridge.workflow.store import RoundRow, WorkflowStore
from growbridge.workflow.tasks import TaskBoard

GOAL_ROLE = "orchestrator"  # the single entry point for a goal (architecture §4)
GOAL_TASK_BUDGET = Budget(max_calls=20, max_cost=5.0)  # as for tasks the orchestrator creates
WELCOME_PROJECT_BUDGET = Budget(max_calls=200, max_cost=20.0)
MAX_ID_CHARS = 100
MAX_PROTOCOL_VERSION = 1_000_000
MAX_NAME_CHARS = 200
MAX_GOAL_CHARS = 2000
MAX_CONSTRAINTS = 20
MAX_CONSTRAINT_CHARS = 500
MAX_BUDGET_CALLS = 1_000_000
MAX_BUDGET_COST = 1_000_000.0

Ident = Annotated[str, Field(min_length=1, max_length=MAX_ID_CHARS)]
PathId = Annotated[str, Path(min_length=1, max_length=MAX_ID_CHARS)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Dependency = Callable[..., Awaitable[Actor]]  # one of the workbench's operator dependencies


class ProjectBudget(Protocol):
    """What these routes need of the model call budget (``agents/budget.py``)."""

    def set(self, project_id: str, budget: Budget) -> None: ...

    def remaining(self, project_id: str) -> tuple[int, float]: ...

    def usage(self, project_id: str) -> BudgetUsage | None: ...


# --- request bodies ----------------------------------------------------------------------------


class ProjectIn(Body):
    name: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    language: Literal["en", "zh"] | None = None
    welcome: bool = False


class ProtocolIn(Body):
    protocol: ResearchProtocol


class RoundIn(Body):
    project_id: Ident
    protocol_id: Ident


class BudgetIn(Body):
    """Zero is allowed: it stops further model calls of the project."""

    max_calls: StrictInt = Field(ge=0, le=MAX_BUDGET_CALLS)
    max_cost: float = Field(ge=0, le=MAX_BUDGET_COST)


class GoalIn(Body):
    project_id: Ident
    goal: Annotated[Text, Field(max_length=MAX_GOAL_CHARS)]
    round_id: Ident | None = None
    constraints: tuple[Annotated[Text, Field(max_length=MAX_CONSTRAINT_CHARS)], ...] = Field(
        default=(), max_length=MAX_CONSTRAINTS
    )
    request_id: str | None = Field(default=None, pattern=REQUEST_ID)
    language: Literal["en", "zh"] | None = None


class ChoiceIn(Body):
    choice: Choice
    # the stopped stage the operator was asked about; any length, as a stage's own id has no limit
    stage_id: str | None = None


# --- answers -----------------------------------------------------------------------------------


def round_json(workflow: WorkflowService, round_id: str) -> dict:
    store = workflow.store
    rnd = store.round(round_id)
    stages = store.stages_of_round(round_id)
    phases = round_phases(store, rnd)
    return {
        "round_id": rnd.id,
        **rnd.model_dump(mode="json", exclude={"id"}),
        **round_names(store, round_id),
        "stage_total": store.stage_total(rnd),
        "stages": [
            {"stage_id": row.stage_id, "state": row.state.value, **names}
            for row, names in zip(stages, sheet_places(phases, stages), strict=True)
        ],
        "after_choice": _after_choice(store, rnd, phases),
    }


def _after_choice(store: WorkflowStore, rnd: RoundRow, phases: tuple[str, ...]) -> dict | None:
    """While the round waits for the choice after a stop: the protocol stage the next new run
    sheet would be for after a redo and after going on; None for one that is not open or known."""
    if rnd.awaiting_choice is None:
        return None
    return {
        choice: None if place is None else stage_place(phases, place)
        for choice, place in places_after_choice(store, rnd).items()
    }


MAX_REPORT_BYTES = 1_000_000


def _report_artifact(archive: Archive, round_id: str, artifact_id: str | None) -> Artifact:
    """The round's published report artifact; a round without one is refused with ``state``."""
    artifact = None if artifact_id is None else archive.artifact(artifact_id)
    if artifact is None or artifact.kind != "research_report":
        raise Denied(
            "state",
            f"round {round_id} has no published report",
            reason="report_not_published",
            params={"round_id": round_id},
        )
    return artifact


def _report_path(archive: Archive, round_id: str, artifact: Artifact) -> pathlib.Path:
    """The report's file, inside the data directory and matching the digest the archive recorded
    for it; otherwise refused with ``state``."""
    path = archive.root.joinpath(artifact.path).resolve()
    data_dir = archive.root.resolve().parent
    if not path.is_relative_to(data_dir) or not path.is_file():
        raise Denied(
            "state",
            f"the report file of round {round_id} is missing",
            reason="report_file_missing",
            params={"round_id": round_id},
        )
    if path.stat().st_size > MAX_REPORT_BYTES or file_digest(path) != artifact.sha256:
        raise Denied(
            "state",
            f"the report of round {round_id} no longer matches its digest",
            reason="artifact_digest_mismatch",
            params={"round_id": round_id, "artifact_id": artifact.id},
        )
    return path


def _report_body(archive: Archive, round_id: str, artifact: Artifact) -> Any:
    """The report read from its file, checked by ``_report_path``; needs no database."""
    return json.loads(_report_path(archive, round_id, artifact).read_text(encoding="utf-8"))


async def report_json(
    workflow: WorkflowService,
    archive: Archive,
    round_id: str,
    holdout: Any = None,
    access: Access | None = None,
) -> dict:
    """The round's published report, read from its file once the file matches the digest the
    archive recorded for it; a round without a report is refused with ``state``. ``round_card``
    says whether it can become an evidence card (see ``round_card_state``). The file is hashed
    in a thread: the executor tick shares the event loop."""
    rnd = workflow.store.round(round_id)
    artifact = _report_artifact(archive, round_id, rnd.report_artifact_id)
    report = await asyncio.to_thread(_report_body, archive, round_id, artifact)
    protocol = workflow.store.protocol(rnd.protocol_id, rnd.protocol_version)
    return {
        "round_id": round_id,
        "primary_endpoint": None if protocol is None else protocol.analysis.primary_endpoint,
        "artifact_id": artifact.id,
        "label": artifact.label,
        "sha256": artifact.sha256,
        "report": report,
        "round_card": round_card_state(
            round_card_sources(workflow, archive, holdout, access is not None), round_id
        ),
    }


def _review_findings(
    workflow: WorkflowService, stage: StageRuntime, archive: Archive | None
) -> tuple[Finding, ...]:
    """The validator's findings plus, with an archive, the evidence review, and the hint when the
    sheet has no measurement task for the protocol's hand-measured variables (where the workflow
    checks sheets against their protocol). Once the stage is past review the three
    evidence-validity blockers only inform: it already runs."""
    sheet = stage.run_sheet
    findings = tuple(workflow.validate(sheet)) if workflow.validate else ()
    protocol = workflow.store.protocol(sheet.protocol_id, sheet.protocol_version)
    if archive is not None:
        findings = (*findings, *evidence_review(sheet, archive, workflow.catalog, protocol))
    if protocol is not None and workflow.check_treatments:
        findings = (*findings, *check_measurement_tasks(sheet, protocol, workflow.catalog))
    if stage.state is StageState.PENDING_REVIEW:
        return findings
    return past_review(findings)  # as renewing a started stage's approval counts them


def review_json(workflow: WorkflowService, stage_id: str, archive: Archive | None = None) -> dict:
    """The run sheet as it would be approved now, checked by the validator ``approve`` uses.
    The digest is the one an approval records. Reading changes nothing.

    With an archive the findings also carry the evidence hints of ``check_evidence`` (no card, an
    unverified source, an uncalibrated card). A card counts as verified when an operator recorded
    a verification. The hints never block."""
    stage = workflow.stage(stage_id)
    sheet = stage.run_sheet
    findings = _review_findings(workflow, stage, archive)
    approval = workflow.current_approval(stage_id)
    return {
        "stage_id": stage.stage_id,
        "state": stage.state.value,
        "approval": (
            {"approved_at": approval.approved_at, "run_sheet_version": approval.run_sheet_version}
            if approval is not None
            else None
        ),
        "renewable": _renewable_json(workflow, stage_id),
        "run_sheet_version": sheet.version,
        "run_sheet_digest": sheet.digest(),
        "run_sheet": sheet.model_dump(mode="json"),
        "findings": [
            item.model_dump(mode="json") for item in with_rules(findings, workflow.rulebook)
        ],
        "blocking": any(item.blocking for item in findings),
    }


def _renewable_json(workflow: WorkflowService, stage_id: str) -> dict | None:
    """When resume or handback may renew the approval of the same run sheet: when it was given
    and the capability versions then and now (the light's switched outlet names what changed)."""
    old = workflow.renewable_approval(stage_id)
    if old is None:
        return None
    caps = workflow.control.capabilities()
    return {
        "approved_at": old.approved_at,
        "capability_version_then": old.capability_version,
        "capability_version_now": caps.version,
        "light_power_outlet": caps.light_power_outlet,
    }


def checked_protocol(protocol: ResearchProtocol) -> ResearchProtocol:
    """Refuse what a saved, never-overwritten version must not contain and the shared model
    leaves open: an id too long for a key, a version out of range, a NaN or an infinity. (The
    body's ``allow_inf_nan`` does not reach nested models.)"""
    if not all(1 <= len(key) <= MAX_ID_CHARS for key in (protocol.id, protocol.project_id)):
        raise rejected(
            f"protocol and project ids have 1 to {MAX_ID_CHARS} characters",
            reason="id_length",
            params={"max_length": MAX_ID_CHARS},
        )
    if not 1 <= protocol.version <= MAX_PROTOCOL_VERSION:
        raise rejected(
            f"the protocol version is between 1 and {MAX_PROTOCOL_VERSION}",
            reason="protocol_version_range",
            params={"max_version": MAX_PROTOCOL_VERSION},
        )
    spoiled = non_finite_paths(protocol.model_dump())
    if spoiled:
        raise rejected(
            f"protocol numbers must be finite; not at {', '.join(spoiled)}",
            reason="numbers_not_finite",
            params={"paths": list(spoiled)},
        )
    return protocol


def require_budget_left(budget: ProjectBudget, project_id: str) -> None:
    """Before a task is made that could never call a model."""
    calls, cost = budget.remaining(project_id)  # refused with ``budget`` when none was set
    message = f"nothing is left of the call budget of project {project_id}"
    params = {"project_id": project_id}
    if calls <= 0:
        raise Denied("budget", message, reason="budget_calls_exhausted", params=params)
    if cost <= 0:
        raise Denied("budget", message, reason="budget_cost_exhausted", params=params)


def same_goal(stored: ResearchTask, asked: ResearchTask) -> bool:
    """Whether a repeated request asks for exactly what the stored task already is."""
    fields = {"question", "constraints", "input_refs", "owner_role"}
    return stored.model_dump(include=fields) == asked.model_dump(include=fields)


def goal_task(body: GoalIn, actor: Actor, workflow: WorkflowService) -> ResearchTask:
    """The orchestrator task of a goal. Its trigger names the project, the operator and the
    request, so a repeated request finds the task it already made. Without a request id every
    request makes a new task."""
    refs: tuple[str, ...] = ()
    if body.round_id is not None:
        if workflow.store.round(body.round_id).project_id != body.project_id:
            raise Denied(
                "state",
                f"round {body.round_id} is not in project {body.project_id}",
                reason="round_not_in_project",
                params={"round_id": body.round_id, "project_id": body.project_id},
            )
        refs = (f"round:{body.round_id}",)
    key = body.request_id or new_id("goal")
    return ResearchTask(
        id=new_id("task"),
        project_id=body.project_id,
        question=body.goal,
        owner_role=GOAL_ROLE,
        budget=GOAL_TASK_BUDGET,
        trigger_event_id=f"goal:{body.project_id}:{actor.id}:{key}",
        correlation_id=new_id("goal"),
        constraints=body.constraints,
        input_refs=refs,
        language=body.language or TEXT_LANGUAGE,
    )


def _chamber_groups(actor: Actor, locks: Any) -> tuple[list[str], list[str]]:
    """Human display names of chambers currently held by ``actor`` and chambers free to claim."""
    if locks is None:
        return [], []
    rows = locks.overview()
    mine = [
        str(row["name"]).strip()
        for row in rows
        if row.get("holder") == actor.id and row.get("name")
    ]
    free = [
        str(row["name"]).strip() for row in rows if row.get("holder") is None and row.get("name")
    ]
    return mine, free


def _welcome_message(
    project_name: str,
    actor: Actor,
    locks: Any,
    language: Literal["en", "zh"] | None,
) -> str:
    """Short bilingual orchestrator greeting written when a project is created with ``welcome``."""
    title = project_name.strip() or project_name
    lang = language or TEXT_LANGUAGE
    mine, free = _chamber_groups(actor, locks)
    if lang == "zh":
        sep = "、"
        if mine:
            head = f"欢迎开始「{title}」！你当前已认领培养箱：{sep.join(mine)}。"
            if free:
                head += f"另有空闲箱子：{sep.join(free)}，可在左侧直接认领。"
            body = (
                "直接告诉我你想种什么作物、对比哪些环境条件（如光照、温度或周期），"
                "我会一步步帮你梳理实验方案。"
            )
        elif free:
            head = (
                f"欢迎开始「{title}」！当前空闲培养箱：{sep.join(free)}，"
                "可以先在左侧一键认领培养箱。"
            )
            body = (
                "也可以直接告诉我你的目标作物和实验想法"
                "（例如：用两台箱子对比生菜的红蓝光配比），我会一步步陪你完成实验设计。"
            )
        else:
            head = f"欢迎开始「{title}」！"
            body = (
                "直接告诉我你的目标作物、研究问题和想对比的条件"
                "（例如光照、温度或周期），我会一步步帮你整理实验方案。"
            )
        return f"{head}\n\n{body}"
    sep = ", "
    if mine:
        head = f"Welcome to {title}! Your claimed chambers: {sep.join(mine)}."
        if free:
            head += f" Available to claim on the left: {sep.join(free)}."
        body = (
            "Tell me your crop and what conditions you want to compare (such as light,"
            " temperature, or duration), and I will guide you through the experiment design"
            " step by step."
        )
    elif free:
        head = (
            f"Welcome to {title}! Available chambers: {sep.join(free)}"
            " — you can claim one from the left rail anytime."
        )
        body = (
            "Tell me your crop and experiment idea (for example, comparing light levels on"
            " lettuce across two chambers), and I will guide you through the design step by step."
        )
    else:
        head = f"Welcome to {title}!"
        body = (
            "Tell me your target crop, research question, and conditions to compare (such as"
            " light, temperature, or duration), and I will guide you through the experiment"
            " design step by step."
        )
    return f"{head}\n\n{body}"


# --- routes ------------------------------------------------------------------------------------


def _design_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    budget: ProjectBudget | None = None,
    conversation: ConversationLog | None = None,
    locks: Any = None,
    events: Any = None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.post("/projects")
    async def create_project(body: ProjectIn, actor: Operator):
        project_id = workflow.create_project(body.name, actor)
        if body.welcome:
            if budget is not None and budget.usage(project_id) is None:
                budget.set(project_id, WELCOME_PROJECT_BUDGET)
            if conversation is not None:
                text = _welcome_message(body.name, actor, locks, body.language)
                conversation.add(
                    project_id,
                    GOAL_ROLE,
                    "reply",
                    text,
                    None,
                    {"final": True, "guided_welcome": True},
                )
            if events is not None:
                events.publish_best_effort(
                    "bot.state",
                    {
                        "role": GOAL_ROLE,
                        "state": "idle",
                        "operator": actor.id,
                        "welcome": True,
                    },
                    project_id=project_id,
                )
        return {"project_id": project_id}

    @router.post("/protocols")
    async def save_protocol(body: ProtocolIn, actor: Operator):
        saved = workflow.save_protocol(checked_protocol(body.protocol), actor)
        check = workflow.checks.latest("protocol_saved", saved.id, saved.version)
        return {
            "protocol_id": saved.id,
            "version": saved.version,
            "digest": saved.digest(),
            "check": check_json(check),
        }

    @router.post("/rounds")
    async def create_round(body: RoundIn, actor: Operator):
        round_id = workflow.create_round(body.project_id, body.protocol_id, actor)
        return {"round_id": round_id, "state": workflow.round_state(round_id).value}


def _steering_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    archive: Archive | None = None,
    access: Access | None = None,
    holdout: Any = None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    def visible_round(round_id: str, actor: Actor) -> None:
        project_id = workflow.store.round(round_id).project_id  # unknown round: refused
        unknown = denials.unknown("round", round_id)
        project_read(access, actor, project_id, lambda: unknown)

    @router.get("/rounds/{round_id}")
    async def read_round(round_id: PathId, actor: Operator):
        visible_round(round_id, actor)
        export = export_state(workflow.store, archive, round_id)
        return {**round_json(workflow, round_id), "export": export.model_dump(mode="json")}

    @router.get("/rounds/{round_id}/report")
    async def read_report(round_id: PathId, actor: Operator):
        visible_round(round_id, actor)
        if archive is None:
            raise Denied(
                "state",
                "no archive is mounted: reports cannot be read",
                reason="archive_not_mounted",
            )
        body = await report_json(workflow, archive, round_id, holdout, access)
        visible_round(round_id, actor)  # the project may have changed hands during the hash
        return body

    @router.get("/stages/{stage_id}/run-sheet")
    async def read_run_sheet(stage_id: PathId, actor: Operator):
        stage_read(access, actor, stage_id, lambda: denials.unknown("stage", stage_id))
        return review_json(workflow, stage_id, archive)

    @router.post("/rounds/{round_id}/choice")
    async def choose_after_stop(round_id: PathId, body: ChoiceIn, actor: Operator):
        choice = workflow.choose_after_stop(round_id, body.choice, actor, body.stage_id)
        state = await kept(lambda _: choice, "choice after the stop")  # it may be an abort
        return {"round_id": round_id, "state": state.value}

    @router.post("/rounds/{round_id}/abort")
    async def abort_round(round_id: PathId, actor: Operator):
        # kept: a service stop that cancels the request while a hand-over waits for the device
        # does not lose the abort, or the stage would go on after the restart
        state = await kept(lambda _: workflow.abort_round(round_id, actor), "round abort")
        return {"round_id": round_id, "state": state.value}


def _model_routes(
    router: APIRouter,
    operator: Dependency,
    fresh: Dependency,
    workflow: WorkflowService,
    tasks: TaskBoard,
    budget: ProjectBudget,
    conversation: ConversationLog | None = None,
    access: Access | None = None,
    events: Any = None,
) -> None:
    """What lets model roles work on a project: its call budget, a goal for the orchestrator and,
    with ``conversation``, the project conversation the goals and the role replies go into."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806

    def require_project(project_id: str, actor: Actor, write: bool = True) -> None:
        unknown = denials.unknown("project", project_id)  # another's answers as a missing one
        if not workflow.store.has_project(project_id):
            raise unknown
        check = project_write if write else project_read
        check(access, actor, project_id, lambda: unknown)

    def require_round(round_id: str | None, actor: Actor) -> None:
        """A goal's round: another operator's is answered as an unknown round (the same refusal
        ``WorkflowStore.round`` gives for a round that does not exist)."""
        if round_id is None or access is None:
            return
        owner_project = workflow.store.round(round_id).project_id  # unknown round: refused
        project_write(access, actor, owner_project, lambda: denials.unknown("round", round_id))

    @router.post("/projects/{project_id}/budget")
    async def set_budget(project_id: PathId, body: BudgetIn, actor: Fresh):
        require_project(project_id, actor)
        budget.set(project_id, Budget(max_calls=body.max_calls, max_cost=body.max_cost))
        calls, cost = budget.remaining(project_id)
        return {
            "project_id": project_id,
            "max_calls": body.max_calls,
            "max_cost": body.max_cost,
            "remaining_calls": calls,
            "remaining_cost": cost,
        }

    @router.post("/goals")
    async def submit_goal(body: GoalIn, actor: Operator):
        require_project(body.project_id, actor)
        require_round(body.round_id, actor)
        require_budget_left(budget, body.project_id)
        task = goal_task(body, actor, workflow)
        # both databases are locked before either is written, and neither is waited for: a lock of
        # another program leaves no task whose words are missing, and a repeat makes both
        words = nullcontext() if conversation is None else conversation.db.transaction(wait=False)
        with words, tasks.db.transaction(wait=False):
            stored = tasks.create(task)  # one task per trigger: a repeat returns the first
            reused = stored.id != task.id
            if reused and not same_goal(stored, task):
                raise Denied(
                    "state",
                    "this request id was already used for another goal",
                    reason="request_id_reused_for_other_goal",
                    params={"task_id": stored.id, "request_id": body.request_id},
                )
            if conversation is not None and not reused:
                detail = {"operator": actor.id, "round_id": body.round_id}
                conversation.add(body.project_id, "user", "message", body.goal, stored.id, detail)
        if events is not None and not reused:
            events.publish_best_effort(
                "bot.state",
                {
                    "role": stored.owner_role,
                    "task_id": stored.id,
                    "state": stored.state.value,
                    "operator": actor.id,
                },
                project_id=body.project_id,
            )
        return {"task_id": stored.id, "state": stored.state.value, "reused": reused}

    if conversation is None:
        return

    @router.get("/projects/{project_id}/conversation")
    async def read_conversation(
        project_id: PathId, actor: Operator, after: Annotated[int, Query(ge=0)] = 0
    ):
        require_project(project_id, actor, write=False)
        entries = conversation.entries(project_id, after)
        return {"entries": [entry.model_dump(mode="json") for entry in entries]}


def add_round_routes(
    router: APIRouter,
    operator: Dependency,
    fresh: Dependency,
    workflow: WorkflowService,
    tasks: TaskBoard | None = None,
    budget: ProjectBudget | None = None,
    archive: Archive | None = None,
    conversation: ConversationLog | None = None,
    *,
    access: Access | None = None,
    holdout: Any = None,
    events: Any = None,
    locks: Any = None,
) -> None:
    """Mount the routes on ``router``. ``operator`` and ``fresh`` are the workbench's operator
    dependencies (session, entry and origin checks; ``fresh`` also asks for a recent
    re-authentication). The budget and goal routes exist only when ``tasks`` and ``budget`` are
    given."""
    _design_routes(router, operator, workflow, budget, conversation, locks, events)
    _steering_routes(router, operator, workflow, archive, access, holdout)
    if tasks is not None and budget is not None:
        _model_routes(
            router, operator, fresh, workflow, tasks, budget, conversation, access, events
        )
