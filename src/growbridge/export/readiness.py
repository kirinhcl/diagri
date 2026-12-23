"""Whether a round can be exported, and which snapshots its stages froze.

``export_state`` is for pages: table lookups only, never a re-hash. ``check_exportable`` is for
the moment of export, and re-hashes the round's snapshot.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import Model, Snapshot
from growbridge.archive.store import Archive
from growbridge.ports import Denied
from growbridge.workflow import denials
from growbridge.workflow.naming import round_phases, sheet_places
from growbridge.workflow.store import StageRow, WorkflowStore


class ExportState(Model):
    ready: bool
    reason: str | None = None


@dataclass(frozen=True)
class StageLabel:
    """Which stage of the protocol a run sheet stands for, as the export names it."""

    stage_index: int | None = None  # its place in the protocol, from 1; None: not recorded
    phase: str | None = None  # the protocol's name for that place
    sheet_number: int | None = None  # which run sheet of the round, from 1; None: not certain


@dataclass(frozen=True)
class RoundSnapshots:
    included: tuple[tuple[StageLabel, Snapshot], ...]  # in the order of the run sheets
    skipped: tuple[tuple[str, str], ...]  # (snapshot id, reason) of freezes left out
    unfrozen: tuple[StageLabel, ...] = ()  # started stages with no complete, sound freeze


def export_state(store: WorkflowStore, archive: Archive | None, round_id: str) -> ExportState:
    snapshot_id = store.round(round_id).snapshot_id
    if snapshot_id is None:
        return ExportState(ready=False, reason="export_not_ready")
    if archive is None:
        return ExportState(ready=False, reason="archive_not_mounted")
    if archive.is_invalid(snapshot_id):
        return ExportState(ready=False, reason="snapshot_invalidated")
    return ExportState(ready=True)


def _invalidated(snapshot_id: str) -> Denied:
    return Denied(
        "state",
        f"snapshot {snapshot_id} was invalidated by a later correction",
        reason="snapshot_invalidated",
        params={"snapshot_id": snapshot_id},
    )


def _fails_verification(snapshot_id: str) -> Denied:
    return Denied(
        "snapshot_incomplete",
        f"snapshot {snapshot_id} fails verification",
        reason="snapshot_fails_verification",
        params={"snapshot_id": snapshot_id},
    )


def check_exportable(store: WorkflowStore, archive: Archive, round_id: str) -> str:
    """The round's snapshot id, re-hashed; a ``Denied`` says why it cannot be exported."""
    snapshot_id = store.round(round_id).snapshot_id
    if snapshot_id is None:
        raise denials.export_not_ready(round_id)
    if archive.is_invalid(snapshot_id):
        raise _invalidated(snapshot_id)
    if not snapshots.verify(archive, snapshot_id):
        raise _fails_verification(snapshot_id)
    return snapshot_id


def _window_start(archive: Archive, snapshot_id: str) -> float | None:
    path = archive.root / "snapshots" / snapshot_id / snapshots.MANIFEST
    try:
        return float(json.loads(path.read_text(encoding="utf-8"))["window"][0])
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def _problem(archive: Archive, snapshot_id: str) -> str | None:
    if archive.is_invalid(snapshot_id):
        return "snapshot_invalidated"
    if not snapshots.verify(archive, snapshot_id):
        return "snapshot_fails_verification"
    return None


def _window_freezes(archive: Archive, stage: StageRow) -> list[Snapshot]:
    """Freezes of the stage's own window, newest first."""
    found = [
        s
        for s in archive.snapshots(stage.experiment_id)
        if _window_start(archive, s.id) == stage.started_at
    ]
    return sorted(found, key=lambda s: s.version, reverse=True)


def _pick(
    archive: Archive, stage: StageRow, own: str | None
) -> tuple[Snapshot | None, list[tuple[str, str]]]:
    """The round's own snapshot when it belongs to this stage, else the newest sound freeze;
    and every other freeze of the window that is left out, with why."""
    freezes = _window_freezes(archive, stage)
    mine = [s for s in freezes if s.id == own]
    chosen: Snapshot | None = mine[0] if mine else None
    skipped: list[tuple[str, str]] = []
    for snap in freezes:
        problem = _left_out(archive, snap, chosen)
        if problem is None:
            chosen = snap
        elif problem != "older":
            skipped.append((snap.id, problem))
    return chosen, skipped


def _left_out(archive: Archive, snap: Snapshot, chosen: Snapshot | None) -> str | None:
    """None when ``snap`` is the one to take now; otherwise why it is left out."""
    if chosen is not None:
        if snap.id == chosen.id or snap.version < chosen.version:
            return "older"  # the chosen one, or a freeze it replaces: nothing to say
        return "newer_freeze_not_used"
    if not snap.complete:
        return "snapshot_not_complete"
    return _problem(archive, snap.id)


def round_snapshots(store: WorkflowStore, archive: Archive, round_id: str) -> RoundSnapshots:
    rnd = store.round(round_id)
    included: list[tuple[StageLabel, Snapshot]] = []
    skipped: list[tuple[str, str]] = []
    unfrozen: list[StageLabel] = []
    stages = store.stages_of_round(round_id)
    labels = _labels(round_phases(store, rnd), stages)
    for label, stage in zip(labels, stages, strict=True):
        if stage.started_at is None:
            continue
        snap, left_out = _pick(archive, stage, rnd.snapshot_id)
        skipped.extend(left_out)
        if snap is None:
            unfrozen.append(label)
        else:
            included.append((label, snap))
    own = archive.snapshot(rnd.snapshot_id) if rnd.snapshot_id else None
    if own is not None and own.id not in {s.id for _, s in included}:
        # always exported, under its experiment's stage when no window matched it
        pairs = zip(labels, stages, strict=True)
        mine = [label for label, stage in pairs if stage.experiment_id == own.experiment_id]
        included.append((_common_label(mine), own))
        included.sort(key=lambda pair: pair[0].sheet_number or len(stages) + 1)
    return RoundSnapshots(tuple(included), tuple(skipped), tuple(unfrozen))


def _labels(phases: tuple[str, ...], stages: Sequence[StageRow]) -> list[StageLabel]:
    return [
        StageLabel(names["stage_index"], names["phase"], names["sheet_number"])
        for names in sheet_places(phases, stages)
    ]


def _common_label(labels: Sequence[StageLabel]) -> StageLabel:
    """What the run sheets of one experiment have in common: the only one's label, or the stage
    they all stand for; never one of several stages, picked by its order."""
    if len(labels) == 1:
        return labels[0]
    stages = {(label.stage_index, label.phase) for label in labels}
    return StageLabel(*stages.pop()) if len(stages) == 1 else StageLabel()
