"""Each stage stores which stage of the protocol its run sheet stands for: the first place that no
unfinished, ended or skipped stage of the round holds. It is written once, at filing."""

import logging
import random

import pytest

from growbridge.ports import Denied, StageEventKind
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow.stage_places import next_place, places_after_choice
from growbridge.workflow.states import STAGE_TERMINAL, RoundState, StageState

THREE = ("vegetative", "flowering", "ripening")


def place(world, stage_id: str) -> int | None:
    return world.svc.store.stage(stage_id).protocol_stage


def places(world) -> list[int | None]:
    return [row.protocol_stage for row in world.svc.store.stages_of_round(world.round_id)]


async def choose(world, choice: str, **fields) -> RoundState:
    return await world.svc.choose_after_stop(world.round_id, choice, world.op, **fields)


async def stop(world, stage_id: str, choice: str | None = None) -> None:
    await world.svc.stop_stage(stage_id, world.op)
    if choice is not None:
        await choose(world, choice)


async def end(world, stage_id: str) -> None:
    await world.report(StageEventKind.END_CONDITION_MET, stage_id)
    await world.report(StageEventKind.END_ACTIONS, stage_id, detail={"confirmed": True})


# --- which place a new run sheet gets ----------------------------------------------------------


async def test_sheets_filed_ahead_take_the_protocols_order(world):
    await world.design(THREE)
    for number in (1, 2, 3):
        await world.pending(f"stage-{number}")

    assert places(world) == [1, 2, 3]


async def test_a_redone_stage_keeps_its_place_each_time(world):
    await world.design(THREE)
    for number in range(1, 5):  # more often than the protocol has stages
        await world.running(f"stage-{number}")
        await stop(world, f"stage-{number}", "redo")
    await world.pending("stage-5")

    assert places(world) == [1] * 5


async def test_a_skipped_stage_keeps_its_place(world):
    await world.design(THREE)
    await world.running("stage-1")
    await stop(world, "stage-1", "next")
    await world.pending("stage-2")

    assert places(world) == [1, 2]


async def test_an_ended_stage_keeps_its_place(world):
    await world.design(THREE)
    await world.running("stage-1")
    await end(world, "stage-1")
    await world.running("stage-2")
    await stop(world, "stage-2", "redo")
    await world.pending("stage-3")

    assert places(world) == [1, 2, 2]


async def test_a_withdrawn_draft_gives_its_place_back(world):
    await world.design(THREE)
    await world.approved("stage-1")
    world.svc.revoke_approval("stage-1", world.op)
    await choose(world, "redo")
    await world.pending("stage-2")

    assert places(world) == [1, 1]


async def test_a_redo_leaves_the_stages_filed_ahead_alone(world):
    await world.design(THREE)
    await world.pending("stage-1")
    await world.pending("stage-2")
    await world.pending("stage-3")
    await stop(world, "stage-1", "redo")
    await world.pending("stage-4")

    assert places(world) == [1, 2, 3, 1]


async def test_a_new_version_keeps_the_place(world):
    await world.design(THREE)
    await world.pending("stage-1")
    await world.pending("stage-2")
    await stop(world, "stage-1", "redo")
    await world.pending("stage-2", version=2)

    assert world.svc.store.stage("stage-2").run_sheet_version == 2
    assert place(world, "stage-2") == 2


@pytest.mark.parametrize("stages", [(), ("vegetative",)])
async def test_a_protocol_with_one_stage_or_none_has_one_place(world, stages):
    await world.design(stages)
    await world.pending("stage-1")
    await stop(world, "stage-1", "redo")
    await world.pending("stage-2")

    assert places(world) == [1, 1]


async def test_repeated_stage_names_are_different_places(world):
    await world.design(("growth", "growth"))
    await world.pending("stage-1")
    await world.pending("stage-2")

    assert places(world) == [1, 2]


async def test_a_clock_set_back_between_stop_and_filing_changes_nothing(world):
    await world.design(THREE)
    await world.running("stage-1")
    await stop(world, "stage-1", "redo")
    world.clock.jump(-3600)
    await world.pending("stage-2")
    await world.pending("stage-3")

    assert places(world) == [1, 1, 2]


async def test_the_place_is_never_changed_afterwards(world):
    await world.pending("stage-1")
    store = world.svc.store
    with pytest.raises(ValueError, match="protocol_stage"):
        store.update_stage(store.stage("stage-1"), protocol_stage=2)

    assert place(world, "stage-1") == 1


# --- two stopped stages, one choice ------------------------------------------------------------


@pytest.mark.parametrize(
    ("order", "choice", "following"),
    [
        (("stage-1", "stage-2"), "next", 1),  # only the second is skipped
        (("stage-2", "stage-1"), "next", 2),
        (("stage-1", "stage-2"), "redo", 1),
        (("stage-2", "stage-1"), "redo", 1),
    ],
)
async def test_a_choice_skips_only_the_stage_it_was_asked_for(world, order, choice, following):
    await world.design(THREE)
    await world.pending("stage-1")
    await world.pending("stage-2")
    for stage_id in order:
        await stop(world, stage_id)
    store = world.svc.store
    foretold = places_after_choice(store, store.round(world.round_id))[choice]

    await choose(world, choice)
    await world.pending("stage-3")

    assert place(world, "stage-3") == following == foretold


async def test_a_choice_that_cannot_be_made_foretells_nothing(world):
    await world.design(THREE[:2])
    await world.running("stage-1")
    await end(world, "stage-1")
    await world.pending("stage-2")
    await stop(world, "stage-2")
    store = world.svc.store

    assert places_after_choice(store, store.round(world.round_id)) == {"redo": 2, "next": None}


async def test_a_live_stage_leaves_nothing_to_foretell(world):
    await world.design(THREE)
    await world.pending("stage-1")
    await world.running("stage-2")
    await stop(world, "stage-1")
    store = world.svc.store

    assert places_after_choice(store, store.round(world.round_id)) == {"redo": None, "next": None}


# --- the choice names the stage it answers -----------------------------------------------------


@pytest.mark.parametrize("choice", ["redo", "next", "verify"])
async def test_a_choice_for_another_stage_is_refused_and_changes_nothing(world, choice):
    await world.design(THREE)
    await world.pending("stage-1")
    await world.pending("stage-2")
    await stop(world, "stage-1")
    await stop(world, "stage-2")
    before = world.svc.store.round(world.round_id)

    with pytest.raises(Denied) as caught:
        await choose(world, choice, stage_id="stage-1")

    assert (caught.value.code, caught.value.reason) == ("state", "round_choice_stage_changed")
    assert caught.value.params == {"round_id": world.round_id, "stage_id": "stage-2"}
    assert world.svc.store.round(world.round_id) == before
    assert world.svc.store.choices(world.round_id) == ()
    await choose(world, choice, stage_id="stage-2")


async def test_an_abort_is_never_refused_for_the_stage_it_names(world):
    await world.design(THREE)
    await world.pending("stage-1")
    await stop(world, "stage-1")

    assert await choose(world, "abort", stage_id="stage-other") is RoundState.ABORTED


# --- records that do not add up ----------------------------------------------------------------


async def test_records_that_do_not_add_up_leave_the_place_unknown(world, caplog):
    await world.design(THREE)
    await world.pending("stage-1")
    await stop(world, "stage-1", "next")
    world.db.execute("DELETE FROM wf_round_choices")  # which stage was skipped is lost

    with caplog.at_level(logging.WARNING):
        await world.running("stage-2")

    assert place(world, "stage-2") is None
    assert "stage-2" in caplog.text
    assert world.state("stage-2") == "running"  # approved and started as any other


async def test_an_unknown_place_that_is_held_leaves_the_next_one_unknown(world):
    await world.design(THREE)
    await world.pending("stage-1")
    world.db.execute("UPDATE wf_stages SET protocol_stage = NULL")
    await world.pending("stage-2")
    assert place(world, "stage-2") is None

    await stop(world, "stage-1", "redo")
    await stop(world, "stage-2", "redo")
    await world.pending("stage-3")  # nothing unknown holds a place any more

    assert place(world, "stage-3") == 1


# --- any order of steps ------------------------------------------------------------------------


async def random_step(world, rng: random.Random, prefix: str, filed: list[str]) -> None:
    step = rng.choice(("file", "file", "start", "start", "end", "stop", "choose", "choose"))
    stage_id = rng.choice(filed) if filed else None
    if step == "file":
        new = f"{prefix}-{len(filed)}"
        await world.pending(new, protocol_id=f"protocol-{prefix}")
        filed.append(new)
    elif step == "choose":
        await choose(world, rng.choice(("redo", "redo", "next", "next", "abort")))
    elif stage_id is None:
        return
    elif step == "start":
        world.svc.approve(stage_id, world.op)
        await world.svc.start_stage(stage_id, world.op)
    elif step == "end":
        await end(world, stage_id)
    else:
        await stop(world, stage_id)


async def random_round(world, rng: random.Random, prefix: str, after_step=None) -> None:
    """A round of random length driven by random steps; a refused step changes nothing."""
    world.project_id = world.svc.create_project("random steps", world.op)
    stages = THREE[: rng.randint(1, 3)]
    protocol = make_protocol(id=f"protocol-{prefix}", project_id=world.project_id, stages=stages)
    world.svc.save_protocol(protocol, world.op)
    world.round_id = world.svc.create_round(world.project_id, protocol.id, world.op)
    filed: list[str] = []
    for _ in range(rng.randint(3, 20)):
        world.clock.jump(rng.choice((-60, 0, 60)))
        try:
            await random_step(world, rng, prefix, filed)
        except Denied:
            pass
        if after_step:
            after_step()
    if (live := world.svc.store.live_in_round(world.round_id)) is not None:
        await stop(world, live.stage_id)  # the next round needs the device


async def test_the_held_places_always_add_up(world):
    rng = random.Random(261)
    store = world.svc.store
    checked = 0

    def adds_up() -> None:
        nonlocal checked
        rnd = store.round(world.round_id)
        stages = store.stages_of_round(rnd.id)
        skipped = {c["stage_id"] for c in store.choices(rnd.id) if c["choice"] == "next"}
        waiting = [row for row in stages if row.state not in STAGE_TERMINAL]
        ended = [row for row in stages if row.state is StageState.ENDED]
        passed = [row for row in stages if row.stage_id in skipped]
        held = [row.protocol_stage for row in (*waiting, *ended, *passed)]
        assert None not in held and len(set(held)) == len(held)
        assert len(held) == rnd.stages_done + len(waiting)
        total = max(store.stage_total(rnd), 1)
        if len(waiting) < total - rnd.stages_done:
            assert next_place(total, rnd.stages_done, stages, skipped) is not None
        checked += 1

    for number in range(60):
        await random_round(world, rng, f"stage-{number}", adds_up)

    assert checked > 300
