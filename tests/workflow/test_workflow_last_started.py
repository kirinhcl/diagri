"""The stage a reading belongs to when it is received: the one under way, else the one started last,
until its round is delivered or aborted. The order is that of the events; no clock takes part."""

import pytest
from test_workflow_round_gates import LIVE, end_stage, make_live, set_round

from growbridge.workflow.states import RoundState


def receiving(world, device: str | None = None) -> str | None:
    """The stage that a reading of the device received now belongs to."""
    store = world.svc.store
    found = store.receiving_stage(device or store.stage("stage-1").device_id)
    if found is None:
        return None
    experiment_id, stage_id = found
    assert experiment_id == store.stage(stage_id).experiment_id
    return stage_id


async def second_round(world, stage_id: str = "stage-2") -> None:
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.pending(stage_id)


async def start(world, stage_id: str) -> None:
    world.svc.approve(stage_id, world.op)
    await world.svc.start_stage(stage_id, world.op)


async def finish(world, how: str, stage_id: str = "stage-1") -> None:
    if how == "end":
        await end_stage(world, stage_id)
    else:
        await world.svc.stop_stage(stage_id, world.op)


async def test_a_stage_that_never_started_receives_nothing(world):
    await world.approved()

    assert receiving(world) is None


@pytest.mark.parametrize("state", LIVE)
async def test_a_stage_under_way_receives_whatever_its_round(world, state):
    await world.running()
    await make_live(world, state)
    set_round(world, state=RoundState.DELIVERED)

    assert receiving(world) == "stage-1"


@pytest.mark.parametrize("how", ["end", "stop"])
async def test_a_finished_stage_receives_until_its_round_is_over(world, how):
    await world.running()
    await finish(world, how)
    assert receiving(world) == "stage-1"

    set_round(world, state=RoundState.DELIVERED)

    assert receiving(world) is None


@pytest.mark.parametrize("step", [-7200, 0, 7200], ids=["set back", "steady", "set forward"])
@pytest.mark.parametrize("how", ["end", "stop"])
async def test_the_stage_started_last_receives_whatever_the_clock_says(world, step, how):
    await world.running()
    await end_stage(world)
    world.clock.jump(step)
    await second_round(world)
    assert receiving(world) == "stage-1"  # filed is not started

    await start(world, "stage-2")
    assert receiving(world) == "stage-2"
    await finish(world, how, "stage-2")

    assert receiving(world) == "stage-2"


async def test_the_order_is_that_of_the_starts_and_not_of_the_filing(world):
    await world.approved()
    first_round = world.round_id
    await second_round(world)
    await start(world, "stage-2")
    await end_stage(world, "stage-2")
    world.round_id = first_round
    world.clock.jump(-7200)
    await world.svc.start_stage("stage-1", world.op)
    await end_stage(world)

    assert receiving(world) == "stage-1"


@pytest.mark.parametrize("over", ["aborted", "delivered", "released"])
async def test_no_earlier_stage_takes_over_once_the_last_one_is_done(world, over):
    """The first round stays open: its stage is not the last one, so it gets nothing more."""
    await world.running()
    await end_stage(world)
    await second_round(world)
    await start(world, "stage-2")
    await end_stage(world, "stage-2")
    if over == "aborted":
        await world.svc.abort_round(world.round_id, world.op)
    elif over == "delivered":
        set_round(world, state=RoundState.DELIVERED)
    else:
        world.svc.store.release_care_of_device(world.svc.store.stage("stage-2").device_id)

    assert receiving(world) is None


async def test_a_stage_started_again_after_a_recovery_is_the_last_one_again(world):
    await world.running()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    await world.svc.try_exit_recovery("stage-1")
    assert world.state() == "pending_review"
    assert receiving(world) == "stage-1"  # started, and its round is open
    world.clock.jump(-7200)

    await start(world, "stage-1")

    assert receiving(world) == "stage-1"
    starts = [entry for entry in world.svc.store.history("stage-1") if entry["event"] == "start"]
    assert len(starts) == 2


async def test_another_devices_stages_do_not_count(world):
    await world.running()

    assert receiving(world, "another device") is None


async def test_a_start_the_history_does_not_know_gives_no_stage(world):
    """Its place in the order is not known, and nothing guesses it from the clock."""
    await world.running()
    await end_stage(world)
    world.svc.db.execute("UPDATE wf_history SET event = 'other' WHERE event = 'start'")

    assert receiving(world) is None


async def test_it_only_reads_and_never_a_run_sheet(world):
    """It runs for every reading, on the control path."""
    await world.running()
    device = world.svc.store.stage("stage-1").device_id
    statements = []
    world.svc.db.connection.set_trace_callback(statements.append)

    found = world.svc.store.receiving_stage(device)

    world.svc.db.connection.set_trace_callback(None)
    assert found is not None
    assert statements and all(sql.startswith("SELECT") for sql in statements)
    assert not [sql for sql in statements if "wf_run_sheets" in sql]
