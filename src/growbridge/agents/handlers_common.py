"""Shared parts of the model-role tool handlers (architecture doc §4, §5.2, §11.6).

Every handler acts as ``Actor(kind="model", id=<role>)`` built here, never from tool input. No
handler in this package approves, starts, pauses, resumes or stops a stage, or writes to the device.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from growbridge.archive.models import ResearchProtocol, ResearchTask, RunSheet, Snapshot
from growbridge.planning.measurement_tasks import check_measurement_tasks
from growbridge.planning.rule_links import with_rules
from growbridge.planning.rulebook import Rulebook, packaged_rulebook
from growbridge.planning.treatment import check_treatment
from growbridge.planning.validate import validate_run_sheet
from growbridge.ports import Actor, Denied, Finding
from growbridge.research.holdout import refuse_holdout_rows
from growbridge.workflow import denials
from growbridge.workflow.states import RoundState, StageState

MAX_ITEMS = 20
MAX_TEXT = 4000


@dataclass(frozen=True)
class Deps:
    """The real services the handlers call; ``compute``, ``runner``, ``sandbox`` and the literature
    services are optional and their tools return an error result while they are ``None``."""

    workflow: Any
    control: Any
    archive: Any
    tasks: Any
    clock: Any
    work_root: Path
    compute: Any = None
    runner: Any = None
    sandbox: Any = None
    holdout: Any = None
    alerts: Any = None  # the AlertBook; only the auditor's finding tool uses it
    timezone: str = "UTC"  # the reporting time zone: the models are shown times in it
    memory: Any = None  # MemorySources; read_round_history reads through it
    literature: Any = None  # LiteratureBackends; None while literature search is off
    sources: Any = None  # the SourceStore the literature tools archive what they read in
    literature_limits: Any = None  # LiteratureLimits
    budget: Any = None  # the CallBudget a web search's fee is charged to
    authority: Any = None  # AgentAuthorityService (simulated-only setpoint authority)
    model_actions: Any = None  # ModelActionLedger (write-ahead audit & deviation ledger)
    chamber_drivers: Mapping[str, Any] | None = None  # device_id -> ChamberDriver
    chamber_delegations: Mapping[Any, Any] | Callable[[str, str], Any] | None = None
    imagers: Any = None  # SharedImagerPool / imaging queue backend
    chambers_for_project: Callable[[str], Sequence[str] | None] | None = None
    team_spec: str = "classic-5"


def local_time(epoch: float | None, timezone: str) -> str | None:
    """``"YYYY-MM-DD HH:MM"`` of an epoch time in ``timezone``; None stays None."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M")


class ToolInput(BaseModel):
    """Base of every tool input: unknown fields (``role``, ``approved``, ...) fail validation."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class DraftInput(ToolInput):
    round_id: str
    run_sheet: RunSheet


def actor_for(role: str) -> Actor:
    return Actor(kind="model", id=role)


def unavailable(what: str) -> NoReturn:
    raise Denied("unavailable", f"no {what} configured", reason="unavailable", params={})


async def resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def findings_json(findings: Iterable[Finding], book: Rulebook | None = None) -> list[dict]:
    """Findings as plain dicts tagged with their rule ids, without repeats (the workflow runs
    the same checks)."""
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for finding in with_rules(findings, book or packaged_rulebook()):
        key = (finding.code, finding.message)
        if key not in seen:
            seen.add(key)
            out.append(finding.model_dump(mode="json"))
    return out


def sheet_protocol(deps: Deps, sheet: RunSheet) -> ResearchProtocol | None:
    """The sheet's protocol, only when it belongs to the sheet's project: a model-written sheet
    may name another project's protocol, which must read as unknown."""
    protocol = deps.workflow.store.protocol(sheet.protocol_id, sheet.protocol_version)
    if protocol is None or protocol.project_id != sheet.project_id:
        return None
    return protocol


def check_sheet(deps: Deps, sheet: RunSheet, round_id: str | None = None) -> tuple[Finding, ...]:
    """The program checks, whether the sheet applies its round's treatment (a model's sheet
    must; without ``round_id`` it must apply one of the protocol's treatments), and whether it
    has a measurement task for the protocol's hand-measured variables (a hint)."""
    own = validate_run_sheet(
        sheet, deps.control.capabilities(), deps.control.safety(), deps.workflow.catalog
    )
    store = deps.workflow.store
    protocol = sheet_protocol(deps, sheet)
    if protocol is None:
        return own  # the workflow refuses an unknown protocol on submission
    number = None if round_id is None else store.round_number(round_id)
    measured = check_measurement_tasks(sheet, protocol, deps.workflow.catalog)
    return (*own, *check_treatment(sheet, protocol, number, deps.workflow.catalog), *measured)


def submit_draft(deps: Deps, role: str, data: DraftInput) -> dict:
    """File a run-sheet draft for operator review; approval is never part of this."""
    sheet = data.run_sheet
    require_project(deps, sheet.project_id)  # before any lookup of what the sheet names
    require_round_project(deps, data.round_id)  # a draft goes only into the run's own project
    own = check_sheet(deps, sheet, data.round_id)
    book = deps.workflow.rulebook
    if any(finding.blocking for finding in own):
        return {"saved": False, "stage_id": sheet.stage_id, "findings": findings_json(own, book)}
    returned = deps.workflow.submit_run_sheet(data.round_id, sheet, actor_for(role))
    findings = findings_json([*own, *returned], book)
    if any(finding["blocking"] for finding in findings):
        return {"saved": False, "stage_id": sheet.stage_id, "findings": findings}
    state = deps.workflow.stage(sheet.stage_id).state.value
    return {"saved": True, "stage_id": sheet.stage_id, "state": state, "findings": findings}


def clip(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def require_round(deps: Deps, round_id: str, expected: RoundState, project_id: str) -> None:
    """The round must belong to the project, be in the expected state and have no live stage.

    Checked before anything is created, so a refusal leaves no orphan snapshot or report.
    """
    if deps.workflow.store.round(round_id).project_id != project_id:
        raise Denied(
            "scope",
            f"round {round_id} does not belong to this project",
            reason="not_this_project",
            params={"project_id": project_id},
        )
    state = deps.workflow.round_state(round_id)
    if state is not expected:
        raise Denied(
            "state",
            f"round {round_id} is {state.value}; this needs {expected.value}",
            reason="round_wrong_phase",
            params={"round_id": round_id, "state": state.value, "needed_state": expected.value},
        )
    if live := deps.workflow.store.live_in_round(round_id):
        raise denials.round_stage_live(live)


def experiment_project(deps: Deps, experiment_id: str) -> str | None:
    """The project that owns an experiment, known from the stage that runs it.

    Fails closed: an unknown experiment, or one claimed by stages of more than one project,
    has no owner and every scope check on it refuses.
    """
    owners = {
        stage.project_id
        for stage in deps.workflow.store.stages_in(StageState)
        if stage.experiment_id == experiment_id
    }
    return next(iter(owners)) if len(owners) == 1 else None


# --- the running task is bound by the server ------------------------------------------------
#
# The dispatcher binds the task it runs for the duration of the run. A task id (or a project,
# round, stage or experiment id) in tool input is only ever compared with that binding, so the
# model can never name a task of its own. A context variable keeps concurrent runs apart: each
# asyncio task has its own copy, and the tools themselves stay shared (built once per runtime).

_BOUND: ContextVar[str | None] = ContextVar("growbridge_bound_task", default=None)
_BOUND_PERMIT: ContextVar[Any] = ContextVar("growbridge_bound_permit", default=None)


@contextmanager
def bind_task(task_id: str) -> Iterator[None]:
    token = _BOUND.set(task_id)
    try:
        yield
    finally:
        _BOUND.reset(token)


def bound_task_id() -> str | None:
    return _BOUND.get()


@contextmanager
def bind_permit(permit: Any) -> Iterator[None]:
    token = _BOUND_PERMIT.set(permit)
    try:
        yield
    finally:
        _BOUND_PERMIT.reset(token)


def bound_permit() -> Any:
    return _BOUND_PERMIT.get()


def bound_task(deps: Deps) -> ResearchTask:
    """The task of the running dispatch; a call outside one is refused."""
    task_id = _BOUND.get()
    if task_id is None:
        raise Denied(
            "scope",
            "no task is running: tools only work inside a dispatched run",
            reason="no_run",
            params={},
        )
    return deps.tasks.get(task_id)


def require_bound(deps: Deps, task_id: str) -> ResearchTask:
    """``task_id`` from the model must be the running task, and nothing else."""
    task = bound_task(deps)
    if task_id != task.id:
        raise Denied(
            "scope",
            "task_id is not the task this run was started for",
            reason="not_this_run",
            params={},
        )
    return task


def require_project(deps: Deps, project_id: str) -> ResearchTask:
    """A project named by the model must be the running task's project."""
    task = bound_task(deps)
    if project_id != task.project_id:
        raise Denied(
            "scope",
            "that project is not the project of this run",
            reason="not_this_project",
            params={"project_id": project_id},
        )
    return task


def require_round_project(deps: Deps, round_id: str) -> None:
    """A round named by the model must belong to the running task's project."""
    bound_task(deps)  # an unbound call is refused before any lookup
    require_project(deps, deps.workflow.store.round(round_id).project_id)


def require_stage_project(deps: Deps, stage_id: str) -> None:
    """A stage named by the model must belong to the running task's project."""
    bound_task(deps)
    require_project(deps, deps.workflow.stage(stage_id).project_id)


def require_experiment_project(deps: Deps, experiment_id: str) -> None:
    """An experiment named by the model must have exactly one owner: the run's project."""
    owner = experiment_project(deps, experiment_id)
    if owner is None or owner != bound_task(deps).project_id:
        raise Denied(
            "scope",
            "that experiment is not available to this run",
            reason="not_this_run",
            params={},
        )


def project_chambers(deps: Deps, project_id: str) -> tuple[str, ...] | None:
    """Resolve chamber ``device_id``s for ``project_id``, or None in single-device mode."""
    if deps.chambers_for_project is not None:
        resolved = deps.chambers_for_project(project_id)
        if resolved is not None:
            return tuple(dict.fromkeys(str(cid) for cid in resolved if str(cid).strip()))
    if deps.authority is not None and deps.chamber_drivers is not None:
        now = float(deps.clock.now())
        assigned: list[str] = []
        for dev_id in deps.chamber_drivers:
            assignment = deps.authority.assignment_of(dev_id)
            if (
                assignment is not None
                and assignment.project_id == project_id
                and assignment.active_at(now)
            ):
                assigned.append(dev_id)
        return tuple(assigned)
    from growbridge.agents.context import owner_chambers

    access = getattr(deps.workflow, "access", None)
    if access is not None and getattr(access, "locks", None) is not None:
        # Multi-user mode: fail closed (empty tuple denies all chambers; never return None).
        return owner_chambers(deps.workflow, project_id)
    return None


def require_chamber_project(deps: Deps, device_id: str) -> ResearchTask:
    """Verify ``device_id`` belongs to the bound task's project before reading or acting on it."""
    task = bound_task(deps)
    if deps.authority is not None:
        assignment = deps.authority.assignment_of(device_id)
        now = float(deps.clock.now())
        if assignment is None:
            raise Denied(
                "scope",
                f"chamber {device_id} is not assigned to any project",
                reason="unknown_device",
                params={"device_id": device_id},
            )
        if assignment.project_id != task.project_id or not assignment.active_at(now):
            raise Denied(
                "scope",
                f"chamber {device_id} does not belong to project {task.project_id}",
                reason="not_this_project",
                params={"project_id": task.project_id},
            )
        return task

    allowed = project_chambers(deps, task.project_id)
    if allowed is not None:
        if device_id not in allowed:
            raise Denied(
                "scope",
                f"chamber {device_id} does not belong to project {task.project_id}",
                reason="not_this_project",
                params={"project_id": task.project_id},
            )
        return task

    single = getattr(deps.control, "device_id", None)
    if single is not None and device_id != single:
        raise Denied(
            "scope",
            f"chamber {device_id} is not available to project {task.project_id}",
            reason="unknown_device",
            params={"device_id": device_id},
        )
    return task


def _refuse_holdout_rows(deps: Deps, snap: Snapshot, project_id: str) -> None:
    """A snapshot frozen without the development filter may hold outcomes of a holdout batch."""
    path = deps.archive.root / "snapshots" / snap.id / "measurements.jsonl"
    refuse_holdout_rows(deps.holdout, project_id, snap.id, path)


def scoped_snapshot(deps: Deps, task: ResearchTask, snapshot_id: str) -> Snapshot:
    """The snapshot a model names, if it belongs to the task's project and is fit for development.

    Unknown ids and other projects' snapshots look the same to the caller. Nothing of the
    snapshot is mounted or read before this passes.
    """
    snap = deps.archive.snapshot(snapshot_id)
    if snap is None or experiment_project(deps, snap.experiment_id) != task.project_id:
        raise Denied(
            "scope",
            f"snapshot {snapshot_id} is not available to task {task.id}",
            reason="not_this_run",
            params={},
        )
    _refuse_holdout_rows(deps, snap, task.project_id)
    return snap
