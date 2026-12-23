"""Rounds from before the place was stored get only the places their creation order proves."""

import random

import pytest
from test_stage_places import THREE, choose, end, places, random_round, stop

from growbridge.archive.db import Database
from growbridge.workflow.states import StageState
from growbridge.workflow.store import NAMESPACE, STEPS, WorkflowStore

NEW_STEPS = 2  # the column, and filling it in


def as_before(world) -> None:
    """The database as an earlier version left it: without the column."""
    world.db.execute("ALTER TABLE wf_stages DROP COLUMN protocol_stage")
    first = next(n for n, step in enumerate(STEPS) if "ADD COLUMN protocol_stage" in step)
    done = world.db.execute(
        "DELETE FROM schema_steps WHERE namespace = ? AND step IN (?, ?)",
        (NAMESPACE, first, first + 1),
    )
    assert done.rowcount == NEW_STEPS


def contents(world) -> dict[str, list[tuple]]:
    names = [
        row["name"]
        for row in world.db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        if row["name"].startswith("wf_")
    ]
    return {name: [tuple(r) for r in world.db.query(f"SELECT * FROM {name}")] for name in names}


def upgraded(world) -> list[int | None]:
    """The places after the upgrade; nothing else may have changed."""
    as_before(world)
    before = contents(world)
    WorkflowStore(world.db)
    after = contents(world)
    after["wf_stages"] = [row[:-1] for row in after["wf_stages"]]  # the new column is the last
    assert after == before
    return places(world)


async def test_a_round_without_a_stop_gets_its_order(world):
    await world.design(THREE)
    await world.running("stage-1")
    await end(world, "stage-1")
    await world.pending("stage-2")
    await world.pending("stage-3")

    assert upgraded(world) == [1, 2, 3]


async def test_a_running_stage_is_left_as_it_was(world):
    await world.design(THREE)
    await world.running("stage-1")
    before = world.svc.store.stage("stage-1")
    assert before.state is StageState.RUNNING and before.right_number is not None

    assert upgraded(world) == [1]
    assert WorkflowStore(world.db).stage("stage-1") == before  # state, rights and rev included


@pytest.mark.parametrize("choice", ["redo", "next"])
async def test_what_was_filed_after_a_stop_stays_unknown(world, choice):
    await world.design(THREE)
    await world.running("stage-1")
    await stop(world, "stage-1", choice)
    await world.pending("stage-2")

    assert upgraded(world) == [1, None]
    await world.pending("stage-3")
    assert places(world) == [1, None, None]  # and so does what follows it


async def test_the_stage_a_choice_waits_for_has_not_given_its_place_away_yet(world):
    await world.design(THREE)
    await world.running("stage-1")
    await stop(world, "stage-1")

    assert upgraded(world) == [1]
    await choose(world, "redo")
    await world.pending("stage-2")
    assert places(world) == [1, 1]


async def test_stages_filed_ahead_of_the_waiting_choice_are_known(world):
    await world.design(THREE)
    await world.pending("stage-1")
    await world.pending("stage-2")
    await stop(world, "stage-1")

    assert upgraded(world) == [1, 2]


async def test_stages_an_abort_stopped_keep_their_order(world):
    await world.design(THREE)
    await world.pending("stage-1")
    await world.pending("stage-2")
    await world.svc.abort_round(world.round_id, world.op)

    assert upgraded(world) == [1, 2]


@pytest.mark.parametrize("stages", [(), ("vegetative",)])
async def test_a_single_place_is_always_known(world, stages):
    await world.design(stages)
    await world.pending("stage-1")
    await stop(world, "stage-1", "redo")
    await world.pending("stage-2")

    assert upgraded(world) == [1, 1]


async def test_a_sheet_beyond_the_protocols_stages_stays_unknown(world):
    """Earlier versions did not count the sheets of a round."""
    await world.design(THREE[:2])
    await world.pending("stage-1")
    await world.pending("stage-2")
    row = world.svc.store.stage("stage-2")
    world.svc.store.add_stage(row.model_copy(update={"stage_id": "stage-3"}))

    assert upgraded(world) == [1, 2, None]


@pytest.mark.parametrize("spoil", ["DELETE FROM wf_protocols", "UPDATE wf_protocols SET body = ''"])
async def test_a_protocol_that_cannot_be_read_proves_nothing(world, spoil):
    await world.design(THREE)
    await world.pending("stage-1")
    world.db.execute(spoil)

    assert upgraded(world) == [None]


async def test_no_filled_in_place_ever_differs_from_the_stored_one(world):
    rng = random.Random(2612)
    stored: dict[str, int | None] = {}
    for number in range(80):
        await random_round(world, rng, f"stage-{number}")
        for row in world.svc.store.stages_of_round(world.round_id):
            stored[row.stage_id] = row.protocol_stage
    as_before(world)
    store = WorkflowStore(world.db)

    filled = {ident: store.stage(ident).protocol_stage for ident in stored}

    known = {ident: found for ident, found in filled.items() if found is not None}
    assert known == {ident: stored[ident] for ident in known}
    assert 0 < len(known) < len(stored)  # some are proven, and some are left unknown


async def test_opening_the_database_again_fills_in_nothing(world):
    await world.design(THREE)
    await world.pending("stage-1")
    world.db.execute("UPDATE wf_stages SET protocol_stage = NULL")

    again = Database(world.db.path)
    try:
        assert WorkflowStore(again).stage("stage-1").protocol_stage is None
    finally:
        again.close()
