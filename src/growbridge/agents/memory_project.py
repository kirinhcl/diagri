"""All rounds of a project in short, a page at a time, newest first: what ``list_project_rounds``
shows a model role.

Each round has its stages, the snapshots frozen from it, the state of each snapshot's
pre-registered run and its report's label and conclusion. A stage whose place in the protocol was
never recorded has none here; it is not guessed. Nothing is read from a snapshot's files and
nothing about held-out data is said, except that a report read a holdout, as ``memory_rounds``
says it. The report files are read beforehand (``read_reports``), off the event loop.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from growbridge.agents.memory_rounds import judge_report, read_report
from growbridge.agents.memory_sources import MemorySources
from growbridge.archive.models import Artifact, Snapshot
from growbridge.workflow import denials
from growbridge.workflow.naming import protocol_name, sheet_places

MAX_PAGE = 20
DEFAULT_PAGE = 10
MAX_STAGES = 6  # listed per round, the newest
MAX_SNAPSHOTS = 5  # listed per round, the newest
REPORT_KEYS = ("label", "conclusion")
# A run's state in the words of the listing; ``ConfirmatoryRunner.status`` gives the keys.
RUN_STATES = {"none": "missing", "running": "pending", "succeeded": "done", "failed": "failed"}

Reports = Mapping[str, dict | None]  # artifact id -> its body (None: missing or changed)


@dataclass(frozen=True)
class Page:
    """Which rounds a call shows."""

    round_ids: tuple[str, ...]
    in_project: int
    older: int  # rounds older than the last one shown


def rounds_page(src: MemorySources, project_id: str, before: str | None, limit: int) -> Page:
    """The newest ``limit`` rounds, or the newest ones made before the round ``before``; another
    project's round reads as an unknown one."""
    store = src.workflow.store
    if before is not None and store.round(before).project_id != project_id:
        raise denials.unknown("round", before)
    rows = store.db.query(
        "SELECT id FROM wf_rounds WHERE project_id = ? ORDER BY rowid DESC", (project_id,)
    )
    ids = [row["id"] for row in rows]
    start = 0 if before is None else ids.index(before) + 1
    shown = tuple(ids[start : start + limit])
    return Page(shown, len(ids), len(ids) - start - len(shown))


def report_artifacts(src: MemorySources, page: Page) -> dict[str, Artifact]:
    """The registered reports of the page's rounds."""
    ids = (src.workflow.store.round(round_id).report_artifact_id for round_id in page.round_ids)
    found = (src.archive.artifact(artifact_id) for artifact_id in ids if artifact_id is not None)
    return {artifact.id: artifact for artifact in found if artifact is not None}


def read_reports(artifacts: Mapping[str, Artifact]) -> dict[str, dict | None]:
    """The reports' files, each checked against its digest. Files only, so a thread may do it."""
    return {artifact_id: read_report(artifact) for artifact_id, artifact in artifacts.items()}


def project_rounds(
    src: MemorySources, runner: Any, project_id: str, page: Page, reports: Reports
) -> dict:
    """The page as the model reads it. ``runner`` is the ``ConfirmatoryRunner`` or None."""
    return {
        "rounds": [_round(src, runner, project_id, r, reports) for r in page.round_ids],
        "rounds_in_project": page.in_project,
        "older_rounds_left_out": page.older,
        "next_before_round_id": page.round_ids[-1] if page.older else None,
    }


def _round(
    src: MemorySources, runner: Any, project_id: str, round_id: str, reports: Reports
) -> dict:
    store = src.workflow.store
    rnd = store.round(round_id)
    protocol = store.protocol(rnd.protocol_id, rnd.protocol_version)
    stages = store.stages_of_round(round_id)
    return {
        "round_id": round_id,
        "state": rnd.state.value,
        "protocol_id": rnd.protocol_id,
        "protocol_name": protocol_name(rnd.protocol_id, src.language),  # what the operator sees
        "protocol_version": rnd.protocol_version,
        "protocol_round": store.round_number(round_id),
        "awaiting_choice": rnd.awaiting_choice,
        **_stages(stages, protocol),
        **_snapshots(src, runner, project_id, stages, protocol),
        "report": _report(src, project_id, rnd.report_artifact_id, reports),
    }


def _stages(stages: Any, protocol: Any) -> dict:
    """The newest stages in the order they were filed; one stopped and redone is there twice."""
    phases = () if protocol is None else tuple(protocol.stages)
    rows = [
        {
            "stage_id": stage.stage_id,
            "state": stage.state.value,
            "stage_index": place["stage_index"],
            "stage_name": place["phase"],
            "attempt": place["attempt"],
            "experiment_id": stage.experiment_id,
        }
        for stage, place in zip(stages, sheet_places(phases, stages), strict=True)
    ]
    return {"stages": rows[-MAX_STAGES:], "older_stages_left_out": max(len(rows) - MAX_STAGES, 0)}


def _snapshots(
    src: MemorySources, runner: Any, project_id: str, stages: Any, protocol: Any
) -> dict:
    """The newest snapshots of the round's experiments. An experiment that another project's
    stages claim too has no owner, so its snapshots are not listed, as no tool may read them."""
    store = src.workflow.store
    experiments = tuple(dict.fromkeys(stage.experiment_id for stage in stages))
    own = [e for e in experiments if tuple(store.projects_of_experiment(e)) == (project_id,)]
    found = [snap for experiment in own for snap in src.archive.snapshots(experiment)]
    newest = sorted(found, key=lambda s: (s.created_at, s.version), reverse=True)[:MAX_SNAPSHOTS]
    listed = {
        "snapshots": [_snapshot(src, runner, protocol, snap) for snap in newest],
        "older_snapshots_left_out": len(found) - len(newest),
    }
    return listed if len(own) == len(experiments) else {**listed, "snapshots_unavailable": True}


def _snapshot(src: MemorySources, runner: Any, protocol: Any, snap: Snapshot) -> dict:
    """A snapshot is of an experiment. One with stages in several rounds (older data only) cannot
    be given to one of them, and a report on it is refused, so it says so."""
    listed = {
        "snapshot_id": snap.id,
        "version": snap.version,
        "experiment_id": snap.experiment_id,
        "complete": snap.complete,  # the runner refuses to start an incomplete one's run
        "invalidated": src.archive.is_invalid(snap.id),
        "confirmatory_run": _run_state(runner, protocol, snap.id),
    }
    if len(src.workflow.store.round_ids_of_experiment(snap.experiment_id)) > 1:
        return {**listed, "experiment_in_several_rounds": True}
    return listed


def _run_state(runner: Any, protocol: Any, snapshot_id: str) -> str:
    """Where the snapshot's one pre-registered run stands, under its round's protocol version."""
    if runner is None or protocol is None:
        return "unknown"
    if runner.frozen_info(protocol) is None:
        return "not_registered"
    return RUN_STATES[runner.status(snapshot_id, protocol)]


def _report(
    src: MemorySources, project_id: str, artifact_id: str | None, reports: Reports
) -> dict | None:
    """The report's label and conclusion, or why it cannot be used; None without a report."""
    if artifact_id is None:
        return None
    artifact = src.archive.artifact(artifact_id)
    downgrade, body = judge_report(src, project_id, artifact, reports.get(artifact_id))
    return downgrade or {key: (body or {}).get(key) for key in REPORT_KEYS}
