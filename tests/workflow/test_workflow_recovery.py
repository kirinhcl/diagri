import pytest

from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.ports import Denied, Difference, PumpOffClearance
from growbridge.ports import StageEventKind as Kind
from growbridge.sim.fixtures import make_safety
from growbridge.workflow.service import WorkflowService

STAGE, CARE, MANUAL = RightKind.STAGE, RightKind.CARE, RightKind.MANUAL


def unknown_action(world) -> ActionRecord:
    return ActionRecord(
        request_id="r-1",
        state=ActionState.UNKNOWN,
        channel=Channel.LIGHT,
        planned_level=60,
        right_number=1,
        right_kind=STAGE,
        trigger="light-on",
        created_at=world.clock.now(),
    )


def lost_difference() -> Difference:
    return Difference(channel=Channel.LIGHT, field="level", expected=60, actual=0)


async def reach(world, start: str) -> None:
    """Run a stage and bring it to ``running``, ``paused``, ``manual`` or ``pending_review``."""
    if start == "pending_review":
        await world.approved()
        return
    await world.running()
    if start == "paused":
        await world.svc.pause_stage("stage-1", world.op, "x")
    if start == "manual":
        await world.svc.takeover("stage-1", world.op)


async def restarted(world, start: str = "running") -> None:
    await reach(world, start)
    await world.svc.on_restart()


# --- entering recovery_check -------------------------------------------------------------------


@pytest.mark.parametrize("start", ["running", "paused", "manual"])
async def test_stage_restart_moves_a_live_stage_to_recovery_check_and_drops_rights(world, start):
    world.control.stopped = False  # care is only restored once old writes are confirmed gone
    await restarted(world, start)
    runtime = world.svc.stage("stage-1")
    assert runtime.state.value == "recovery_check"
    assert runtime.prior_state.value == start
    assert runtime.right_number is None
    assert runtime.care_right is None and runtime.manual_right is None


async def test_stage_restart_moves_a_pending_stage_to_recovery_check(world):
    await restarted(world, "pending_review")
    runtime = world.svc.stage("stage-1")
    assert runtime.state.value == "recovery_check"
    assert runtime.prior_state.value == "pending_review"
    assert world.svc.approvals("stage-1")[0].voided_at is None


async def test_stage_restart_leaves_finished_stages_alone(world):
    await world.running()
    await world.svc.stop_stage("stage-1", world.op)
    await world.svc.on_restart()
    assert world.state() == "stopped"


async def test_stage_restart_twice_keeps_the_original_prior_state(world):
    await restarted(world, "paused")
    await world.svc.on_restart()
    runtime = world.svc.stage("stage-1")
    assert runtime.state.value == "recovery_check" and runtime.prior_state.value == "paused"


async def test_stage_recovery_number_bump_voids_the_approval_and_enters_recovery_check(world):
    await world.running()
    world.control.stopped = False
    world.control.bump_recovery("restored from backup")
    await world.svc.on_recovery_bump()
    runtime = world.svc.stage("stage-1")
    assert runtime.state.value == "recovery_check"
    assert runtime.prior_state.value == "running"
    assert runtime.right_number is None and runtime.care_right is None
    assert all(approval.voided_at is not None for approval in world.svc.approvals("stage-1"))


async def test_stage_restart_state_is_stored_for_the_next_process(world, db, clock, control):
    await world.running()
    await world.svc.on_restart()
    again = WorkflowService(db, clock, control)
    assert again.stage("stage-1").state.value == "recovery_check"
    assert again.active_stage().stage_id == "stage-1"


# --- leaving recovery_check: transport confirmed -----------------------------------------------


async def test_stage_recovery_check_to_paused_when_transport_readback_and_actions_are_clean(world):
    await restarted(world, "running")
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "paused"
    assert runtime.prior_state is None
    assert runtime.right_number is None
    assert runtime.care_right in world.control.live(CARE)
    assert world.control.expected_seen[-1] == world.sheet().expected_levels(world.clock.now())


async def test_stage_recovery_check_from_paused_goes_back_to_paused(world):
    await restarted(world, "paused")
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"


@pytest.mark.parametrize("breakage", ["not_stopped", "interlock", "unsettled"])
async def test_stage_recovery_check_stays_while_a_condition_fails(world, control, breakage):
    await restarted(world, "running")
    if breakage == "not_stopped":
        control.stopped = False
    if breakage == "interlock":
        control.interlock = True
    if breakage == "unsettled":
        control.unsettled = (unknown_action(world),)
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "recovery_check"


async def test_running_stage_leaves_recovery_check_despite_differences(world, control):
    await restarted(world, "running")
    control.diffs = (lost_difference(),)
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "paused"
    assert world.svc.history("stage-1")[-1]["event"] == "recovery_exit"


async def test_stage_restarted_twice_while_running_leaves_despite_differences(world, control):
    await restarted(world, "running")
    await world.svc.on_restart()
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"


async def test_unreadable_state_keeps_recovery_check(world, control):
    await restarted(world, "running")
    control.differences_error = Denied("unreadable", "device state cannot be read")
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"


async def test_paused_by_external_change_still_needs_a_match(world, control):
    await world.running()
    await world.report(Kind.EXTERNAL_CHANGE)
    await world.svc.on_restart()
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"
    control.diffs = ()
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"


async def test_paused_by_disconnect_leaves_despite_differences(world, control):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    await world.svc.on_restart()
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"


async def test_restore_from_backup_still_goes_to_review(world, control):
    await world.running()
    control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "pending_review"


async def test_restore_from_backup_with_differences_stays_in_recovery_check(world, control):
    await world.running()
    control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"
    control.diffs = ()
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "pending_review"


async def test_a_recovery_bump_on_an_outage_pause_with_differences_stays_in_recovery_check(
    world, control
):
    """Only a restart's recovery may leave differences for the resume path: a restore from a
    backup on a stage an outage paused needs a match like any other."""
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"
    control.diffs = ()
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "pending_review"


async def test_restart_then_restore_with_differences_goes_to_review_never_back_to_running(
    world, control
):
    await world.running()
    await world.svc.on_restart()
    control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    control.diffs = (lost_difference(),)
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "pending_review"  # a new number always needs a new approval


async def test_paused_by_an_expired_outage_leaves_despite_differences(world, control):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    await world.report(Kind.MAX_WAIT_EXPIRED)
    await world.svc.on_restart()
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"


async def test_stage_recovery_check_exit_when_the_conditions_become_true(world, control):
    await restarted(world, "running")
    control.stopped = False
    await world.svc.try_exit_recovery("stage-1")
    control.stopped = True
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"


async def test_stage_exit_of_a_stage_that_is_not_in_recovery_is_a_no_op(world):
    await world.running()
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "running"


# --- leaving recovery_check: on-site check -----------------------------------------------------


async def test_stage_recovery_check_to_paused_by_an_onsite_check_even_with_failures(world, control):
    await restarted(world, "running")
    control.stopped = False
    control.diffs = (lost_difference(),)
    runtime = await world.svc.record_onsite_check("stage-1", world.op, "checked the tent")
    assert runtime.state.value == "paused"
    assert ("onsite_check", "op-1", "checked the tent") in control.log
    notes = [row for row in world.svc.history("stage-1") if row["event"] == "onsite_check"]
    assert notes[0]["detail"]["note"] == "checked the tent"


async def test_stage_onsite_check_needs_an_operator_and_a_stage_in_recovery(world):
    await restarted(world, "running")
    with pytest.raises(Denied) as caught:
        await world.svc.record_onsite_check("stage-1", world.actor("model"), "x")
    assert caught.value.code == "model_role"
    await world.svc.try_exit_recovery("stage-1")
    await world.svc.resume_stage("stage-1", world.op)
    with pytest.raises(Denied) as caught:
        await world.svc.record_onsite_check("stage-1", world.op, "x")
    assert caught.value.code == "state"


async def test_stage_onsite_check_does_not_carry_over_to_a_later_recovery(world, control):
    await restarted(world, "running")
    await world.svc.record_onsite_check("stage-1", world.op, "first")
    await world.svc.on_restart()
    control.stopped = False
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "recovery_check"


# --- destinations ------------------------------------------------------------------------------


async def test_stage_recovery_check_from_manual_issues_a_new_manual_right_and_stays_manual(world):
    await restarted(world, "manual")
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "manual"
    assert runtime.manual_right in world.control.live(MANUAL)
    assert world.control.rights[runtime.manual_right].operator == "op-1"
    assert runtime.right_number is None and runtime.care_right is None


async def test_stage_recovery_check_from_pending_review_goes_back_to_pending_review(world):
    await restarted(world, "pending_review")
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "pending_review"
    assert world.svc.approvals("stage-1")[0].voided_at is None
    started = await world.svc.start_stage("stage-1", world.op)
    assert started.state.value == "running"


@pytest.mark.parametrize("start", ["running", "paused", "manual", "pending_review"])
async def test_stage_recovery_with_a_new_recovery_number_always_returns_to_pending_review(
    world, start
):
    await reach(world, start)
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "pending_review"
    assert runtime.right_number is None and runtime.manual_right is None
    assert all(a.voided_at is not None for a in world.svc.approvals("stage-1"))
    assert world.round_state() == "stage_review"
    with pytest.raises(Denied) as caught:
        await world.svc.start_stage("stage-1", world.op)
    assert caught.value.code == "approval_invalid"


async def test_stage_recovery_with_a_new_number_needs_the_safety_config_confirmed_first(world):
    await world.running()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    world.control.safety_config = None
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "recovery_check"
    world.control.safety_config = make_safety(approved_by="op-1", approved_at=1.0)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "pending_review"


async def test_stage_reapproval_after_a_recovery_number_change_can_start_again(world):
    await world.running()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    await world.svc.try_exit_recovery("stage-1")
    approval = world.svc.approve("stage-1", world.op)
    assert approval.recovery_number == world.control.recovery_number()
    runtime = await world.svc.start_stage("stage-1", world.op)
    assert runtime.state.value == "running"
    assert world.round_state() == "stage_running"


async def test_stage_end_pending_survives_recovery(world):
    await world.running()
    await world.report(Kind.END_CONDITION_MET)
    await world.svc.on_restart()
    runtime = await world.svc.try_exit_recovery("stage-1")
    assert runtime.state.value == "paused" and runtime.end_pending is True


# --- care right after a restart ----------------------------------------------------------------


async def end_first_of_two(world) -> None:
    await world.design(("a", "b"))
    await world.running()
    await world.report(Kind.END_CONDITION_MET)
    await world.report(Kind.END_ACTIONS, detail={"confirmed": True})


async def test_stage_restart_restores_the_care_right_of_an_ended_stage_once_transport_stopped(
    world, control
):
    await end_first_of_two(world)
    old_care = world.svc.stage("stage-1").care_right
    control.stopped = False
    control.revoked.add(old_care)
    await world.svc.on_restart()
    assert world.svc.stage("stage-1").care_right is None
    control.stopped = True
    await world.svc.restore_care()
    new_care = world.svc.stage("stage-1").care_right
    assert new_care is not None and new_care != old_care
    assert new_care in control.live(CARE)


async def test_stage_restore_care_does_nothing_while_transport_is_unconfirmed(world, control):
    await end_first_of_two(world)
    control.stopped = False
    await world.svc.on_restart()
    await world.svc.restore_care()
    assert world.svc.stage("stage-1").care_right is None


# --- what entered recovery decides whether differences may be put back later --------------------


async def test_dropped_pause_event_during_recovery_check_keeps_paused_stage_held(world, control):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    await world.svc.on_restart()
    await world.report(Kind.EXTERNAL_CHANGE)  # dropped in recovery_check
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"


async def test_pump_off_unconfirmed_recovery_still_needs_a_match(world, control):
    await world.running()
    await world.report(Kind.PUMP_OFF_UNCONFIRMED)
    assert world.state() == "recovery_check"
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"
    control.diffs = ()
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"


async def test_restart_on_top_of_pump_off_unconfirmed_still_needs_a_match(world, control):
    await world.running()
    await world.report(Kind.PUMP_OFF_UNCONFIRMED)
    await world.svc.on_restart()
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"


async def test_unconfirmed_end_actions_recovery_still_needs_a_match(world, control):
    await world.running()
    await world.report(Kind.END_CONDITION_MET)
    await world.report(Kind.END_ACTIONS, detail={"confirmed": False})
    assert world.state() == "recovery_check"
    assert world.svc.history("stage-1")[-1]["event"] == "end_actions"
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"


# --- a pump-off-unconfirmed recovery the read-back and the edge's report clear ------------------


def pump_cleared(world, edge: bool = True) -> PumpOffClearance:
    """The control service's evidence: the read-back now, with or without the edge's report."""
    now = world.clock.now()
    world.control.clearance = PumpOffClearance(
        pump_off_request_id="pumpoff_1",
        pump_off_at=now,
        run_request_id="run-1",
        edge_received_at=now if edge else None,
        edge_off_at=now - 3 if edge else None,
    )
    return world.control.clearance


async def pump_off_unconfirmed(world, start: str | None = "running") -> float:
    """The stage is in ``start`` (None: as it is) when the pump-off is not confirmed; returns
    the time it entered recovery."""
    if start is not None:
        await reach(world, start)
    world.clock.advance(5)
    await world.report(Kind.PUMP_OFF_UNCONFIRMED)
    assert world.state() == "recovery_check"
    entered = world.svc.history("stage-1")[-1]["at"]
    world.clock.advance(5)
    return entered


def exit_detail(world) -> dict:
    last = world.svc.history("stage-1")[-1]
    assert last["event"] == "recovery_exit"
    return last["detail"]


async def test_an_edge_confirmed_pump_off_leaves_recovery_despite_differences(world, control):
    entered = await pump_off_unconfirmed(world)
    evidence = pump_cleared(world)
    control.diffs = (lost_difference(),)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"

    assert control.clearance_asked[-1] == entered
    assert exit_detail(world) == {
        "clearance": "edge_confirmed",
        "pump_off_request_id": "pumpoff_1",
        "pump_off_at": evidence.pump_off_at,
        "run_request_id": "run-1",
        "edge_received_at": evidence.edge_received_at,
        "edge_off_at": evidence.edge_off_at,
    }
    assert world.svc.auto_resume_reason_for("stage-1") == "pump_off_cleared"


@pytest.mark.parametrize("evidence", ["readback_only", "none", "unreadable"])
async def test_without_the_edge_a_pump_off_recovery_still_needs_a_match(world, control, evidence):
    await pump_off_unconfirmed(world)
    if evidence == "readback_only":
        pump_cleared(world, edge=False)
    if evidence == "unreadable":
        pump_cleared(world)
        control.clearance_error = True
    control.diffs = (lost_difference(),)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"


async def test_readback_only_leaves_when_the_device_matches_and_waits_for_a_person(world):
    await pump_off_unconfirmed(world)
    evidence = pump_cleared(world, edge=False)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"

    assert exit_detail(world) == {
        "clearance": "readback_only",
        "pump_off_request_id": "pumpoff_1",
        "pump_off_at": evidence.pump_off_at,
        "run_request_id": "run-1",
    }
    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_a_pump_off_recovery_without_any_readback_records_no_clearance(world):
    await pump_off_unconfirmed(world)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"

    assert "clearance" not in exit_detail(world)
    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_a_readback_from_before_the_recovery_does_not_count(world, control):
    await world.running()
    pump_cleared(world)  # read back before the stage entered recovery
    await pump_off_unconfirmed(world, start=None)
    control.diffs = (lost_difference(),)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"


async def test_an_edge_confirmed_recovery_of_an_outage_pause_resumes_for_that_outage(
    world, control
):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    await pump_off_unconfirmed(world, start=None)
    pump_cleared(world)
    control.diffs = (lost_difference(),)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"

    assert exit_detail(world)["clearance"] == "edge_confirmed"
    assert world.svc.auto_resume_reason_for("stage-1") == "disconnect_affects"


async def test_an_edge_confirmed_recovery_of_an_operator_pause_still_needs_a_match(world, control):
    await pump_off_unconfirmed(world, start="paused")
    pump_cleared(world)
    control.diffs = (lost_difference(),)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"

    control.diffs = ()
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"
    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_an_edge_confirmed_recovery_of_a_manual_stage_goes_back_to_manual(world):
    await pump_off_unconfirmed(world, start="manual")
    pump_cleared(world)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "manual"
    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_a_restart_on_top_of_an_edge_confirmed_pump_off_still_clears(world, control):
    entered = await pump_off_unconfirmed(world)
    await world.svc.on_restart()
    pump_cleared(world)
    control.diffs = (lost_difference(),)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"
    assert control.clearance_asked[-1] == entered  # the first entry, not the restart
    assert world.svc.auto_resume_reason_for("stage-1") == "pump_off_cleared"


async def test_an_edge_confirmed_pump_off_with_an_unreadable_device_keeps_waiting(world, control):
    await pump_off_unconfirmed(world)
    pump_cleared(world)
    control.differences_error = Denied("unreadable", "device state cannot be read")

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "recovery_check"


async def test_an_onsite_check_exit_records_no_clearance(world, control):
    await pump_off_unconfirmed(world)
    pump_cleared(world)

    await world.svc.record_onsite_check("stage-1", world.op, "checked the tent")

    assert world.state() == "paused"
    assert "clearance" not in exit_detail(world)


async def test_a_restart_recovery_never_asks_for_the_pump_off_evidence(world, control):
    await restarted(world, "running")
    await world.svc.try_exit_recovery("stage-1")
    assert control.clearance_asked == []
    assert "clearance" not in exit_detail(world)


# --- a pause left on the read-back alone looks at the evidence again ---------------------------


async def readback_only_pause(world, start: str = "running") -> float:
    """The device matched, so the recovery was left on the read-back alone, before the edge's
    report was in; returns the time the stage entered recovery."""
    entered = await pump_off_unconfirmed(world, start)
    pump_cleared(world, edge=False)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"
    assert exit_detail(world)["clearance"] == "readback_only"
    world.clock.advance(30)
    return entered


async def test_a_readback_only_pause_resumes_by_itself_once_the_edge_report_counts(world, control):
    entered = await readback_only_pause(world)
    assert world.svc.awaits_pump_off_evidence("stage-1") is True
    evidence = pump_cleared(world)  # the edge's report of the run arrived after the exit
    control.diffs = (lost_difference(),)

    assert world.svc.auto_resume_reason_for("stage-1") == "pump_off_cleared"
    assert control.clearance_asked[-1] == entered
    runtime = await world.svc.auto_resume_stage("stage-1", 300.0)

    assert runtime.state.value == "running"
    last = world.svc.history("stage-1")[-1]
    assert (last["event"], last["detail"]["reason"]) == ("auto_resume", "pump_off_cleared")
    recorded = {key: last["detail"].get(key) for key in ("clearance", "run_request_id")}
    assert recorded == {"clearance": "edge_confirmed", "run_request_id": "run-1"}
    assert last["detail"]["edge_received_at"] == evidence.edge_received_at
    assert last["detail"]["pump_off_request_id"] == "pumpoff_1"
    assert last["detail"]["differences"] == [lost_difference().model_dump(mode="json")]


@pytest.mark.parametrize("evidence", ["readback_only", "none", "unreadable", "interlocked"])
async def test_a_readback_only_pause_without_the_edge_report_stays_with_a_person(
    world, control, evidence
):
    await readback_only_pause(world)
    pump_cleared(world, edge=evidence != "readback_only")
    if evidence == "none":
        control.clearance = None
    control.clearance_error = evidence == "unreadable"
    control.interlock = evidence == "interlocked"

    assert world.svc.auto_resume_reason_for("stage-1") is None
    assert world.svc.pause_cause_for("stage-1") is None
    with pytest.raises(Denied):
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert world.state() == "paused"


async def test_an_operator_resume_of_a_cleared_readback_only_pause_puts_back_differences(
    world, control
):
    await readback_only_pause(world)
    pump_cleared(world)
    control.diffs = (lost_difference(),)

    assert (await world.svc.resume_stage("stage-1", world.op)).state.value == "running"


async def test_a_readback_only_recovery_of_an_operator_pause_never_waits_for_evidence(world):
    await readback_only_pause(world, start="paused")
    pump_cleared(world)

    assert world.svc.awaits_pump_off_evidence("stage-1") is False
    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_the_run_s_unknown_result_dropped_during_the_recovery_does_not_block(world, control):
    """On the tick that reports the unconfirmed pump-off, the executor also reports the run's
    unknown result from the stage as it was (running); the stage is in recovery by then, so
    that report is dropped. The recovery's exit found no action unsettled."""
    await pump_off_unconfirmed(world)
    await world.report(Kind.RESULT_UNKNOWN, detail={"right_number": 1})
    world.clock.advance(5)
    pump_cleared(world)
    control.diffs = (lost_difference(),)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"
    assert world.svc.auto_resume_reason_for("stage-1") == "pump_off_cleared"


async def test_an_unknown_result_dropped_after_the_recovery_still_blocks(world, control):
    await readback_only_pause(world)
    await world.report(Kind.RESULT_UNKNOWN)
    pump_cleared(world)

    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_another_pause_signal_dropped_during_the_recovery_still_blocks(world, control):
    await pump_off_unconfirmed(world)
    await world.report(Kind.EXTERNAL_CHANGE)
    world.clock.advance(5)
    pump_cleared(world)
    control.diffs = (lost_difference(),)

    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"
    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_a_stage_that_is_no_longer_paused_waits_for_no_evidence(world):
    await readback_only_pause(world)
    await world.svc.resume_stage("stage-1", world.op)

    assert world.svc.awaits_pump_off_evidence("stage-1") is False
