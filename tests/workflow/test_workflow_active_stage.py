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


# --- which stage had started last at some moment ------------------------------------------------


async def test_the_stage_started_last_before_a_moment(world):
    store = world.svc.store
    await world.running()
    device, first = store.stage("stage-1").device_id, store.stage("stage-1").started_at
    await world.svc.abort_round(world.round_id, world.op)
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.pending("stage-2")  # designed, not started: never an answer
    assert store.last_started_before(device, first + 1000).stage_id == "stage-1"
    second = first + 60
    store.update_stage(store.stage("stage-2"), state="running", started_at=second)

    assert store.last_started_before(device, first - 0.001) is None
    assert store.last_started_before(device, first).stage_id == "stage-1"
    between = store.last_started_before(device, second - 0.001)
    assert (between.stage_id, between.state.value) == ("stage-1", "stopped")
    assert store.last_started_before(device, second).stage_id == "stage-2"


async def test_a_stage_of_another_device_never_started_last(world):
    store = world.svc.store
    await world.running()
    stage = store.stage("stage-1")
    assert store.last_started_before("another device", stage.started_at + 1) is None

    await world.svc.abort_round(world.round_id, world.op)
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.pending("stage-2")
    store.update_stage(
        store.stage("stage-2"),
        state="running",
        device_id="another device",
        started_at=stage.started_at + 60,
    )

    found = store.last_started_before(stage.device_id, stage.started_at + 100)
    assert found.stage_id == "stage-1"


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
