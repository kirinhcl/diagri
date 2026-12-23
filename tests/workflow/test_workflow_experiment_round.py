"""An experiment runs in one round: a new stage in another round of the project may not take its
id, because the data of the two rounds could then no longer be told apart."""

import pytest

from growbridge.ports import Denied
from growbridge.ports import StageEventKind as Kind
from growbridge.workflow.states import RoundState

TWO = ("vegetative", "flowering")
SHARED = "experiment-stage-1"


def _next_round(world) -> str:
    return world.svc.create_round(world.project_id, "protocol-1", world.op)


def _stored(world) -> tuple[int, ...]:
    """How many run sheets, stages and history rows the database holds."""
    tables = ("wf_run_sheets", "wf_stages", "wf_history")
    return tuple(world.db.one(f"SELECT COUNT(*) AS n FROM {name}")["n"] for name in tables)


def _refused(world, round_id: str, sheet) -> Denied:
    before = _stored(world)
    state = world.svc.round_state(round_id)
    with pytest.raises(Denied) as denied:
        world.svc.submit_run_sheet(round_id, sheet, world.op)
    assert _stored(world) == before  # nothing was written
    assert world.svc.round_state(round_id) is state
    return denied.value


async def _stored_in_two_rounds(world) -> str:
    """Stage 2 waits for review in a second round under stage 1's experiment, as an earlier
    version stored it. Gives the second round."""
    await world.pending("stage-1")
    second = _next_round(world)
    world.svc.submit_run_sheet(second, world.sheet("stage-2"), world.op)
    sheet = world.sheet("stage-2", experiment_id=SHARED)
    world.db.execute(
        "UPDATE wf_run_sheets SET digest = ?, body = ? WHERE id = ?",
        (sheet.digest(), sheet.model_dump_json(), sheet.id),
    )
    world.db.execute("UPDATE wf_stages SET experiment_id = ? WHERE stage_id = 'stage-2'", (SHARED,))
    assert len(world.svc.store.round_ids_of_experiment(SHARED)) == 2
    return second


# --- refused ---------------------------------------------------------------------------------


async def test_a_second_round_may_not_take_the_first_rounds_experiment(world):
    await world.pending("stage-1")
    second = _next_round(world)

    exc = _refused(world, second, world.sheet("stage-2", experiment_id=SHARED))

    assert (exc.code, exc.reason) == ("state", "experiment_of_another_round")
    assert exc.params == {"experiment_id": SHARED, "round_id": world.round_id}
    assert "new experiment id" in str(exc)  # a model reads only this message


async def test_the_same_sheet_with_a_new_experiment_id_is_accepted(world):
    await world.pending("stage-1")
    second = _next_round(world)
    _refused(world, second, world.sheet("stage-2", experiment_id=SHARED))

    world.svc.submit_run_sheet(second, world.sheet("stage-2", experiment_id="new"), world.op)

    assert world.svc.store.round_ids_of_experiment("new") == (second,)


async def test_an_aborted_round_keeps_its_experiment(world):
    await world.running("stage-1")
    await world.svc.abort_round(world.round_id, world.op)
    second = _next_round(world)

    exc = _refused(world, second, world.sheet("stage-2", experiment_id=SHARED))

    assert exc.reason == "experiment_of_another_round"


async def test_a_waiting_stage_may_not_move_to_another_rounds_experiment(world):
    await world.pending("stage-1")
    second = _next_round(world)
    world.svc.submit_run_sheet(second, world.sheet("stage-2"), world.op)

    exc = _refused(world, second, world.sheet("stage-2", version=2, experiment_id=SHARED))

    assert exc.reason == "run_sheet_rebinds_stage"


async def test_a_switch_may_not_move_a_stage_to_another_rounds_experiment(world):
    await world.pending("stage-1")
    world.round_id = _next_round(world)
    await world.running("stage-2")

    with pytest.raises(Denied) as denied:
        await world.svc.switch_run_sheet(
            "stage-2", world.sheet("stage-2", version=2, experiment_id=SHARED), world.op
        )

    assert denied.value.reason == "run_sheet_mismatch"
    assert world.svc.store.stage("stage-2").experiment_id == "experiment-stage-2"


# --- still allowed within one round ----------------------------------------------------------


async def test_a_replacement_sheet_keeps_its_experiment(world):
    await world.pending("stage-1")

    world.svc.submit_run_sheet(world.round_id, world.sheet(version=2), world.op)

    assert world.svc.store.stage("stage-1").run_sheet_version == 2


async def test_the_next_stage_of_the_round_keeps_the_experiment(world):
    await world.design(TWO)
    await world.running("stage-1")
    await world.report(Kind.END_CONDITION_MET)
    await world.report(Kind.END_ACTIONS, detail={"confirmed": True})

    await world.pending("stage-2", experiment_id=SHARED)

    assert world.svc.store.round_ids_of_experiment(SHARED) == (world.round_id,)


async def test_a_redo_of_a_stopped_stage_keeps_the_experiment(world):
    await world.running("stage-1")
    await world.svc.stop_stage("stage-1", world.op)
    await world.svc.choose_after_stop(world.round_id, "redo", world.op)

    await world.running("stage-1b", experiment_id=SHARED)

    assert world.state("stage-1b") == "running"


# --- stages an earlier version stored in two rounds --------------------------------------------


async def test_a_stage_stored_in_two_rounds_can_still_be_replaced_run_and_stopped(world):
    second = await _stored_in_two_rounds(world)
    replacement = world.sheet("stage-2", version=2, experiment_id=SHARED)

    world.svc.submit_run_sheet(second, replacement, world.op)
    world.svc.revalidate("stage-2")
    world.svc.approve("stage-2", world.op)
    await world.svc.start_stage("stage-2", world.op)
    await world.svc.takeover("stage-2", world.op)
    await world.svc.handback("stage-2", world.op, accept_as_intervention=True)
    await world.svc.stop_stage("stage-2", world.op)

    assert world.state("stage-2") == "stopped"


async def test_a_stage_stored_in_two_rounds_can_still_finish(world):
    second = await _stored_in_two_rounds(world)
    world.svc.approve("stage-2", world.op)
    await world.svc.start_stage("stage-2", world.op)

    await world.report(Kind.END_CONDITION_MET, "stage-2")
    await world.report(Kind.END_ACTIONS, "stage-2", detail={"confirmed": True})

    assert world.state("stage-2") == "ended"
    assert world.svc.round_state(second) is RoundState.DATA_VERIFICATION


async def test_a_round_stored_with_anothers_experiment_goes_on_under_a_new_one(world):
    await world.design(TWO)
    second = await _stored_in_two_rounds(world)

    exc = _refused(world, second, world.sheet("stage-3", experiment_id=SHARED))
    assert exc.reason == "experiment_of_another_round"

    world.svc.submit_run_sheet(second, world.sheet("stage-3", experiment_id="new"), world.op)
    assert world.svc.store.find_stage("stage-3") is not None
