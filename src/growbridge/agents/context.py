"""What a model role is told about its project when a task starts (architecture doc §5.2,
"对话上下文"): the open rounds with their protocol, allocated treatment and stages, how each
variable of those protocols is recorded, and the controlled device.

Run sheets must name the round's own project, protocol version and device; a model that is not
told those ids invents them, and the draft is refused only at submission. A round that takes
drafts and has a stage left also gets ids for its next run sheet, so a model never has to choose
between inventing an id and refusing to. Beside each protocol id stands the name the workbench
shows for it, in the task's language: the model writes that name for the operator, never the id.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from itertools import chain, count
from typing import Any

from growbridge.agents.literature_summary import reported_topics
from growbridge.archive.models import ResearchTask
from growbridge.planning.measurement_tasks import protocol_variables
from growbridge.planning.treatment import allocated
from growbridge.research.notes import TEXT_LANGUAGE
from growbridge.workflow.listing import project_detail
from growbridge.workflow.naming import protocol_name, stage_place
from growbridge.workflow.stage_places import place_of_new_stage
from growbridge.workflow.states import STAGE_TERMINAL, RoundState
from growbridge.workflow.tasks import TaskBoard

MAX_ROUNDS = 3
CLOSED_ROUNDS = frozenset({RoundState.DELIVERED.value, RoundState.ABORTED.value})
DRAFTING = frozenset({RoundState.DESIGNING.value, RoundState.STAGE_REVIEW.value})
ROUND_REF = "round:"
GOAL_ROLE = "orchestrator"  # the role a goal's task belongs to
GOAL_TRIGGER = "goal:"


def task_language(
    task: ResearchTask | None, board: TaskBoard, project_id: str | None = None
) -> str:
    """The language a model writes for the operator in: the task's own, else that of the
    project's latest goal (a task made before the language was recorded, or a background audit),
    else the default. The project is the task's, or ``project_id`` when there is no task."""
    if task is not None and task.language is not None:
        return task.language
    project = task.project_id if task is not None else project_id
    if project is not None:
        for goal in reversed(board.list(project)):
            if (
                goal.owner_role == GOAL_ROLE
                and goal.trigger_event_id.startswith(GOAL_TRIGGER)
                and goal.language is not None
            ):
                return goal.language
    return TEXT_LANGUAGE


def _own_experiment(store: Any, round_id: str, stages: Any) -> str:
    """The first experiment the round's stages name that no other round has, else a fresh id.
    The workflow refuses a new stage by the same store query, so it accepts this one."""
    fresh = f"exp-{round_id}"
    named = (stage.experiment_id for stage in stages)
    candidates = chain(named, (fresh,), (f"{fresh}-{number}" for number in count(2)))
    return next(c for c in candidates if set(store.round_ids_of_experiment(c)) <= {round_id})


def _takes_new_stage(store: Any, round_id: str, stages: Any) -> bool:
    """Whether the round takes a run sheet for a new stage: it accepts run sheets (not while it
    waits for the choice after a stop) and has a stage left, as the workflow decides when one is
    submitted (``submit_run_sheet``, ``_check_stage_places``)."""
    rnd = store.round(round_id)
    if rnd.state not in DRAFTING or rnd.awaiting_choice:
        return False
    waiting = sum(stage.state not in STAGE_TERMINAL for stage in stages)
    return waiting < max(store.stage_total(rnd), 1) - rnd.stages_done


def _phases(protocol: Any) -> tuple[str, ...]:
    return () if protocol is None else tuple(protocol.stages)


def _listed_stage(stage: Any, phases: tuple[str, ...]) -> dict[str, Any]:
    """A stage of the round and which stage of the protocol it stands for (None: not known)."""
    place = stage_place(phases, stage.protocol_stage)
    return {
        "stage_id": stage.stage_id,
        "state": stage.state.value,
        "stage_index": place["stage_index"],
        "stage_name": place["phase"],
        "experiment_id": stage.experiment_id,
        "run_sheet_id": stage.run_sheet_id,
        "run_sheet_version": stage.run_sheet_version,
    }


def _new_stage(store: Any, row: dict[str, Any], stages: Any, protocol: Any) -> dict[str, Any]:
    """Ids for the next run sheet of a round that takes drafts. They are new by construction (the
    round id is unique, and the number counts the stopped stages too); the experiment is the first
    one the round's stages name that no other round has, and a fresh one when there is none. The
    protocol stage named is the one the workflow will store when the sheet is filed."""
    number = len(stages) + 1
    place = place_of_new_stage(store, store.round(row["round_id"]))
    experiment = _own_experiment(store, row["round_id"], stages)
    return {
        "stage_name": stage_place(_phases(protocol), place)["phase"],
        "run_sheet_id": f"sheet-{row['round_id']}-{number}",
        "run_sheet_version": 1,
        "stage_id": f"stage-{row['round_id']}-{number}",
        "experiment_id": experiment,
    }


def _round(workflow: Any, row: dict[str, Any], language: str) -> dict[str, Any]:
    stages = workflow.store.stages_of_round(row["round_id"])
    protocol = workflow.store.protocol(row["protocol_id"], row["protocol_version"])
    number = workflow.store.round_number(row["round_id"])
    treatment = None if protocol is None else allocated(protocol, number)
    out = {
        "round_id": row["round_id"],
        "state": row["state"],
        "protocol_id": row["protocol_id"],
        "protocol_name": protocol_name(row["protocol_id"], language),  # what the operator sees
        "protocol_version": row["protocol_version"],
        "protocol_round": number,  # the protocol's allocation round this round runs
        "treatment": None if treatment is None else treatment.model_dump(mode="json"),
        "awaiting_choice": row["awaiting_choice"],
        "stages": [_listed_stage(stage, _phases(protocol)) for stage in stages],
    }
    if _takes_new_stage(workflow.store, row["round_id"], stages):
        out["new_stage"] = _new_stage(workflow.store, row, stages, protocol)
    return out


def _variables(catalog: Any, protocols: Iterable[Any], language: str) -> dict[str, dict]:
    """How each variable the protocols measure (and each primary endpoint) is recorded, under
    the name the protocol gives it: "manual" is entered by a person on site, "sensor" comes from
    the device, "factor" is set by the treatment. A name the catalog does not know is left out."""
    out: dict[str, dict] = {}
    for protocol in protocols:
        for name, variable in protocol_variables(protocol, catalog).items():
            if name in out:
                continue
            labels = {"en": variable.label_en, "zh": variable.label_zh}
            label = labels.get(language, labels[TEXT_LANGUAGE])
            out[name] = {"kind": variable.kind, "label": label, "unit": variable.unit}
    return out


def owner_chambers(workflow: Any, project_id: str) -> tuple[str, ...]:
    """Return the chamber ``device_id``s currently locked by ``project_id``'s owner, if any.

    In single-user deployments (where ``workflow.access`` is None), returns an empty tuple so
    callers fall back to the single ``device_id`` seamlessly.
    """
    access = getattr(workflow, "access", None)
    locks = getattr(access, "locks", None) if access is not None else None
    store = getattr(workflow, "store", None)
    if locks is None or store is None:
        return ()
    owner = store.project_owner(project_id)
    if not owner:
        return ()
    held_ids = locks.held_by(owner)
    devices: list[str] = []
    for gid in held_ids:
        house = locks.registry.get(gid)
        if house is not None and house.device_id not in devices:
            devices.append(house.device_id)
    return tuple(devices)


def project_context(
    workflow: Any,
    control: Any,
    timezone: str,
    task: ResearchTask,
    language: str,
    *,
    chambers: Sequence[str] | None = None,
) -> dict:
    """The context of ``task``: its round first (when it names one), then the newest open ones,
    the protocol version of each listed round and how its variables are recorded, the device id
    (and multi-chamber list when available), and the site's timezone. Names are written in
    ``language``, the task's."""
    detail = project_detail(workflow.store, task.project_id) or {"rounds": []}
    named = {ref.removeprefix(ROUND_REF) for ref in task.input_refs if ref.startswith(ROUND_REF)}
    rows = [r for r in detail["rounds"] if r["round_id"] in named]
    rows += [
        r
        for r in detail["rounds"]
        if r["round_id"] not in named and r["state"] not in CLOSED_ROUNDS
    ]
    rounds = [_round(workflow, row, language) for row in rows[:MAX_ROUNDS]]
    found = {}
    for item in rounds:
        key = f"{item['protocol_id']} v{item['protocol_version']}"
        protocol = workflow.store.protocol(item["protocol_id"], item["protocol_version"])
        if protocol is not None and key not in found:
            found[key] = protocol
    resolved_chambers = (
        tuple(dict.fromkeys(str(c) for c in chambers if str(c).strip()))
        if chambers is not None
        else owner_chambers(workflow, task.project_id)
    )
    out: dict[str, Any] = {
        "device_id": getattr(control, "device_id", None),
        "timezone": timezone,
        "rounds": rounds,
        "protocols": {key: protocol.model_dump(mode="json") for key, protocol in found.items()},
        "variables": _variables(workflow.catalog, found.values(), language),
    }
    if resolved_chambers:
        out["chambers"] = list(resolved_chambers)
    return out


def dependency_context(tasks: TaskBoard, archive: Any, task: ResearchTask) -> list[dict[str, Any]]:
    """What a task is told about the tasks it waits for: each one's id, role, state and the ids
    of the cards it proposed and the topics it reported no sources for (so "searched and found
    nothing" differs from "did not run"). Ids and enums only: a dependency's question, label or
    reply is text a model (or a web page behind one) wrote, and never travels to the dependent
    task."""
    out: list[dict[str, Any]] = []
    for dep_id in task.depends_on:
        dep = tasks.get(dep_id)
        out.append(
            {
                "task_id": dep.id,
                "owner_role": dep.owner_role,
                "state": dep.state.value,
                "card_ids": list(archive.evidence_ids_from(dep.id)),
                "reported_topics": list(reported_topics(archive, dep.id)),
            }
        )
    return out
