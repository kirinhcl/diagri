"""Researcher tool handlers (architecture doc §9): inspect and freeze data, query evidence, run
exploratory analysis in the sandbox, use CSC compute, and publish a report (see
``handlers_report``).

The model can only produce exploratory analyses. Freezing takes the window and sampling limits
from the stage's run sheet, never from tool input, and leaves holdout outcomes out of the data.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from pathlib import Path

from pydantic import Field

from growbridge.agents.handlers_common import (
    Deps,
    ToolInput,
    clip,
    local_time,
    require_bound,
    require_round,
    resolve,
    scoped_snapshot,
    unavailable,
)
from growbridge.agents.handlers_evidence import query_evidence_tool
from growbridge.agents.handlers_report import (
    PublishInput,
    own_task,
    publish,
    refuse_invalidated,
)
from growbridge.agents.tools import Tool
from growbridge.archive import snapshot as snapshots
from growbridge.archive.db import when_free
from growbridge.archive.ids import new_id
from growbridge.compute import refusals as compute_refusals
from growbridge.planning import manual_tasks
from growbridge.planning.window import MEASUREMENT_GRACE_SECONDS
from growbridge.ports import Denied
from growbridge.research.holdout import refuse_holdout_rows
from growbridge.workflow.states import RoundState

ROLE = "researcher"
DEFAULT_MIN_COVERAGE = 0.9  # the server's threshold for a complete snapshot
MAX_LISTED_OUTSIDE = 20  # measurements left outside the window that inspect_stage_data names
MAX_SCRIPT_CHARS = 20_000
MAX_TIMEOUT_SECONDS = 600.0
MAX_OUTPUT = 2000
# File names run_local_analysis and fetch_compute_artifacts list; the rest are only counted,
# so a script or job that writes thousands of files cannot flood the model's context.
MAX_LISTED_FILES = 200
ATTEMPT_ID = r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$"  # used as a directory name: no separators


class FreezeInput(ToolInput):
    task_id: str  # the researcher task this freeze belongs to; the stage must be its project's
    stage_id: str
    round_id: str | None = None  # advance this round (数据核验 -> 研究分析) when the data is whole


class InspectInput(ToolInput):
    task_id: str  # the researcher task; the stage must be its project's
    stage_id: str


class LocalAnalysisInput(ToolInput):
    task_id: str  # the researcher task this analysis belongs to; the snapshot must be its project's
    snapshot_id: str
    script: str = Field(max_length=MAX_SCRIPT_CHARS)
    timeout_seconds: float = Field(default=60.0, gt=0, le=MAX_TIMEOUT_SECONDS)


class ParamItem(ToolInput):
    name: str
    value: bool | int | float | str


class InputRef(ToolInput):
    name: str
    ref: str


class SubmitJobInput(ToolInput):
    task_id: str
    template_id: str
    params: tuple[ParamItem, ...] = ()
    inputs: tuple[InputRef, ...] = ()


class AttemptInput(ToolInput):
    task_id: str  # the researcher task; the attempt must be one of its project's
    attempt_id: str = Field(pattern=ATTEMPT_ID)


def _role_task(deps: Deps, task_id: str, expected_role: str = ROLE):
    if expected_role == ROLE:
        return own_task(deps, task_id)
    task = require_bound(deps, task_id)
    if task.owner_role != expected_role:
        raise Denied(
            "scope",
            f"this run does not belong to {expected_role}",
            reason="wrong_task_kind",
            params={"task_kind": None},
        )
    return task


async def _local_analysis(
    deps: Deps, data: LocalAnalysisInput, *, expected_role: str = ROLE
) -> dict:
    """Binding and scope checks run on the event loop; hashing and the sandbox are threaded.

    ``sandbox.run`` blocks for up to ``MAX_TIMEOUT_SECONDS``, and hashing a large snapshot takes
    a while too. ``serve`` runs the executor tick and the model roles in one event loop, so
    running either inline would stop the protection rules and the pump interlock: safety must
    never wait for a model.
    """
    task = _role_task(deps, data.task_id, expected_role)
    scoped_snapshot(deps, task, data.snapshot_id)  # before anything is mounted or read
    if deps.sandbox is None:
        unavailable("sandbox")
    if not await snapshots.verify_in_thread(deps.archive, data.snapshot_id):
        raise Denied(
            "snapshot_incomplete",
            f"snapshot {data.snapshot_id} fails verification",
            reason="snapshot_fails_verification",
            params={"snapshot_id": data.snapshot_id},
        )
    # again: a holdout may have been registered during the hash
    scoped_snapshot(deps, _role_task(deps, data.task_id, expected_role), data.snapshot_id)
    run_id = new_id("local")
    out_dir = deps.work_root / "local" / run_id / "out"
    out_dir.mkdir(parents=True)
    script = deps.work_root / "local" / run_id / "analysis.py"
    script.write_text(data.script, encoding="utf-8")
    snapshot_dir = deps.archive.root / "snapshots" / data.snapshot_id
    result = await asyncio.to_thread(
        deps.sandbox.run, script, snapshot_dir, out_dir, data.timeout_seconds
    )
    return {
        "run_id": run_id,
        "label": "exploratory",
        "exit_code": result.exit_code,
        "timed_out": result.timed_out,
        "stopped_by": result.stopped_by,  # the sandbox limit that stopped the script, if any
        "stdout": clip(result.stdout, MAX_OUTPUT),
        "stderr": clip(result.stderr, MAX_OUTPUT),
        **_listed_files(p.name for p in out_dir.iterdir()),
    }


def _listed_files(names: Iterable[str]) -> dict:
    """The first MAX_LISTED_FILES names in sorted order, with the total and whether it was cut."""
    files = sorted(names)
    return {
        "files": files[:MAX_LISTED_FILES],
        "files_total": len(files),
        "files_truncated": len(files) > MAX_LISTED_FILES,
    }


def _started_stage(deps: Deps, task_id: str, stage_id: str, *, expected_role: str = ROLE):
    """The stage, when it belongs to the task's project and has started."""
    task = _role_task(deps, task_id, expected_role)
    stage = deps.workflow.stage(stage_id)
    if stage.project_id != task.project_id:  # before anything is read, written or touched
        raise Denied(
            "scope",
            f"stage {stage_id} is not available to task {task.id}",
            reason="not_this_run",
            params={},
        )
    if stage.started_at is None:
        raise Denied(
            "state",
            f"stage {stage_id} never started; there is no data yet",
            reason="stage_not_started",
            params={"stage_id": stage_id},
        )
    return task, stage


def _end(stage) -> float:
    """Where a started stage's data window ends (``StageRuntime.window_end``)."""
    end = stage.window_end()
    if end is None:  # _started_stage refuses a stage that never started
        raise Denied(
            "state",
            f"stage {stage.stage_id} never started; there is no data yet",
            reason="stage_not_started",
            params={"stage_id": stage.stage_id},
        )
    return end


def _window(deps: Deps, stage) -> tuple:
    """The arguments ``freeze`` and ``preview`` share: all from the stage, none from input."""
    sheet = stage.run_sheet
    keep = None if deps.holdout is None else deps.holdout.development_filter(stage.project_id)
    args = (
        deps.archive,
        stage.experiment_id,
        stage.started_at,
        _end(stage),
        sheet.sampling.interval_seconds,
        sheet.sampling.max_gap_seconds,
    )
    return args, keep


def _schedule(stage) -> tuple[manual_tasks.Occurrence, ...]:
    """The manual task occurrences the run sheet plans in the stage window."""
    return manual_tasks.occurrences(stage.run_sheet, stage.started_at, _end(stage))


def _manual_summary(deps: Deps, stage) -> dict:
    items = _schedule(stage)
    end = _end(stage)
    records = deps.archive.task_records(stage.experiment_id, stage.started_at, end)
    rows = manual_tasks.statuses(items, records, deps.clock.now(), end)
    counts: dict[str, dict[str, int]] = {}
    for item, _, state in rows:
        kind = counts.setdefault(item.kind, {})
        kind[state] = kind.get(state, 0) + 1
    missed, judged, _ = manual_tasks.missed(items, records, end, deps.clock.now())
    # judged: occurrences settled now (done, late, skipped, not run or past their deadline)
    return {"planned": len(items), "by_kind": counts, "judged": judged, "not_done_in_time": missed}


async def _inspect(deps: Deps, data: InspectInput, *, expected_role: str = ROLE) -> dict:
    _, stage = _started_stage(deps, data.task_id, data.stage_id, expected_role=expected_role)
    return await stage_preview(deps, stage)


async def stage_preview(deps: Deps, stage) -> dict:
    """What a freeze of the started stage would hold now; the caller has checked the scope. The
    samples are read in a thread; the few other records after it, on the event loop, so the
    held-out outcomes are the ones registered by then."""
    (archive, experiment_id, *limits), _ = _window(deps, stage)
    samples = await snapshots.sample_summary_in_thread(archive, experiment_id, *limits)
    _, keep = _window(deps, stage)
    summary = snapshots.preview(
        archive,
        experiment_id,
        *limits,
        DEFAULT_MIN_COVERAGE,
        measurement_filter=keep,
        measurement_grace=MEASUREMENT_GRACE_SECONDS,
        catalog=deps.workflow.catalog,
        samples=samples,
    )
    start, end = limits[0], limits[1]
    left_out = snapshots.outside_window(
        archive, experiment_id, start, end, MEASUREMENT_GRACE_SECONDS, keep
    )
    # every stage of a round shares one experiment: a measurement timed before this stage
    # started is an earlier stage's, so it is counted, not judged
    outside = [m for m in left_out if m["measured_at"] >= start]
    zone = deps.timezone  # the model is shown times in it, beside the epochs (RND-18)
    summary["window_local"] = [local_time(at, zone) for at in summary["window"]]
    summary["gaps_local"] = [[local_time(a, zone), local_time(b, zone)] for a, b in summary["gaps"]]
    summary["measurements_outside_window"] = [
        {**m, "measured_at_local": local_time(m["measured_at"], zone)}
        for m in outside[:MAX_LISTED_OUTSIDE]
    ]
    summary["measurements_outside_count"] = len(outside)
    summary["measurements_before_stage"] = len(left_out) - len(outside)
    summary["manual_tasks"] = _manual_summary(deps, stage)
    frozen = archive.snapshots(experiment_id)
    return {
        "stage_id": stage.stage_id,
        "stage_state": stage.state.value,
        "experiment_id": experiment_id,
        "clock_synced": deps.clock.synced,
        **summary,
        "snapshots": [{"snapshot_id": s.id, "version": s.version} for s in frozen],
    }


def _may_freeze(deps: Deps, data: FreezeInput, *, expected_role: str = ROLE) -> tuple:
    """The task and its started stage, when the round given is still in data verification."""
    task, stage = _started_stage(deps, data.task_id, data.stage_id, expected_role=expected_role)
    if data.round_id is not None:
        require_round(deps, data.round_id, RoundState.DATA_VERIFICATION, task.project_id)
    return task, stage


async def _advance(
    deps: Deps, round_id: str, project_id: str, snapshot_id: str, whole: bool
) -> str:
    """Move the round on to analysis. The snapshot is stored by now, so a program that holds the
    workflow database is waited out; one event id moves the round at most once. What other
    coroutines may have changed during the hash or this wait is checked in the same step."""
    if not whole:
        return deps.workflow.round_state(round_id).value
    event = f"snapshot_frozen:{round_id}:{snapshot_id}"

    def move() -> str:
        require_round(deps, round_id, RoundState.DATA_VERIFICATION, project_id)
        refuse_invalidated(deps, snapshot_id)
        return deps.workflow.mark_snapshot_frozen(round_id, snapshot_id, event).value

    what = f"the step of round {round_id} to analysis with snapshot {snapshot_id}"
    return await when_free(deps.workflow.db, move, what)


async def _freeze(deps: Deps, data: FreezeInput, *, expected_role: str = ROLE) -> dict:
    """The files are written in a thread. ``admit`` checks everything again right before the
    snapshot is registered: a refusal then leaves no snapshot behind. Action records the archive
    lacks are written first; what it still lacks does not stop the freeze, the manifest names it."""
    _may_freeze(deps, data, expected_role=expected_role)
    await deps.control.catch_up_archive()
    task, stage = _may_freeze(
        deps, data, expected_role=expected_role
    )  # again: other coroutines ran meanwhile
    (archive, experiment_id, *limits), keep = _window(deps, stage)

    def admit(directory: Path) -> None:
        now, _ = _may_freeze(deps, data, expected_role=expected_role)
        rows = directory / "measurements.jsonl"
        refuse_holdout_rows(deps.holdout, now.project_id, directory.name, rows)

    shot = await snapshots.freeze_in_thread(
        archive,
        experiment_id,
        deps.clock,
        *limits,
        DEFAULT_MIN_COVERAGE,
        admit=admit,
        missing=lambda: deps.control.unarchived_actions(experiment_id),
        compared=deps.control.actions_compared,
        measurement_filter=keep,
        schedule=_schedule(stage),
        measurement_grace=MEASUREMENT_GRACE_SECONDS,
        declared=deps.workflow.store.declared_variables(experiment_id),
        catalog=deps.workflow.catalog,
    )
    verified = await snapshots.verify_in_thread(deps.archive, shot.id)
    whole = shot.complete and verified
    body = {
        "snapshot_id": shot.id,
        "experiment_id": shot.experiment_id,
        "version": shot.version,
        "complete": shot.complete,
        "coverage": shot.coverage,
        "gap_count": len(shot.gaps),
        "verified": verified,
    }
    if verified and (lacking := snapshots.actions_not_archived(archive, shot.id)):
        body["actions_not_archived"] = len(lacking)
    if verified and not snapshots.actions_compared(archive, shot.id):
        body["actions_not_fully_compared"] = True
    if data.round_id is not None:
        where = (data.round_id, task.project_id, shot.id)
        body["round_state"] = await _advance(deps, *where, whole)
    return body


def _compute(deps: Deps):
    if deps.compute is None:
        unavailable("compute service")
    return deps.compute


def _own_attempt(deps: Deps, task_id: str, attempt_id: str):
    """The compute service, once the attempt was submitted under a task of the bound task's
    project. Another project's attempt, and one whose task is gone, answer as an unknown
    attempt, before anything is polled, fetched or written."""
    compute = _compute(deps)
    task = own_task(deps, task_id)
    owner_id = compute.attempt_task(attempt_id, ROLE)  # an unknown attempt is refused here
    try:
        owner = deps.tasks.get(owner_id)
    except Denied:  # the attempt's task is gone: answered like the attempt itself
        raise compute_refusals.attempt_not_found(attempt_id) from None
    if owner.project_id != task.project_id:
        raise compute_refusals.attempt_not_found(attempt_id)
    return compute


def build_researcher_tools(deps: Deps) -> list[Tool]:
    async def submit_job(data: SubmitJobInput) -> dict:
        compute = _compute(deps)
        own_task(deps, data.task_id)
        params = {p.name: p.value for p in data.params}
        inputs = {i.name: i.ref for i in data.inputs}
        attempt = await resolve(
            compute.submit_compute_job(data.task_id, ROLE, data.template_id, params, inputs)
        )
        return {
            "attempt_id": attempt.id,
            "phase": attempt.phase,
            "task_state": attempt.task_state.value,
        }

    async def get_job(data: AttemptInput) -> dict:
        compute = _own_attempt(deps, data.task_id, data.attempt_id)
        attempt = await resolve(compute.get_compute_job(data.attempt_id, ROLE))
        return {
            "attempt_id": attempt.id,
            "phase": attempt.phase,
            "task_state": attempt.task_state.value,
            "error": clip(attempt.error, MAX_OUTPUT),
        }

    async def fetch(data: AttemptInput) -> dict:
        compute = _own_attempt(deps, data.task_id, data.attempt_id)  # before the folder is made
        out_dir = deps.work_root / "compute" / data.attempt_id
        out_dir.mkdir(parents=True, exist_ok=True)
        files = await resolve(compute.fetch_compute_artifacts(data.attempt_id, ROLE, out_dir))
        return {"attempt_id": data.attempt_id, **_listed_files(files)}

    return [
        Tool(
            "inspect_stage_data",
            "Read-only summary of a started stage's data over the window freeze_dataset would "
            "use: coverage and gaps, trusted and untrusted sample counts with reasons, ranges "
            "per sensor channel, manual measurements per metric (and the measurements left "
            "outside the window by their time; ones timed before the stage started belong to "
            "an earlier stage and are only counted), actions and interventions, "
            "the planned manual tasks and how many were done in time, "
            "and the snapshots already frozen. Writes nothing; use it to check the data before "
            "freezing. Pass the researcher task_id you are working on.",
            InspectInput,
            lambda d: _inspect(deps, d),
        ),
        Tool(
            "freeze_dataset",
            "Freeze a stage's data into a snapshot and verify it (the window runs from the "
            "stage's start to its actual end, measurements up to two hours later; limits come "
            "from its run sheet; the snapshot also holds the manual task records). The freeze "
            "itself checks coverage, gaps and file digests and "
            "returns complete/verified; it never fails because the data is poor, and freezing "
            "again later writes a new version. Pass round_id to advance a round in "
            "data_verification when the snapshot is complete and verified. Pass the researcher "
            "task_id you are working on; a stage or round of another project is refused.",
            FreezeInput,
            lambda d: _freeze(deps, d),
            writes=True,
        ),
        query_evidence_tool(deps),
        Tool(
            "run_local_analysis",
            "Run an exploratory Python script in the sandbox on a snapshot of your task's project. "
            "Pass the researcher task_id you are working on; a snapshot of another project, "
            "an unknown snapshot or one holding held-out outcomes is refused. The script gets "
            "the snapshot directory as sys.argv[1] (read only) and an empty output directory as "
            "sys.argv[2], which is also its working directory; it has no network and no "
            "environment variables. The snapshot holds manifest.json and one JSON line per record "
            "in samples.jsonl, samples_untrusted.jsonl, actions.jsonl, measurements.jsonl, "
            "interventions.jsonl and frozen_periods.jsonl (and manual_tasks.jsonl and "
            "task_records.jsonl in a snapshot that records manual tasks). You get back stdout, "
            "stderr and the names of the files written to sys.argv[2] in sorted order, at most "
            f"{MAX_LISTED_FILES}; files_total counts them all and files_truncated says whether "
            "the list was cut.",
            LocalAnalysisInput,
            lambda d: _local_analysis(deps, d),
            sandbox=True,
        ),
        Tool(
            "submit_compute_job",
            "Submit a compute job from an approved template.",
            SubmitJobInput,
            submit_job,
            writes=True,
            external=True,
        ),
        Tool(
            "get_compute_job",
            "Read the state of a compute job. Pass the researcher task_id you are working on; "
            "a job of another project is unknown.",
            AttemptInput,
            get_job,
            external=True,
        ),
        Tool(
            "fetch_compute_artifacts",
            "Fetch and verify the outputs of a compute job. Pass the researcher task_id you are "
            "working on; a job of another project is unknown. You get back the names of the "
            f"fetched files in sorted order, at most {MAX_LISTED_FILES}; files_total counts "
            "them all and files_truncated says whether the list was cut.",
            AttemptInput,
            fetch,
            writes=True,
            external=True,
        ),
        Tool(
            "publish_research_report",
            "Publish the round's report; label and numbers are computed from frozen data.",
            PublishInput,
            lambda d: publish(deps, d),
            writes=True,
        ),
    ]
