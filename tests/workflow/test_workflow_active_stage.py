"""The active stage follows the stage, not the round: a live stage is governed whatever became of
its round, and a person can always run it down. Such rows come from data older versions stored."""

import pytest
from test_workflow_round_gates import LIVE, end_stage, make_live, set_round

from growbridge.archive.models import RightKind
from growbridge.ports import Denied
from growbridge.ports import StageEventKind as Kind
from growbridge.workflow.states import RoundState

PAST = (RoundState.DELIVERED, RoundState.ABORTED, RoundState.DATA_VERIFICATION)


async def live_in(world, round_state, state="running"):
    """Stage 1 live in ``state`` while its round is stored as ``round_state``."""
    await world.running()
    await make_live(world, state)
    set_round(world, state=round_state)


# --- which stage is active ---------------------------------------------------------------------


@pytest.mark.parametrize("round_state", PAST)
@pytest.mark.parametrize("state", LIVE)
async def test_a_live_stage_is_active_whatever_its_round(world, round_state, state):
    await live_in(world, round_state, state)

    active = world.svc.active_stage()

    assert active is not None and active.stage_id == "stage-1" and active.state.value == state


async def test_a_recovering_stage_without_a_prior_state_counts_as_live(world):
    await live_in(world, RoundState.DELIVERED, "recovery_check")
    stage = world.svc.store.stage("stage-1")
    world.svc.store.update_stage(stage, prior_state=None)

    assert world.svc.active_stage().stage_id == "stage-1"


async def test_an_ended_stage_of_a_delivered_round_is_not_active(world):
    await world.running()
    await end_stage(world)
    set_round(world, state=RoundState.DELIVERED)

    assert world.svc.active_stage() is None
    assert world.svc.active_stage(include_released=True) is None


async def test_a_stage_back_in_review_is_not_active_in_a_delivered_round(world):
    await world.running()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    await world.svc.try_exit_recovery("stage-1")
    assert world.svc.stage("stage-1").started_at is not None
    set_round(world, state=RoundState.DELIVERED)

    assert world.svc.active_stage() is None

    await world.svc.on_restart()  # the draft is checked like any other, and holds no right
    assert world.state() == "recovery_check"
    assert world.svc.active_stage() is None
    assert world.control.live(RightKind.CARE) == []


async def test_a_live_stage_comes_before_a_finished_one_started_later(world):
    await world.running()
    set_round(world, state=RoundState.DELIVERED)
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.pending("stage-2")
    store = world.svc.store
    later = store.stage("stage-1").started_at + 60
    store.update_stage(store.stage("stage-2"), state="ended", started_at=later)

    assert world.svc.active_stage().stage_id == "stage-1"

    await world.svc.stop_stage("stage-1", world.op)
    assert world.svc.active_stage().stage_id == "stage-2"


async def test_a_released_greenhouse_still_has_no_active_stage(world):
    await world.running()
    await end_stage(world)
    world.svc.store.release_care_of_device(world.svc.store.stage("stage-1").device_id)

    assert world.svc.active_stage() is None
    assert world.svc.active_stage(include_released=True).stage_id == "stage-1"


# --- without a stage under way: the one started last, by the order of the starts ----------------


async def second_stage(world, step: float) -> None:
    """Stage 1 ends, the wall clock moves by ``step``, and stage 2 of a new round starts."""
    await world.running()
    await end_stage(world)
    world.clock.jump(step)
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.running("stage-2")


def forget_start(world, stage_id: str) -> None:
    """As in a row whose start the history does not hold."""
    world.db.execute(
        "UPDATE wf_history SET event = 'other' WHERE event = 'start' AND stage_id = ?", (stage_id,)
    )


def chosen(world) -> tuple[str | None, str | None]:
    """The active stage, and the last one started on the device."""
    active = world.svc.active_stage()
    last = world.svc.store.last_started_on(world.svc.store.stage("stage-1").device_id)
    return active and active.stage_id, last and last.stage_id


@pytest.mark.parametrize("step", [-7200, 0, 7200], ids=["set back", "steady", "set forward"])
@pytest.mark.parametrize("how", ["end", "stop"])
async def test_the_stage_started_last_is_chosen_whatever_the_clock_says(world, step, how):
    await second_stage(world, step)
    assert chosen(world) == ("stage-2", "stage-2")
    if how == "end":
        await end_stage(world, "stage-2")
    else:
        await world.svc.stop_stage("stage-2", world.op)

    assert chosen(world) == ("stage-2", "stage-2")


async def test_a_second_start_of_a_stage_counts(world):
    """Stage 1 goes back to review after a recovery and starts again after stage 2."""
    await world.running()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    await world.svc.try_exit_recovery("stage-1")
    first_round = world.round_id
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.running("stage-2")
    await end_stage(world, "stage-2")
    assert chosen(world) == ("stage-2", "stage-2")
    world.round_id = first_round
    world.clock.jump(-7200)
    world.svc.approve("stage-1", world.op)
    await world.svc.start_stage("stage-1", world.op)
    await end_stage(world)

    assert chosen(world) == ("stage-1", "stage-1")


async def test_a_released_last_stage_lets_no_earlier_one_come_forward(world):
    await second_stage(world, -7200)
    await end_stage(world, "stage-2")
    store = world.svc.store
    store.update_stage(store.stage("stage-2"), care_released=True)

    assert world.svc.active_stage() is None
    assert world.svc.active_stage(include_released=True).stage_id == "stage-2"
    assert store.last_started_on(store.stage("stage-1").device_id).care_released


async def test_a_stage_without_a_recorded_start_comes_after_the_recorded_ones(world):
    """Its place in the order is unknown; its start time does not put it before a known one."""
    await second_stage(world, -7200)
    await end_stage(world, "stage-2")
    forget_start(world, "stage-1")

    assert chosen(world) == ("stage-2", "stage-2")


async def test_stages_without_any_recorded_start_go_by_their_start_time(world):
    """Nothing better is known, and the plants of the last one still need care."""
    await second_stage(world, 60)
    await end_stage(world, "stage-2")
    forget_start(world, "stage-1")
    forget_start(world, "stage-2")

    assert chosen(world) == ("stage-2", "stage-2")


@pytest.mark.parametrize("state", LIVE)
async def test_a_stage_under_way_without_a_recorded_start_still_comes_first(world, state):
    await second_stage(world, -7200)
    await make_live(world, state, "stage-2")
    forget_start(world, "stage-2")

    assert chosen(world) == ("stage-2", "stage-2")


@pytest.mark.parametrize("read", ["active", "last_started_on"])
async def test_choosing_the_stage_never_reads_the_whole_history(world, read):
    """It runs in every tick, and the history only grows."""
    await second_stage(world, 0)
    store, statements = world.svc.store, []
    args = () if read == "active" else (store.stage("stage-1").device_id,)
    world.db.connection.set_trace_callback(statements.append)
    getattr(store, read)(*args)
    world.db.connection.set_trace_callback(None)

    (sql,) = statements
    plan = [row["detail"] for row in world.db.query(f"EXPLAIN QUERY PLAN {sql}")]

    history = [step for step in plan if step.split()[1] in ("h", "wf_history")]
    assert history and all(step.startswith("SEARCH") for step in history), plan


# --- what a person can still do ----------------------------------------------------------------


@pytest.mark.parametrize("round_state", PAST)
@pytest.mark.parametrize("state", LIVE)
async def test_a_live_stage_can_be_stopped_whatever_its_round(world, round_state, state):
    await live_in(world, round_state, state)

    await world.svc.stop_stage("stage-1", world.op)

    assert world.state() == "stopped"
    assert world.svc.round_state(world.round_id) is round_state
    assert world.control.live(RightKind.STAGE) == [] and world.control.live(RightKind.MANUAL) == []


@pytest.mark.parametrize("round_state", PAST)
async def test_a_live_stage_can_be_paused_resumed_and_taken_over(world, round_state):
    await live_in(world, round_state)

    await world.svc.pause_stage("stage-1", world.op, "look")
    assert (await world.svc.resume_stage("stage-1", world.op)).state.value == "running"
    assert (await world.svc.takeover("stage-1", world.op)).state.value == "manual"
    back, _ = await world.svc.handback("stage-1", world.op, False)
    assert back.state.value == "running"


@pytest.mark.parametrize("round_state", PAST)
async def test_a_live_stage_can_switch_its_run_sheet(world, round_state):
    await live_in(world, round_state)

    switched = await world.svc.switch_run_sheet("stage-1", world.sheet(version=2), world.op)

    assert switched.run_sheet.version == 2 and switched.state.value == "running"


async def test_an_approval_can_be_renewed_on_resume_in_a_finished_round(world):
    await live_in(world, RoundState.DELIVERED, "paused")
    world.control.capability_version = "caps-2"

    resumed = await world.svc.resume_stage("stage-1", world.op, renew_approval=True)

    assert resumed.state.value == "running"


async def test_an_onsite_check_leaves_recovery_in_a_finished_round(world):
    await live_in(world, RoundState.DELIVERED, "recovery_check")

    checked = await world.svc.record_onsite_check("stage-1", world.op, "looked")

    assert checked.state.value == "paused"


async def test_a_round_in_verification_with_a_live_stage_can_be_aborted(world):
    await live_in(world, RoundState.DATA_VERIFICATION)

    assert (await world.svc.abort_round(world.round_id, world.op)).value == "aborted"
    assert world.state() == "stopped"


# --- the system does not resume in a finished round --------------------------------------------


async def test_a_pause_ends_by_itself_only_while_the_round_is_open(world):
    await world.running()
    await world.report(Kind.READINGS_STALE)
    assert world.svc.auto_resume_reason_for("stage-1") == "readings_stale"

    set_round(world, state=RoundState.DELIVERED)

    assert world.svc.auto_resume_reason_for("stage-1") is None
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 1.0)
    assert caught.value.reason == "not_auto_resumable"
    assert world.state() == "paused"
    assert world.svc.stage("stage-1").care_right in world.control.live(RightKind.CARE)


async def test_a_restart_leaves_the_stage_of_a_delivered_round_paused_with_care(world):
    await live_in(world, RoundState.DELIVERED)

    await world.svc.on_restart()
    await world.svc.try_exit_recovery("stage-1")

    assert world.state() == "paused"
    assert world.svc.auto_resume_reason_for("stage-1") is None
    assert world.control.live(RightKind.CARE)[-1] == world.svc.stage("stage-1").care_right
    assert (await world.svc.resume_stage("stage-1", world.op)).state.value == "running"
