"""Approving and starting look at the round, and a round does not move past a live stage.

The round is asked twice: before anything is handed over, and again in the transaction that
saves the change, because a start waits on the device in between.
"""

import asyncio

import pytest

from growbridge.archive.models import RightKind
from growbridge.ports import Denied
from growbridge.ports import StageEventKind as Kind
from growbridge.workflow.states import RoundState

TWO = ("vegetative", "flowering")
THREE = ("vegetative", "flowering", "ripening")
LIVE = ("running", "paused", "manual", "recovery_check")
CLOSED = (
    (RoundState.DESIGNING, "round_not_in_review"),
    (RoundState.STAGE_RUNNING, "round_not_in_review"),
    (RoundState.DATA_VERIFICATION, "round_not_in_review"),
    (RoundState.ANALYSIS, "round_not_in_review"),
    (RoundState.DELIVERED, "round_already_ended"),
    (RoundState.ABORTED, "round_already_ended"),
)


async def end_stage(world, stage_id="stage-1"):
    await world.report(Kind.END_CONDITION_MET, stage_id)
    await world.report(Kind.END_ACTIONS, stage_id, detail={"confirmed": True})


async def make_live(world, state, stage_id="stage-1"):
    """Bring the running stage into one of the live states."""
    if state == "paused":
        await world.svc.pause_stage(stage_id, world.op, "test")
    elif state == "manual":
        await world.svc.takeover(stage_id, world.op)
    elif state == "recovery_check":
        await world.report(Kind.TRANSPORT_UNCONFIRMED, stage_id)
    assert world.state(stage_id) == state


async def choose(world, choice):
    return await world.svc.choose_after_stop(world.round_id, choice, world.op)


def set_round(world, **changes):
    world.svc.store.update_round(world.round_id, **changes)


def the_round(world):
    return world.svc.store.round(world.round_id)


def approve(world, stage_id):
    world.svc.approve(stage_id, world.op)


async def start(world, stage_id):
    await world.svc.start_stage(stage_id, world.op)


async def refused_approval(world, stage_id="stage-1") -> Denied:
    with pytest.raises(Denied) as caught:
        approve(world, stage_id)
    assert caught.value.code == "state"
    return caught.value


async def refused_start(world, stage_id="stage-1") -> Denied:
    with pytest.raises(Denied) as caught:
        await start(world, stage_id)
    assert caught.value.code == "state"
    return caught.value


def on_first_handover(world, action):
    """Run ``action`` while the first hand-over of a start is awaited."""
    original = world.control.handover

    async def racing(number, reason):
        world.control.handover = original
        await action()
        await original(number, reason)

    world.control.handover = racing


# --- approving and starting by round state -----------------------------------------------------


@pytest.mark.parametrize(("state", "reason"), CLOSED)
async def test_approve_is_refused_unless_the_round_is_in_review(world, state, reason):
    await world.pending()
    set_round(world, state=state)
    before = world.svc.store.stage("stage-1")

    refused = await refused_approval(world)

    assert refused.reason == reason
    assert refused.params == {"round_id": world.round_id, "state": state.value}
    assert world.svc.approvals("stage-1") == ()
    assert world.svc.store.stage("stage-1") == before


@pytest.mark.parametrize(("state", "reason"), CLOSED)
async def test_start_is_refused_unless_the_round_is_in_review(world, state, reason):
    await world.approved()
    set_round(world, state=state)
    before, approvals = world.svc.store.stage("stage-1"), world.svc.approvals("stage-1")

    refused = await refused_start(world)

    assert refused.reason == reason
    assert refused.params == {"round_id": world.round_id, "state": state.value}
    assert world.svc.store.stage("stage-1") == before
    assert world.svc.approvals("stage-1") == approvals
    assert world.control.log == []  # nothing granted, nothing handed over


async def test_the_round_is_named_before_an_approval_that_no_longer_fits(world):
    await world.approved()
    world.control.capability_version = "caps-2"
    set_round(world, state=RoundState.DELIVERED)

    refused = await refused_start(world)

    assert refused.reason == "round_already_ended"
    assert world.svc.approvals("stage-1")[0].voided_at is None


async def test_the_round_is_named_before_a_run_sheet_that_changed_since_its_review(world):
    await world.pending()
    set_round(world, state=RoundState.DELIVERED)

    with pytest.raises(Denied) as caught:
        world.svc.approve("stage-1", world.op, expected_digest="another-sheet")

    assert caught.value.reason == "round_already_ended"


async def test_starting_a_running_stage_again_still_returns_it(world):
    await world.running()
    set_round(world, state=RoundState.DELIVERED)

    assert (await world.svc.start_stage("stage-1", world.op)).state.value == "running"


@pytest.mark.parametrize("choice", ["redo", "next"])
async def test_a_round_waiting_for_a_choice_approves_and_starts_only_after_it(world, choice):
    await world.design(THREE)
    await world.pending("stage-2")
    await world.approved("stage-3")
    await world.running()
    await world.svc.stop_stage("stage-1", world.op)
    waiting = {"round_id": world.round_id, "stage_id": "stage-1"}

    not_approved = await refused_approval(world, "stage-2")
    not_started = await refused_start(world, "stage-3")
    for refused in (not_approved, not_started):
        assert (refused.reason, refused.params) == ("round_awaiting_choice", waiting)

    await choose(world, choice)
    approve(world, "stage-2")
    await start(world, "stage-3")
    assert world.state("stage-3") == "running" and world.round_state() == "stage_running"


async def test_a_choice_awaited_in_review_refuses_too(world):
    await world.design(TWO)
    await world.pending("stage-2")
    await world.approved()
    world.svc.revoke_approval("stage-1", world.op)
    assert world.round_state() == "stage_review"

    assert (await refused_approval(world, "stage-2")).reason == "round_awaiting_choice"


async def test_a_later_stage_is_not_approved_while_the_one_before_runs(world):
    await world.design(TWO)
    await world.pending("stage-2")
    await world.running()

    refused = await refused_approval(world, "stage-2")
    assert refused.params == {"round_id": world.round_id, "state": "stage_running"}

    await end_stage(world)
    approve(world, "stage-2")
    await start(world, "stage-2")
    assert world.state("stage-2") == "running"


async def test_a_stage_back_in_review_after_a_recovery_change_starts_again(world):
    await world.running()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    await world.svc.try_exit_recovery("stage-1")
    assert (world.state(), world.round_state()) == ("pending_review", "stage_review")

    approve(world, "stage-1")
    await start(world, "stage-1")

    assert (world.state(), world.round_state()) == ("running", "stage_running")


# --- the second look, in the transaction -------------------------------------------------------


async def test_approve_looks_at_the_round_again_in_the_transaction(world, monkeypatch):
    await world.pending()
    original = world.svc._approval_for

    def racing(*args):
        set_round(world, state=RoundState.ABORTED)
        return original(*args)

    monkeypatch.setattr(world.svc, "_approval_for", racing)

    assert (await refused_approval(world)).reason == "round_already_ended"
    assert world.svc.approvals("stage-1") == ()


async def next_stage_ready(world):
    """Stage 1 has ended and keeps its care right; stage 2 is approved, stage 3 a draft."""
    await world.design(THREE)
    await world.running()
    await end_stage(world)
    await world.pending("stage-3")
    await world.approved("stage-2")
    return world.svc.stage("stage-1").care_right


async def test_a_round_that_changes_during_the_handover_refuses_the_start(world):
    care = await next_stage_ready(world)

    async def withdraw():
        world.svc.revoke_approval("stage-3", world.op)

    on_first_handover(world, withdraw)
    refused = await refused_start(world, "stage-2")

    assert refused.reason == "round_awaiting_choice"
    assert refused.params == {"round_id": world.round_id, "stage_id": "stage-3"}
    stage = world.svc.store.stage("stage-2")
    assert stage.state.value == "pending_review" and stage.started_at is None
    assert stage.right_number is None and stage.care_right is None
    assert world.svc.history("stage-2") == ()
    assert world.control.live(RightKind.STAGE) == []  # the rights issued for it are withdrawn
    assert world.control.live(RightKind.CARE) == []
    assert care in world.control.revoked

    await world.svc.restore_care()  # what the next tick does
    again = world.svc.stage("stage-1").care_right
    assert again != care and world.control.live(RightKind.CARE) == [again]


async def test_a_start_that_fails_before_the_handover_keeps_the_earlier_care(world):
    care = await next_stage_ready(world)

    async def unreachable():
        raise RuntimeError("device gone")

    on_first_handover(world, unreachable)
    with pytest.raises(RuntimeError):
        await start(world, "stage-2")

    assert world.svc.stage("stage-1").care_right == care
    assert world.control.live(RightKind.CARE) == [care]


async def test_a_start_cancelled_after_the_handover_gives_the_earlier_care_back(world):
    care = await next_stage_ready(world)
    original = world.control.handover

    async def cancelled(number, reason):
        await original(number, reason)
        raise asyncio.CancelledError

    world.control.handover = cancelled
    with pytest.raises(asyncio.CancelledError):
        await start(world, "stage-2")

    assert world.state("stage-2") == "pending_review"
    await world.svc.restore_care()
    again = world.svc.stage("stage-1").care_right
    assert again != care and world.control.live(RightKind.CARE) == [again]


async def test_a_refused_start_withdraws_every_new_right_even_when_cancelled(world):
    care = await next_stage_ready(world)
    original, withdrawing, go_on = world.control.handover, asyncio.Event(), asyncio.Event()

    async def slow(number, reason):
        if reason != "state change rolled back":
            world.svc.revoke_approval("stage-3", world.op)  # the start is refused after this
        await original(number, reason)
        if reason == "state change rolled back":
            withdrawing.set()
            await go_on.wait()  # the receipt of the action already on its way

    world.control.handover = slow
    starting = asyncio.create_task(world.svc.start_stage("stage-2", world.op))
    await withdrawing.wait()
    for _ in range(2):  # an impatient caller
        starting.cancel()
        await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert len(world.control.granted(RightKind.CARE)) == 2  # stage 1's and the withdrawn one
    assert world.control.live(RightKind.STAGE) == [] and world.control.live(RightKind.CARE) == []
    world.control.handover = original
    await world.svc.restore_care()
    assert world.svc.stage("stage-1").care_right not in (None, care)


@pytest.mark.parametrize("state", LIVE)
async def test_a_start_is_refused_when_another_rounds_stage_went_live_meanwhile(world, state):
    """Both starts found the device free; a paused or recovering stage holds no stage right, so
    the control service alone would let the second one through."""
    await world.running()
    await end_stage(world)
    for stage_id in ("stage-a", "stage-b"):
        world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
        await world.approved(stage_id)

    async def first_one_starts():
        await start(world, "stage-a")
        await make_live(world, state, "stage-a")

    on_first_handover(world, first_one_starts)
    refused = await refused_start(world, "stage-b")

    assert refused.reason == "device_busy" and refused.params["other_stage_id"] == "stage-a"
    assert (world.state("stage-a"), world.state("stage-b")) == (state, "pending_review")
    assert world.round_state() == "stage_review"
    first = world.svc.stage("stage-a")
    held = {first.right_number, first.care_right, first.manual_right} - {None}
    kinds = (RightKind.STAGE, RightKind.CARE, RightKind.MANUAL)
    assert {number for kind in kinds for number in world.control.live(kind)} == held


async def test_two_starts_of_one_stage_at_once_both_get_the_running_stage(world):
    await next_stage_ready(world)
    seen = []

    async def other_request():
        seen.append(await world.svc.start_stage("stage-2", world.op))

    on_first_handover(world, other_request)
    mine = await world.svc.start_stage("stage-2", world.op)

    assert mine == seen[0] and mine.state.value == "running"
    assert world.control.live(RightKind.STAGE) == [mine.right_number]
    assert world.control.live(RightKind.CARE) == [mine.care_right]


# --- the round does not move past a live stage -------------------------------------------------


async def live_with_a_withdrawn_draft(world, state):
    """Stage 1 is live and the round waits for a choice, because draft stage 2 was withdrawn."""
    await world.design(TWO)
    await world.pending("stage-2")
    await world.running()
    await make_live(world, state)
    world.svc.revoke_approval("stage-2", world.op)


@pytest.mark.parametrize("state", LIVE)
@pytest.mark.parametrize("choice", ["redo", "next", "verify"])
async def test_a_choice_waits_for_the_live_stage(world, state, choice):
    await live_with_a_withdrawn_draft(world, state)

    with pytest.raises(Denied) as caught:
        await choose(world, choice)

    assert (caught.value.code, caught.value.reason) == ("state", "round_stage_live")
    live = {"round_id": world.round_id, "stage_id": "stage-1", "state": state}
    assert caught.value.params == live
    assert the_round(world).awaiting_choice == "stage-2"
    assert world.round_state() == "stage_running"
    assert world.svc.store.choices(world.round_id) == ()
    assert world.state() == state  # it is never stopped for the operator

    await world.svc.stop_stage("stage-1", world.op)
    expected = "data_verification" if choice == "verify" else "stage_review"
    assert (await choose(world, choice)).value == expected


@pytest.mark.parametrize("state", LIVE)
async def test_abort_does_not_wait_for_the_live_stage(world, state):
    await live_with_a_withdrawn_draft(world, state)

    assert (await choose(world, "abort")).value == "aborted"
    assert world.state() == "stopped"
    for kind in (RightKind.STAGE, RightKind.CARE, RightKind.MANUAL):
        assert world.control.live(kind) == []


async def nothing_held_after_abort(world):
    """The round is aborted, holds no valid right and leaves the device free for a new stage."""
    assert world.round_state() == "aborted"
    for kind in (RightKind.STAGE, RightKind.CARE, RightKind.MANUAL):
        assert world.control.live(kind) == []
    for stage in world.svc.store.stages_of_round(world.round_id):
        assert stage.state.value in ("ended", "stopped")
        assert stage.right_number is stage.care_right is stage.manual_right is None
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.running("stage-new")


async def test_abort_hands_back_the_rights_of_a_start_that_commits_meanwhile(world):
    await next_stage_ready(world)
    on_first_handover(world, lambda: start(world, "stage-2"))

    await world.svc.abort_round(world.round_id, world.op)

    assert world.state("stage-2") == "stopped"
    await nothing_held_after_abort(world)


async def test_abort_hands_back_the_right_of_a_resume_that_commits_meanwhile(world):
    await world.running()
    await world.svc.pause_stage("stage-1", world.op, "look")
    on_first_handover(world, lambda: world.svc.resume_stage("stage-1", world.op))

    await world.svc.abort_round(world.round_id, world.op)

    await nothing_held_after_abort(world)


async def test_abort_hands_each_right_back_once_however_often_the_stage_changes(world):
    await world.running()
    original, changes = world.control.handover, []

    async def busy(number, reason):
        await original(number, reason)
        if reason == "round aborted" and len(changes) < 3:  # requests that were on their way
            changes.append(number)
            await world.svc.pause_stage("stage-1", world.op, "look")
            await world.svc.resume_stage("stage-1", world.op)

    world.control.handover = busy
    await world.svc.abort_round(world.round_id, world.op)
    world.control.handover = original

    aborted = [number for number, reason in world.control.handovers if reason == "round aborted"]
    assert len(aborted) == len(set(aborted)) and len(changes) == 3
    await nothing_held_after_abort(world)


async def test_a_draft_leaving_recovery_does_not_move_the_round_of_a_live_stage(world):
    await world.design(TWO)
    await world.pending("stage-2")
    await world.pending()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()
    for stage_id in ("stage-1", "stage-2"):
        await world.svc.try_exit_recovery(stage_id)
    approve(world, "stage-1")
    await start(world, "stage-1")
    await world.svc.on_restart()

    await world.svc.try_exit_recovery("stage-2")

    assert world.state("stage-2") == "pending_review"
    assert world.round_state() == "stage_running"

    await world.svc.try_exit_recovery("stage-1")
    await world.svc.resume_stage("stage-1", world.op)
    await end_stage(world)
    assert the_round(world).stages_done == 1
    assert world.round_state() == "stage_review"


@pytest.mark.parametrize("order", [("stage-1", "stage-2"), ("stage-2", "stage-1")])
async def test_the_round_is_in_review_once_every_stage_is_back_in_review(world, order):
    await world.design(TWO)
    await world.pending("stage-2")
    await world.running()
    world.control.bump_recovery("restore")
    await world.svc.on_recovery_bump()

    for stage_id in order:
        await world.svc.try_exit_recovery(stage_id)

    assert world.state("stage-1") == world.state("stage-2") == "pending_review"
    assert world.round_state() == "stage_review"


MARKS = (
    ("mark_snapshot_frozen", RoundState.DATA_VERIFICATION, "analysis"),
    ("mark_report_published", RoundState.ANALYSIS, "delivered"),
)


def outcome_of(world, event_id):
    row = world.db.one("SELECT outcome FROM wf_events WHERE event_id = ?", (event_id,))
    return row["outcome"]


@pytest.mark.parametrize(("mark", "state", "_target"), MARKS)
@pytest.mark.parametrize("live", LIVE)
async def test_a_snapshot_or_report_does_not_move_the_round_of_a_live_stage(
    world, mark, state, _target, live
):
    await world.running()
    await make_live(world, live)
    set_round(world, state=state)

    assert getattr(world.svc, mark)(world.round_id, "result-1", "ev-mark") is state

    assert outcome_of(world, "ev-mark") == "dropped"
    row = the_round(world)
    assert row.state is state and row.snapshot_id is None and row.report_artifact_id is None
    assert world.state() == live  # no report ever stops a stage


@pytest.mark.parametrize(("mark", "state", "target"), MARKS)
async def test_a_draft_in_recovery_does_not_hold_the_round(world, mark, state, target):
    await world.pending()
    set_round(world, state=state)
    await world.svc.on_restart()
    assert world.state() == "recovery_check"

    assert getattr(world.svc, mark)(world.round_id, "result-1", "ev-mark").value == target
    assert outcome_of(world, "ev-mark") == "applied"


async def test_redo_is_refused_when_every_stage_is_done(world):
    await world.design(TWO)
    await world.pending()
    await world.svc.stop_stage("stage-1", world.op)
    set_round(world, stages_done=2)

    with pytest.raises(Denied) as caught:
        await choose(world, "redo")

    assert caught.value.reason == "no_next_stage"
    assert the_round(world).awaiting_choice == "stage-1"
    assert (await choose(world, "verify")).value == "data_verification"


# --- how many run sheets a round takes ---------------------------------------------------------


async def full(world, stage_id) -> Denied:
    """The refusal of a further run sheet, which saves nothing."""
    sheet, before = world.sheet(stage_id), the_round(world)
    with pytest.raises(Denied) as caught:
        world.svc.submit_run_sheet(world.round_id, sheet, world.op)
    assert (caught.value.code, caught.value.reason) == ("state", "round_stages_full")
    assert world.svc.store.find_stage(stage_id) is None
    assert world.svc.store.run_sheet_digest(sheet.id, sheet.version) is None
    assert the_round(world) == before
    return caught.value


@pytest.mark.parametrize("stages", [("vegetative",), TWO, THREE])
async def test_a_round_takes_one_run_sheet_for_each_stage(world, stages):
    await world.design(stages)
    filed = [f"stage-{number}" for number in range(1, len(stages) + 1)]
    for stage_id in filed:
        await world.pending(stage_id)

    refused = await full(world, "stage-9")

    assert refused.params == {"round_id": world.round_id, "stage_total": len(stages)}
    assert str(refused) == (
        f"round {world.round_id} already has a run sheet for every stage it has left"
        f" ({len(stages)} in the protocol); to change one, file a higher version for the same"
        f" stage id: {', '.join(filed)}"
    )
    await world.pending("stage-1", version=2)  # a new version takes no further place


async def test_a_stopped_stage_gives_its_place_back_on_redo(world):
    await world.running()
    await world.svc.stop_stage("stage-1", world.op)
    await choose(world, "redo")

    await world.pending("stage-1b")
    await full(world, "stage-1c")


async def test_a_skipped_stage_uses_its_place(world):
    await world.design(TWO)
    await world.running()
    await world.svc.stop_stage("stage-1", world.op)
    await choose(world, "next")

    await world.pending("stage-2")
    await full(world, "stage-3")


async def test_an_ended_stage_uses_its_place(world):
    await world.design(TWO)
    await world.running()
    await end_stage(world)

    await world.pending("stage-2")
    await full(world, "stage-3")


async def test_a_protocol_without_stages_counts_as_one(world, monkeypatch):
    await world.design()
    monkeypatch.setattr(world.svc.store, "stage_total", lambda _round: 0)

    await world.pending()
    assert (await full(world, "stage-2")).params["stage_total"] == 1


async def test_a_round_with_every_stage_done_says_so(world):
    await world.design(TWO)
    set_round(world, state=RoundState.STAGE_REVIEW, stages_done=2)

    refused = await full(world, "stage-3")

    assert str(refused).endswith("(2 in the protocol): every stage is done")


async def test_an_experiment_of_another_round_is_named_before_the_limit(world):
    await world.pending()
    first = world.round_id
    world.round_id = world.svc.create_round(world.project_id, "protocol-1", world.op)
    await world.pending("stage-2")
    sheet = world.sheet("stage-3", experiment_id="experiment-stage-1")

    with pytest.raises(Denied) as caught:
        world.svc.submit_run_sheet(world.round_id, sheet, world.op)

    assert caught.value.reason == "experiment_of_another_round"
    assert caught.value.params["round_id"] == first
