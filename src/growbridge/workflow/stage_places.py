"""Which stage of its protocol each run sheet of a round stands for: its place, from 1.

The workflow stores the place once, when it files the sheet (``StageRow.protocol_stage``). It says
which stage a sheet is; ``stages_done`` says how many are done, and neither is worked out from the
other. Where the records do not add up the place is unknown (None): never a guess, and never a
reason to refuse a run sheet. Nothing that writes to a device reads it.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING

from growbridge.workflow.states import STAGE_TERMINAL, StageState
from growbridge.workflow.store_rows import RoundRow, StageRow

if TYPE_CHECKING:
    from growbridge.workflow.store import WorkflowStore

ADD_COLUMN = "ALTER TABLE wf_stages ADD COLUMN protocol_stage INTEGER"

# Rounds from before the column, by creation order and state alone (no times). A protocol with at
# most one stage has one place. Otherwise the n-th sheet stands for stage n while no sheet created
# before it may have given its place back: a stopped one, unless aborting the round stopped it or
# the round still waits for the choice about it (nothing was filed after either). What this does
# not prove, or a protocol that cannot be read, stays NULL for good.
_TOTAL = (
    "SELECT CASE WHEN json_valid(p.body) THEN json_array_length(p.body, '$.stages') END"
    " FROM wf_rounds r JOIN wf_protocols p"
    " ON p.id = r.protocol_id AND p.version = r.protocol_version WHERE r.id = wf_stages.round_id"
)
_ORDER = (
    "SELECT COUNT(*) FROM wf_stages o"
    " WHERE o.round_id = wf_stages.round_id AND o.rowid <= wf_stages.rowid"
)
_GAVE_BACK = (
    "SELECT 1 FROM wf_stages o JOIN wf_rounds r ON r.id = o.round_id"
    " WHERE o.round_id = wf_stages.round_id AND o.rowid < wf_stages.rowid"
    f" AND o.state = '{StageState.STOPPED.value}' AND r.awaiting_choice IS NOT o.stage_id"
    " AND NOT EXISTS (SELECT 1 FROM wf_history h"
    " WHERE h.stage_id = o.stage_id AND h.event = 'round_aborted')"
)
FILL_PROVEN = (
    f"UPDATE wf_stages SET protocol_stage = CASE WHEN ({_TOTAL}) <= 1 THEN 1"
    f" WHEN ({_ORDER}) <= ({_TOTAL}) AND NOT EXISTS ({_GAVE_BACK}) THEN ({_ORDER}) END"
)


def next_place(
    total: int, stages_done: int, stages: Sequence[StageRow], skipped: Collection[str]
) -> int | None:
    """The place a new run sheet gets: the first of ``total`` that no stage holds. An unfinished,
    an ended and a skipped stage hold theirs; any other stopped one has given it back. None when
    the held places are not all known and different, when they do not add up to ``stages_done``
    and the unfinished ones, or when none is free."""
    waiting = sum(stage.state not in STAGE_TERMINAL for stage in stages)
    held = [
        stage.protocol_stage
        for stage in stages
        if stage.state is not StageState.STOPPED or stage.stage_id in skipped
    ]
    if None in held or len(set(held)) != len(held) or len(held) != stages_done + waiting:
        return None
    return next((place for place in range(1, total + 1) if place not in held), None)


def _total(store: WorkflowStore, rnd: RoundRow) -> int:
    """A protocol without stages counts as one, as when a stage ends."""
    return max(store.stage_total(rnd), 1)


def _skipped(store: WorkflowStore, rnd: RoundRow) -> frozenset[str]:
    """The stages the operator chose to go on from."""
    return frozenset(c["stage_id"] for c in store.choices(rnd.id) if c["choice"] == "next")


def place_of_new_stage(store: WorkflowStore, rnd: RoundRow) -> int | None:
    """The place of the round's next new run sheet, as things stand."""
    stages = store.stages_of_round(rnd.id)
    return next_place(_total(store, rnd), rnd.stages_done, stages, _skipped(store, rnd))


def places_after_choice(store: WorkflowStore, rnd: RoundRow) -> dict[str, int | None]:
    """The place of the next new run sheet after each choice about the stage the round waits for;
    None where the choice would be refused, leaves no place to fill, or the place is unknown."""
    after: dict[str, int | None] = {"redo": None, "next": None}
    if rnd.awaiting_choice is None or store.live_in_round(rnd.id) is not None:
        return after
    total, done = _total(store, rnd), rnd.stages_done
    stages, skipped = store.stages_of_round(rnd.id), _skipped(store, rnd)
    if done < total:
        after["redo"] = next_place(total, done, stages, skipped)
    if done + 1 < total:
        after["next"] = next_place(total, done + 1, stages, skipped | {rnd.awaiting_choice})
    return after
