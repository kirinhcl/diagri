"""The ``publish_research_report`` handler (architecture doc §9.1, §9.3).

Everything that decides the label or the numbers is computed here from frozen data and the
protocol, never taken from tool input. The model may pass flags only for facts the server cannot
see, and a flag can only make the result stricter. The estimate comes from the snapshots' own
``measurements.jsonl`` (after verification), not from the live archive, so the numbers cannot
change under the same snapshot id.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from pydantic import Field, model_validator

from growbridge.agents.handlers_common import (
    Deps,
    ToolInput,
    require_bound,
    require_round,
    scoped_snapshot,
    unavailable,
)
from growbridge.agents.report_rounds import require_covered_round
from growbridge.archive import snapshot as snapshots
from growbridge.archive.db import is_free
from growbridge.archive.ids import canonical_json, iter_json_lines, json_lines, new_id
from growbridge.archive.models import (
    ManualMeasurement,
    ResearchProtocol,
    ResearchTask,
    Snapshot,
    TaskRecord,
    Treatment,
)
from growbridge.planning import manual_tasks
from growbridge.planning.daily_hours import TimedSample
from growbridge.planning.design import check_experimental_design
from growbridge.planning.requirements import requirements
from growbridge.planning.treatment import (
    allocated,
    delivered,
    delivered_hours,
    unit_of,
    unread,
    unread_hours,
)
from growbridge.ports import Denied
from growbridge.research.analysis import (
    AnalysisDecision,
    AnalysisFacts,
    classify,
    conclusion,
    decided,
)
from growbridge.research.notes import Note, note
from growbridge.research.report import publish_research_report
from growbridge.research.stats import UnitTable, paired_block_estimate, unit_table
from growbridge.vocab import Catalog
from growbridge.workflow.states import RoundState, TaskState

ROLE = "researcher"
NO_RUN_NOTE = note("no_confirmatory_run")
HOLDOUT_NOTE = note("holdout_read")
UNCHECKED_NOTE = note("manual_tasks_unchecked")


class SnapshotRound(ToolInput):
    snapshot_id: str
    round: int = Field(
        ge=1,
        description=(
            "The protocol round the snapshot's experiment ran in, counted from 1 over the "
            "project's rounds of this protocol, aborted ones included. The server compares it "
            "with its own records and refuses another number."
        ),
    )


class Flags(ToolInput):
    """Facts only the model can know; each one can only make the result stricter."""

    changed_after_outcomes: bool = False
    early_terminated: bool = False
    deviation_fraction: float = Field(default=0.0, ge=0, le=1)


class PublishInput(ToolInput):
    task_id: str
    protocol_id: str
    treatment_id: str
    snapshots: tuple[SnapshotRound, ...] = Field(min_length=1)
    flags: Flags = Flags()
    evidence_chain: tuple[str, ...] = ()
    limitations: tuple[str, ...] = Field(
        default=(),
        description=(
            "One point per item, written for the operator under the "
            "writing rules: plain words, local times, no ids or field names."
        ),
    )
    next_round: str = Field(
        default="",
        description=(
            "One sentence for the operator under the writing rules: what to do "
            "in the next round, in plain words with no ids or field names."
        ),
    )
    unresolved: tuple[str, ...] = Field(
        default=(),
        description=(
            "One point per item, written for the operator under the "
            "writing rules: plain words, local times, no ids or field names."
        ),
    )
    round_id: str | None = Field(
        default=None,
        description=(
            "Deliver this round when the report is final. At least one cited snapshot must "
            "belong to it."
        ),
    )
    holdout_id: str | None = None  # read this holdout with a registered model ...
    model_sha: str | None = None  # ... identified by this digest

    @model_validator(mode="after")
    def _holdout_pair(self) -> PublishInput:
        if (self.holdout_id is None) != (self.model_sha is None):
            raise ValueError("holdout_id and model_sha go together")
        return self


@dataclass(frozen=True)
class Frozen:
    """The verified snapshots behind a report and the measurements read from them."""

    snaps: tuple[Snapshot, ...]
    round_of: dict[str, int]
    rows: tuple[ManualMeasurement, ...]


def own_task(deps: Deps, task_id: str) -> ResearchTask:
    """The running researcher task; ``task_id`` from the model must equal the server's binding."""
    task = require_bound(deps, task_id)
    if task.owner_role != ROLE:
        raise Denied(
            "scope",
            "this run does not belong to the researcher",
            reason="wrong_task_kind",
            params={"task_kind": None},
        )
    return task


def refuse_invalidated(deps: Deps, snapshot_id: str) -> None:
    if deps.archive.is_invalid(snapshot_id):
        raise Denied(
            "state",
            f"snapshot {snapshot_id} was invalidated by a later correction",
            reason="snapshot_invalidated",
            params={"snapshot_id": snapshot_id},
        )


def _usable(deps: Deps, task: ResearchTask, snapshot_id: str) -> Snapshot:
    snap = scoped_snapshot(deps, task, snapshot_id)  # project and holdout checks come first
    refuse_invalidated(deps, snap.id)
    return snap


async def _verified(deps: Deps, task: ResearchTask, snapshot_id: str) -> Snapshot:
    snap = _usable(deps, task, snapshot_id)
    if not await snapshots.verify_in_thread(deps.archive, snap.id):
        raise Denied(
            "snapshot_incomplete",
            f"snapshot {snap.id} fails verification",
            reason="snapshot_fails_verification",
            params={"snapshot_id": snap.id},
        )
    return snap


def _read_rows(deps: Deps, snap: Snapshot) -> list[ManualMeasurement]:
    path = deps.archive.root / "snapshots" / snap.id / "measurements.jsonl"
    lines = json_lines(path.read_text(encoding="utf-8"))
    return [ManualMeasurement.model_validate_json(line) for line in lines if line]


async def _cited(
    deps: Deps, task: ResearchTask, data: PublishInput
) -> tuple[tuple[Snapshot, ...], dict[str, int]]:
    """The verified snapshots and the round the model states for each experiment."""
    snaps: list[Snapshot] = []
    stated: dict[str, int] = {}
    for item in data.snapshots:
        snap = await _verified(deps, task, item.snapshot_id)
        if stated.setdefault(snap.experiment_id, item.round) != item.round:
            raise Denied(
                "param",
                f"experiment {snap.experiment_id} listed in two rounds",
                reason="duplicate_experiment",
                params={"experiment_id": snap.experiment_id},
            )
        snaps.append(snap)
    return tuple(snaps), stated


def _server_round(deps: Deps, protocol: ResearchProtocol, experiment_id: str) -> int:
    """The protocol round the experiment ran in, from the workflow's own records.

    Measurements are filed by experiment, so one with stages in several rounds cannot be split
    between them; a round the protocol version does not allocate has no treatment to report.
    """
    store = deps.workflow.store
    round_ids = store.round_ids_of_experiment(experiment_id)
    if len(round_ids) != 1:
        raise Denied(
            "param",
            f"experiment {experiment_id} has stages in several rounds, so its measurements"
            " cannot be assigned to one treatment",
            reason="experiment_in_several_rounds",
            params={"experiment_id": experiment_id},
        )
    number = store.round_number(round_ids[0])
    if all(a.round != number for a in protocol.allocations):
        raise Denied(
            "param",
            f"protocol version {protocol.version} allocates no treatment to round {number}",
            reason="round_not_allocated",
            params={"round": number, "version": protocol.version},
        )
    return number


def _freeze_inputs(
    deps: Deps, protocol: ResearchProtocol, snaps: tuple[Snapshot, ...], stated: dict[str, int]
) -> Frozen:
    """The rounds come from the server; a stated round is only compared with them, because the
    round decides which treatment every measurement counts for."""
    round_of = {e: _server_round(deps, protocol, e) for e in stated}
    for experiment_id, number in round_of.items():
        if stated[experiment_id] != number:
            raise Denied(
                "param",
                f"experiment {experiment_id} ran in round {number}, not {stated[experiment_id]}",
                reason="snapshot_round_mismatch",
                params={
                    "experiment_id": experiment_id,
                    "stated_round": stated[experiment_id],
                    "round": number,
                },
            )
    rows = tuple(row for snap in snaps for row in _read_rows(deps, snap))
    return Frozen(snaps, round_of, rows)


def _data_rounds(frozen: Frozen, metric: str, catalog: Catalog) -> set[int]:
    return {frozen.round_of[m.experiment_id] for m in frozen.rows if catalog.same(m.metric, metric)}


def _replicates(table: UnitTable, compared: tuple[str, str], blocks: set[int]) -> int:
    """The replicates behind the estimate: at most its complete ``blocks``, so a round and its
    make-up round are one, and at most the rounds in which either treatment has a value of its
    own within them. As in the design check, tents of one round share its conditions and add
    none."""
    measured = (len({r for b in blocks for r in table.rounds[(b, t)]}) for t in compared)
    return min(len(blocks), *measured)


def _confounded(protocol: ResearchProtocol, rounds: set[int]) -> bool:
    kept = tuple(a for a in protocol.allocations if a.round in rounds)
    restricted = protocol.model_copy(update={"allocations": kept})
    return any(f.code == "confounded_with_time" for f in check_experimental_design(restricted))


def _missing_fraction(
    protocol: ResearchProtocol,
    frozen: Frozen,
    metric: str,
    started: frozenset[int],
    catalog: Catalog,
) -> float:
    """The share of planned units without an endpoint value, among the rounds that ran.

    A round counts when a cited snapshot belongs to it or when one of its stages has started:
    a protocol round nobody has run yet is not missing data (too few rounds lowers the label
    through the replicate and sample-size rules instead), while a round that ran and is left
    out of the report still counts as missing.
    """
    positions: dict[int, set[str]] = {}
    for m in frozen.rows:
        if catalog.same(m.metric, metric):
            positions.setdefault(frozen.round_of[m.experiment_id], set()).add(m.position)
    ran = set(frozen.round_of.values()) | started
    planned = {(a.round, a.unit) for a in protocol.allocations if a.round in ran}
    present = {
        (a.round, a.unit)
        for r, spots in positions.items()
        for p in spots
        if (a := unit_of(protocol.allocations, r, p)) is not None
    } & planned
    return 1 - len(present) / len(planned) if planned else 1.0


def _complete_blocks(table: UnitTable, control: str, treatment: str) -> set[int]:
    return {b for b, t in table.values if t == control and (b, treatment) in table.values}


@dataclass(frozen=True)
class TreatmentCheck:
    """Rounds whose recorded device levels do not show their allocated treatment."""

    failed: frozenset[str]  # experiment ids
    details: tuple[dict, ...]
    unverified: tuple[dict, ...] = ()  # rounds whose samples record no level to compare

    def notes(self) -> list[Note]:
        failed = [
            note(
                "treatment_not_applied",
                round=d["round"],
                treatment=d["treatment"],
                problems=d["problems"],
            )
            for d in self.details
        ]
        unread = [
            note(
                "treatment_unverified",
                round=d["round"],
                treatment=d["treatment"],
                channels=d["channels"],
            )
            for d in self.unverified
        ]
        return failed + unread


@dataclass(frozen=True)
class CheckContext:
    """What the treatment check needs besides the protocol and the snapshots' own files. It is
    gathered on the event loop: the check runs in a thread and asks no service."""

    folder: Path  # the folder of the snapshots
    catalog: Catalog
    outlet: int | None  # the outlet switched with the light: a lamp without power is off
    zones: dict[str, str | None]  # each experiment's timezone (None: it has no stage)


def _check_context(deps: Deps, frozen: Frozen) -> CheckContext:
    return CheckContext(
        deps.archive.root / "snapshots",
        deps.workflow.catalog,
        deps.control.capabilities().light_power_outlet,
        {e: deps.workflow.store.experiment_timezone(e) for e in frozen.round_of},
    )


def _samples(context: CheckContext, snap: Snapshot, stop: Event) -> list[TimedSample]:
    """The snapshot's samples as (UTC seconds, ``data`` without its sensor readings, which no
    treatment is checked against); a sample without a capture time counts from the time it was
    received. Equal device states share one object: a long stage has a million samples."""
    found: list[TimedSample] = []
    states: dict[str, dict] = {}
    lines = iter_json_lines(context.folder / snap.id / "samples.jsonl")
    for line in snapshots.until_stopped(lines, stop):
        if line:
            row = json.loads(line)
            at = row.get("captured_at")
            state = {k: v for k, v in row.get("data", {}).items() if k != "sensor"}
            state = states.setdefault(canonical_json(state), state)
            found.append((row["received_at"] if at is None else at, state))
    return found


def _identified(number: int, treatment: Treatment) -> dict:
    return {
        "round": number,
        "treatment_id": treatment.id,
        "treatment": treatment.name or treatment.id,
    }


def _hours_check(
    context: CheckContext, snap: Snapshot, treatment: Treatment, timed: list[TimedSample]
) -> tuple[list[dict], list[str]]:
    """The hours-a-day problems and the channels whose hours could not be read; a snapshot
    whose experiment has no stage timezone cannot count local days, so those are unread."""
    catalog, outlet = context.catalog, context.outlet
    asked = [r for r in requirements(treatment, catalog) if r.measure == "daily_hours"]
    if not asked:
        return [], []
    zone = context.zones[snap.experiment_id]
    if zone is None:
        return [], list(dict.fromkeys(r.channel.value for r in asked))
    return (
        delivered_hours(timed, treatment, catalog, outlet, zone),
        unread_hours(timed, treatment, catalog, outlet, zone),
    )


def _treatment_check(
    context: CheckContext, protocol: ResearchProtocol, frozen: Frozen, stop: Event
) -> TreatmentCheck:
    """Compare each snapshot's recorded levels with its round's allocated treatment; a round
    that never ran its treatment counts as a protocol deviation, whatever the model says."""
    failed, details, unverified = set(), [], []
    catalog, outlet = context.catalog, context.outlet
    for snap in frozen.snaps:
        number = frozen.round_of[snap.experiment_id]
        treatment = allocated(protocol, number)
        if treatment is None:
            continue
        timed = _samples(context, snap, stop)
        rows = [data for _, data in timed]
        hour_problems, hour_unread = _hours_check(context, snap, treatment, timed)
        problems = delivered(rows, treatment, outlet, catalog) + hour_problems
        if problems:
            failed.add(snap.experiment_id)
            details.append({**_identified(number, treatment), "problems": problems})
        channels = list(dict.fromkeys(unread(rows, treatment, outlet, catalog) + hour_unread))
        if channels:
            unverified.append({**_identified(number, treatment), "channels": channels})
    return TreatmentCheck(frozenset(failed), tuple(details), tuple(unverified))


@dataclass(frozen=True)
class ManualCheck:
    """Per round: the planned manual tasks the snapshot holds and how many were not done in time."""

    deviated: frozenset[str]  # experiment ids whose share not done in time is over the limit
    details: tuple[dict, ...]

    @property
    def complete(self) -> bool:
        """Whether every planned occurrence was settled when its snapshot was frozen."""
        return not any(d["unsettled"] for d in self.details)

    def notes(self) -> list[Note]:
        missed = [
            note(
                "manual_tasks_missed",
                round=d["round"],
                missed=d["missed"],
                total=d["total"],
                by_kind=d["by_kind"],
            )
            for d in self.details
            if d["missed"]
        ]
        unchecked = [
            note(
                "manual_tasks_unsettled",
                round=d["round"],
                open=d["unsettled"],
                planned=d["planned"],
            )
            for d in self.details
            if d["unsettled"]
        ]
        return missed + unchecked


def _rows(deps: Deps, snap: Snapshot, name: str) -> list[str]:
    path = deps.archive.root / "snapshots" / snap.id / name
    return [line for line in json_lines(path.read_text(encoding="utf-8")) if line]


def _manual_check(deps: Deps, frozen: Frozen) -> ManualCheck:
    """Judge each snapshot's manual tasks from its own files, at the time it was frozen (its
    records are the ones present then); occurrences not yet settled then are left out.

    A snapshot frozen before manual tasks were frozen with it has neither file and is left out.
    """
    deviated, details = set(), []
    for snap in frozen.snaps:
        if "manual_tasks.jsonl" not in snap.files:
            continue
        items = [
            manual_tasks.Occurrence.model_validate_json(x)
            for x in _rows(deps, snap, "manual_tasks.jsonl")
        ]
        records = [
            TaskRecord.model_validate_json(x) for x in _rows(deps, snap, "task_records.jsonl")
        ]
        manifest = json.loads(_rows(deps, snap, snapshots.MANIFEST)[0])
        judged_at = manifest.get("manual_tasks_judged_at", manifest["created_at"])
        end = manifest["window"][1]
        missed, total, by_kind = manual_tasks.missed(items, records, end, judged_at)
        if not items:
            continue
        number = frozen.round_of[snap.experiment_id]
        open_ = manual_tasks.unsettled(items, records, end, judged_at)
        details.append(
            {
                "round": number,
                "missed": missed,
                "total": total,
                "by_kind": by_kind,
                "unsettled": open_,
                "planned": len(items),
            }
        )
        if manual_tasks.deviates(missed, total):
            deviated.add(snap.experiment_id)
    return ManualCheck(frozenset(deviated), tuple(details))


def _unarchived_notes(deps: Deps, frozen: Frozen) -> list[Note]:
    """The limitations of each snapshot frozen while the archive lacked action records, or while
    it was not known whether it did. The label stays as it is: whether a treatment ran is checked
    against the samples."""
    notes = []
    for shot in frozen.snaps:
        number = frozen.round_of[shot.experiment_id]
        if requests := snapshots.actions_not_archived(deps.archive, shot.id):
            notes.append(note("actions_not_archived", round=number, count=len(requests)))
        if not snapshots.actions_compared(deps.archive, shot.id):
            notes.append(note("actions_not_fully_compared", round=number))
    return notes


def _deviation(deps: Deps, frozen: Frozen, check: TreatmentCheck, manual: ManualCheck) -> float:
    """The share of experiments with an intervention, a treatment not applied, or too many
    manual tasks not done in time."""
    experiments = set(frozen.round_of)
    hit = sum(
        1
        for e in experiments
        if deps.archive.interventions(e) or e in check.failed or e in manual.deviated
    )
    return hit / len(experiments)


def _facts(
    deps: Deps,
    protocol: ResearchProtocol,
    data: PublishInput,
    frozen: Frozen,
    table: UnitTable,
    check: TreatmentCheck,
    manual: ManualCheck,
) -> AnalysisFacts:
    metric = protocol.analysis.primary_endpoint
    rounds = _data_rounds(frozen, metric, deps.workflow.catalog)
    control = protocol.control_treatment_id
    blocks = _complete_blocks(table, control, data.treatment_id)
    worst_coverage = min(s.coverage for s in frozen.snaps)
    started = deps.workflow.store.started_round_numbers(protocol.project_id, protocol.id)
    missing = max(
        _missing_fraction(protocol, frozen, metric, started, deps.workflow.catalog),
        1 - worst_coverage,
    )
    flags = data.flags
    return AnalysisFacts(
        independent_replicates=_replicates(table, (control, data.treatment_id), blocks),
        confounded_with_time=_confounded(protocol, rounds),
        missing_fraction=missing,
        changed_after_outcomes=flags.changed_after_outcomes,
        deviation_fraction=max(_deviation(deps, frozen, check, manual), flags.deviation_fraction),
        planned_sample_size=protocol.blocks,
        achieved_sample_size=len(blocks),
        early_terminated=flags.early_terminated,
    )


def _capped(decision: AnalysisDecision, why: Note) -> AnalysisDecision:
    if decision.label != "confirmatory":
        return decision
    return decided("exploratory", (*decision.notes, why))


def _decide(
    deps: Deps, protocol: ResearchProtocol, frozen: Frozen, facts: AnalysisFacts
) -> AnalysisDecision:
    decision = classify(protocol, facts)
    runner = deps.runner
    if runner is None or not all(runner.completed(s.id, protocol) for s in frozen.snaps):
        return _capped(decision, NO_RUN_NOTE)
    return decision


def _require_registered_runs(deps: Deps, protocol: ResearchProtocol, frozen: Frozen) -> None:
    """With a frozen analysis script, every cited snapshot's pre-registered run must be over.

    A run that failed still counts as over: the report is then published and capped at
    exploratory. Refusing here, before anything is read from the holdout or written, keeps a
    round from being delivered with an exploratory conclusion before the operator has run the
    analysis it froze.
    """
    runner = deps.runner
    if runner is None or runner.frozen_info(protocol) is None:
        return
    for snap in frozen.snaps:
        if runner.status(snap.id, protocol) in ("none", "running"):
            raise Denied(
                "state",
                f"the pre-registered confirmatory run of snapshot {snap.id} has not finished;"
                " the operator starts it with POST /wb/analysis/runs",
                reason="confirmatory_run_pending",
                params={"snapshot_id": snap.id},
            )


def _table(deps: Deps, protocol: ResearchProtocol, data: PublishInput, frozen: Frozen) -> UnitTable:
    if data.treatment_id not in {t.id for t in protocol.treatments}:
        raise Denied(
            "param",
            f"unknown treatment {data.treatment_id}",
            reason="unknown_treatment",
            params={"treatment_id": data.treatment_id},
        )
    metric = protocol.analysis.primary_endpoint
    try:
        return unit_table(
            frozen.rows,
            protocol.allocations,
            metric,
            frozen.round_of,
            catalog=deps.workflow.catalog,
        )
    except ValueError as exc:
        raise Denied(
            "param", str(exc), reason="table_invalid", params={"detail": str(exc)}
        ) from None


def _deliver(deps: Deps, round_id: str, artifact_id: str, state: TaskState) -> str:
    """Only a final report delivers the round; one that needs review leaves it in analysis."""
    if state is not TaskState.DONE:
        return deps.workflow.round_state(round_id).value
    event = f"report_published:{round_id}:{artifact_id}"
    return deps.workflow.mark_report_published(round_id, artifact_id, event).value


def _precheck(deps: Deps, data: PublishInput) -> ResearchTask:
    task = own_task(deps, data.task_id)
    if task.state is not TaskState.IN_PROGRESS:
        raise Denied(
            "state",
            f"task {task.id} is {task.state.value}; nothing can be published",
            reason="task_not_in_progress",
            params={"task_id": task.id, "status": task.state.value},
        )
    if data.holdout_id is not None and deps.holdout is None:
        unavailable("holdout registry")
    if data.round_id is not None:
        require_round(deps, data.round_id, RoundState.ANALYSIS, task.project_id)
    if deps.workflow.store.latest_protocol(data.protocol_id, task.project_id) is None:
        raise Denied(
            "state",
            f"no protocol {data.protocol_id} in project {task.project_id}",
            reason="protocol_not_found",
            params={"protocol_id": data.protocol_id, "project_id": task.project_id},
        )
    return task


def _data_protocol(
    deps: Deps, task: ResearchTask, data: PublishInput, snaps: tuple[Snapshot, ...]
) -> ResearchProtocol:
    """The protocol version the cited snapshots were collected under.

    It is read from the rounds that have a stage for each snapshot's experiment, never from
    the latest saved version: a later version has its own script and runs, and asking for them
    would refuse a report of earlier data for good. Snapshots of more than one version, or of
    another protocol, cannot be analysed together.
    """
    store = deps.workflow.store
    found = {pair for snap in snaps for pair in store.protocol_versions_of(snap.experiment_id)}
    if len(found) > 1:
        raise Denied(
            "param",
            "the cited snapshots come from more than one protocol version",
            reason="snapshots_mixed_protocol",
            params={},
        )
    if not found or next(iter(found))[0] != data.protocol_id:
        raise Denied(
            "param",
            f"the cited snapshots were not collected under {data.protocol_id}",
            reason="snapshots_other_protocol",
            params={"protocol_id": data.protocol_id},
        )
    protocol = store.protocol(*next(iter(found)))
    if protocol is None or protocol.project_id != task.project_id:
        raise Denied(
            "scope",
            "that protocol is not available to this run",
            reason="not_this_protocol",
            params={"protocol_id": data.protocol_id},
        )
    return protocol


def _written_notes(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)["notes"]


def _admitted(
    deps: Deps, data: PublishInput, snaps: tuple[Snapshot, ...], stated: dict[str, int]
) -> tuple[ResearchTask, ResearchProtocol, Frozen, UnitTable]:
    """Every condition of the report as it is now, and what the verified snapshots hold."""
    task = _precheck(deps, data)
    for snap in snaps:
        _usable(deps, task, snap.id)
    protocol = _data_protocol(deps, task, data, snaps)  # scope first: only then name a round
    frozen = _freeze_inputs(deps, protocol, snaps, stated)
    if data.round_id is not None:
        require_covered_round(deps, protocol, frozen.round_of, data.round_id)
    _require_registered_runs(deps, protocol, frozen)
    return task, protocol, frozen, _table(deps, protocol, data, frozen)


def _require_writable(deps: Deps) -> None:
    """Refuse while another program holds a database the report is written to. Only the first read
    of held-out data may back a confirmatory claim: one spent on a report that then cannot be
    stored or delivered would make every later report exploratory."""
    holdout = () if deps.holdout is None else (deps.holdout.db,)
    if not is_free(*holdout, deps.archive.db, deps.workflow.db):
        raise Denied(
            "unavailable",
            "another program holds a database this report is written to; nothing was published and "
            "no held-out data was read: call this tool again",
            reason="database_locked",
            params={},
        )


async def publish(deps: Deps, data: PublishInput) -> dict:
    """Hashing the cited snapshots and reading their samples give way to other coroutines (the
    executor tick). What they may have changed meanwhile is checked again after each, and from
    the last check to the last write nothing awaits, so a second call sees the first one's report
    and round. A stage never moves to another round, so the protocol and the rounds the samples
    were checked against are still the ones the last check finds.

    The read of the held-out data, the report and the round's step are in three databases, written
    in that order: ``_require_writable`` comes before the first."""
    snaps, stated = await _cited(deps, _precheck(deps, data), data)
    _, protocol, frozen, _ = _admitted(deps, data, snaps, stated)
    context = _check_context(deps, frozen)
    check = await snapshots.in_thread(
        lambda stop: _treatment_check(context, protocol, frozen, stop)
    )
    task, protocol, frozen, table = _admitted(deps, data, snaps, stated)
    manual = _manual_check(deps, frozen)
    facts = _facts(deps, protocol, data, frozen, table, check, manual)
    decision = _decide(deps, protocol, frozen, facts)
    _require_writable(deps)
    if data.holdout_id is not None and data.model_sha is not None:
        read = deps.holdout.evaluate(data.holdout_id, ROLE, data.model_sha, task.project_id)
        decision = decision if read == "confirmatory" else _capped(decision, HOLDOUT_NOTE)
    if not manual.complete:  # a check that saw only some tasks cannot back a confirmatory claim
        decision = _capped(decision, UNCHECKED_NOTE)
    estimate = paired_block_estimate(table.values, protocol.control_treatment_id, data.treatment_id)
    notes = [note("unallocated_measurements", count=len(table.dropped))] if table.dropped else []
    if table.unresolved:
        notes.append(note("unresolved_metrics", count=len(table.unresolved)))
    notes += check.notes() + manual.notes() + _unarchived_notes(deps, frozen)
    weakest = min(frozen.snaps, key=lambda s: (s.complete, s.coverage))
    artifact, state = publish_research_report(
        deps.archive,
        task.id,
        weakest,
        decision,
        estimate,
        conclusion(estimate, facts),
        (*data.evidence_chain, *(f"snapshot:{s.id}" for s in frozen.snaps)),
        data.limitations,
        data.next_round,
        data.unresolved,
        deps.work_root / "reports" / task.id / new_id("report"),
        notes,
        holdout_id=data.holdout_id,
    )
    body = {
        "artifact_id": artifact.id,
        "label": artifact.label,
        "needs_review": state is TaskState.NEEDS_REVIEW,
        "task_state": state.value,
        "treatment_check": {"failed": list(check.details), "unverified": list(check.unverified)},
        "manual_task_check": list(manual.details),
        "server_notes": [n["text"] for n in _written_notes(artifact.path)],
    }
    if data.round_id is not None:
        body["round_state"] = _deliver(deps, data.round_id, artifact.id, state)
    return body
