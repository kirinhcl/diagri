"""A person's pause of a stage the system already paused, and an order the system's pause overtook.

A pause an outage, stale readings or a restart caused ends by itself. Once a person asks for a
pause it must not: the stage waits for a person, across restarts too. The same over the real
runtime is in ``tests/e2e/test_e2e_person_pause.py``.
"""

import asyncio

import pytest

from growbridge.archive.models import Channel, RightKind
from growbridge.ports import Denied, Difference, PumpOffClearance
from growbridge.ports import StageEventKind as Kind
from growbridge.workbench.api import resumes_by_itself
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import RoundState

LIMIT = 30  # seconds before a test that hangs fails
STAGE = "stage-1"
DIFF = Difference(channel=Channel.LIGHT, field="level", expected=60, actual=0)
ENDS_IN = {"pause": "paused", "stop": "stopped", "takeover": "manual"}


def order(world, name: str):
    if name == "pause":
        return world.svc.pause_stage(STAGE, world.op, "look at the roots")
    if name == "stop":
        return world.svc.stop_stage(STAGE, world.op)
    if name == "takeover":
        return world.svc.takeover(STAGE, world.op)
    return world.svc.abort_round(world.round_id, world.op)


async def pause(world) -> None:
    assert (await order(world, "pause")).state.value == "paused"


def moves(world) -> list[tuple]:
    return [(row["event"], row["from"], row["to"]) for row in world.svc.history(STAGE)]


def held_rows(world) -> list[dict]:
    rows = world.svc.history(STAGE)
    return [r for r in rows if (r["event"], r["from"], r["to"]) == ("pause", "paused", "paused")]


def noted(world) -> list[str]:
    return [row["order_name"] for row in world.db.query("SELECT order_name FROM so_orders")]


async def restarted(world) -> None:
    """The next process on the same database: nothing it holds in memory is left."""
    world.control.revoked.update(world.control.rights)
    world.svc = WorkflowService(world.db, world.clock, world.control, check_treatments=False)
    await world.svc.on_restart()
    await world.svc.try_exit_recovery(STAGE)
    assert world.state() == "paused"


async def assert_waits_for_a_person(world) -> None:
    assert world.svc.auto_resume_reason_for(STAGE) is None
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage(STAGE, 300.0)
    assert caught.value.reason == "not_auto_resumable"
    assert world.state() == "paused"


# --- pauses that may end by themselves ----------------------------------------------------------


async def by_an_outage(world):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)


async def by_stale_readings(world):
    await world.running()
    await world.report(Kind.READINGS_STALE)


async def by_a_restart(world):
    await world.running()
    await restarted(world)


def pump_evidence(world, edge: bool) -> None:
    now = world.clock.now()
    world.control.clearance = PumpOffClearance(
        pump_off_request_id="pumpoff_1",
        pump_off_at=now,
        run_request_id="run-1",
        edge_received_at=now if edge else None,
        edge_off_at=now - 3 if edge else None,
    )


async def waiting_for_the_pump_off_report(world):
    await world.running()
    world.clock.advance(5)
    await world.report(Kind.PUMP_OFF_UNCONFIRMED)
    world.clock.advance(5)
    pump_evidence(world, edge=False)
    await world.svc.try_exit_recovery(STAGE)
    assert world.state() == "paused" and world.svc.awaits_pump_off_evidence(STAGE)


ENDING = [by_an_outage, by_stale_readings, by_a_restart, waiting_for_the_pump_off_report]
ending = pytest.mark.parametrize("paused", ENDING, ids=lambda f: f.__name__)


@ending
async def test_a_persons_pause_keeps_the_stage_paused(world, paused):
    await paused(world)
    before = world.svc.store.stage(STAGE)
    world.clock.advance(60)

    await pause(world)

    (row,) = held_rows(world)
    assert row["detail"] == {"by": "op-1", "reason": "look at the roots"}
    if paused is waiting_for_the_pump_off_report:
        pump_evidence(world, edge=True)  # the edge's report comes after all
    await assert_waits_for_a_person(world)
    after = world.svc.store.stage(STAGE)
    assert (after.paused_at, after.state_at) == (before.paused_at, before.state_at)
    assert after.care_right == before.care_right and world.control.right(after.care_right)
    assert noted(world) == []  # done at once: nothing to note


@ending
async def test_and_across_restarts(world, paused):
    await paused(world)
    await pause(world)

    for _ in range(2):
        await restarted(world)
        await assert_waits_for_a_person(world)


async def test_pressing_again_adds_nothing(world):
    await by_an_outage(world)
    for _ in range(3):
        await pause(world)
    assert len(held_rows(world)) == 1

    await restarted(world)
    await pause(world)
    assert len(held_rows(world)) == 1


# --- pauses that wait for a person anyway -------------------------------------------------------


async def by_a_person(world):
    await world.running()
    await pause(world)


async def by_an_alert(world):
    await world.running()
    await world.report(Kind.ALERT_PAUSE)


async def by_a_lost_right(world):
    await world.running()
    stage = world.svc.store.stage(STAGE)
    world.control.revoked.add(stage.right_number)
    await world.svc.give_up_lost_rights(stage, {stage.right_number})


async def past_its_longest_wait(world):
    await by_an_outage(world)
    await world.report(Kind.MAX_WAIT_EXPIRED)


@pytest.mark.parametrize(
    "paused",
    [by_a_person, by_an_alert, by_a_lost_right, past_its_longest_wait],
    ids=lambda f: f.__name__,
)
async def test_a_pause_that_waits_for_a_person_gets_no_row(world, paused):
    await paused(world)
    before = moves(world)

    await pause(world)

    assert moves(world) == before
    (waiting,) = world.svc.waiting_stages()
    assert waiting["held"] is False
    await assert_waits_for_a_person(world)


async def test_a_model_still_cannot_pause(world):
    await by_an_outage(world)
    with pytest.raises(Denied):
        await world.svc.pause_stage(STAGE, world.actor("model"), "look")
    assert held_rows(world) == []


# --- what the alerts are told -------------------------------------------------------------------


async def test_a_waiting_stage_says_whether_a_person_keeps_it_paused(world):
    await by_an_outage(world)
    (waiting,) = world.svc.waiting_stages()
    assert (waiting["event"], waiting["held"]) == ("disconnect_affects", False)

    await pause(world)
    (waiting,) = world.svc.waiting_stages()
    assert (waiting["event"], waiting["held"]) == ("disconnect_affects", True)

    await restarted(world)  # as after a plain pause: somebody has to look again
    (waiting,) = world.svc.waiting_stages()
    assert (waiting["event"], waiting["held"]) == ("recovery_exit", False)


# --- a pause that something else keeps from ending ------------------------------------------------


async def a_dropped_alert(world):
    await world.report(Kind.ALERT_PAUSE)  # the stage is paused: recorded, not applied


async def an_order_left_open(world):
    """A takeover of the paused stage was cut off; the next process finds its note."""
    _, task = await held(world, order(world, "takeover"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await restarted(world)


async def a_finished_round(world):
    world.svc.store.update_round(world.round_id, state=RoundState.DELIVERED)


BLOCKS = [a_dropped_alert, an_order_left_open, a_finished_round]
blocked = pytest.mark.parametrize("block", BLOCKS, ids=lambda f: f.__name__)


@ending
async def test_the_page_says_that_such_a_pause_may_end_by_itself(world, paused):
    await paused(world)
    assert resumes_by_itself(world.svc, world.svc.stage(STAGE)) is True
    await pause(world)
    assert resumes_by_itself(world.svc, world.svc.stage(STAGE)) is False


@blocked
@ending
async def test_the_page_never_says_so_while_something_else_blocks_it(world, paused, block):
    await paused(world)
    await block(world)
    assert resumes_by_itself(world.svc, world.svc.stage(STAGE)) is False

    pump_evidence(world, edge=True)  # the edge's report changes nothing about that
    assert world.svc.auto_resume_reason_for(STAGE) is None
    assert resumes_by_itself(world.svc, world.svc.stage(STAGE)) is False


async def test_the_unknown_result_of_the_run_itself_does_not_block_it(world):
    await world.running()
    await world.report(Kind.PUMP_OFF_UNCONFIRMED)
    await world.report(Kind.RESULT_UNKNOWN)  # dropped in the recovery, settled before its exit
    world.clock.advance(5)
    pump_evidence(world, edge=False)
    await world.svc.try_exit_recovery(STAGE)
    world.clock.advance(5)
    assert resumes_by_itself(world.svc, world.svc.stage(STAGE)) is True

    await world.report(Kind.RESULT_UNKNOWN)  # a later one is for a person
    assert resumes_by_itself(world.svc, world.svc.stage(STAGE)) is False


@blocked
async def test_a_press_does_not_hide_a_stage_that_waited_for_a_person_anyway(world, block):
    await by_an_outage(world)
    await block(world)

    await pause(world)

    assert len(held_rows(world)) == 1  # stored all the same: a restart must find it
    (waiting,) = world.svc.waiting_stages()
    assert waiting["held"] is False
    await assert_waits_for_a_person(world)


async def test_an_alert_that_comes_after_the_press_is_not_hidden_either(world):
    await by_an_outage(world)
    await pause(world)
    await a_dropped_alert(world)
    (waiting,) = world.svc.waiting_stages()
    assert waiting["held"] is False


async def test_a_kept_stage_stays_out_of_the_alerts_past_its_longest_wait(world):
    await by_an_outage(world)
    await pause(world)
    await world.report(Kind.MAX_WAIT_EXPIRED)
    (waiting,) = world.svc.waiting_stages()
    assert waiting["held"] is True


# --- what ends it -------------------------------------------------------------------------------


@pytest.mark.parametrize("restart", [False, True])
async def test_a_person_resumes_it_and_the_next_outage_is_the_systems_again(world, restart):
    await by_an_outage(world)
    await pause(world)
    if restart:
        await restarted(world)
    world.control.diffs = (DIFF,)

    await world.svc.resume_stage(STAGE, world.op)

    assert world.state() == "running"
    kinds = [row["kind"] for row in world.svc.interventions(f"experiment-{STAGE}")]
    assert kinds == ["realigned"]  # the outage changed it, not the person
    world.control.diffs = ()
    await world.report(Kind.DISCONNECT_AFFECTS)
    assert world.svc.auto_resume_reason_for(STAGE) == "disconnect_affects"
    await world.svc.auto_resume_stage(STAGE, 300.0)
    assert world.state() == "running"


@pytest.mark.parametrize(
    ("name", "state"), [("takeover", "manual"), ("stop", "stopped"), ("abort", "stopped")]
)
async def test_the_other_orders_work_on_it(world, name, state):
    await by_an_outage(world)
    await pause(world)
    await order(world, name)
    assert world.state() == state


@pytest.mark.parametrize(("on_expiry", "state"), [("stop", "stopped"), ("stay_paused", "paused")])
async def test_its_longest_wait_still_ends_as_the_run_sheet_says(world, on_expiry, state):
    await world.running(on_expiry=on_expiry)
    await world.report(Kind.DISCONNECT_AFFECTS)
    await pause(world)
    await world.report(Kind.MAX_WAIT_EXPIRED)
    assert world.state() == state


# --- two at once --------------------------------------------------------------------------------


class Held:
    """The first ``skip`` calls of the control port go through, the next one waits here, and
    those after it go through again."""

    def __init__(self, world, name: str, skip: int = 0):
        self.control, self.name, self.work = world.control, name, getattr(world.control, name)
        self.skip = skip
        self.reached, self.go = asyncio.Event(), asyncio.Event()
        setattr(self.control, name, self)

    async def __call__(self, *args):
        if self.skip:
            self.skip -= 1
            return await self.work(*args)
        setattr(self.control, self.name, self.work)
        self.reached.set()
        await self.go.wait()
        return await self.work(*args)


async def held(world, call, name: str = "handover", skip: int = 0):
    """Start the request and return once it waits for the device."""
    gate = Held(world, name, skip)
    task = asyncio.ensure_future(call)
    async with asyncio.timeout(LIMIT):
        await gate.reached.wait()
    return gate, task


async def finished(gate, task):
    gate.go.set()
    async with asyncio.timeout(LIMIT):
        return await task


@pytest.mark.parametrize("who", ["system", "person"])
async def test_a_pause_wins_over_a_resume_that_is_reading_the_device(world, who):
    await by_an_outage(world)
    if who == "system":
        resume = world.svc.auto_resume_stage(STAGE, 300.0)
    else:
        resume = world.svc.resume_stage(STAGE, world.op)
    gate, task = await held(world, resume, "differences")

    await pause(world)

    with pytest.raises(Denied) as caught:
        await finished(gate, task)
    assert caught.value.code == "state"
    assert len(held_rows(world)) == 1
    await assert_waits_for_a_person(world)


@pytest.mark.parametrize("kind", [Kind.DISCONNECT_AFFECTS, Kind.READINGS_STALE])
@pytest.mark.parametrize("name", ENDS_IN)
async def test_an_order_an_outage_overtook_is_carried_out(world, name, kind):
    await world.running()
    gate, task = await held(world, order(world, name))
    await world.report(kind)
    assert world.state() == "paused"

    assert (await finished(gate, task)).state.value == ENDS_IN[name]

    assert world.state() == ENDS_IN[name]
    assert noted(world) == ([] if name == "pause" else [name])  # each attempt settles its own
    if name == "pause":
        assert len(held_rows(world)) == 1
        await assert_waits_for_a_person(world)


async def test_a_takeover_overtaken_between_its_two_rights_leaves_no_dead_one(world):
    await world.running()
    gate, task = await held(world, order(world, "takeover"), skip=1)  # at the care right
    await world.report(Kind.DISCONNECT_AFFECTS)

    await finished(gate, task)

    row = world.svc.store.stage(STAGE)
    assert row.state.value == "manual" and row.right_number is None and row.care_right is None
    assert world.control.live(RightKind.CARE) == [] == world.control.live(RightKind.STAGE)
    assert world.control.live(RightKind.MANUAL) == [row.manual_right]


async def test_a_pause_an_alert_overtook_is_answered_and_adds_nothing(world):
    await world.running()
    gate, task = await held(world, order(world, "pause"))
    await world.report(Kind.ALERT_PAUSE)

    assert (await finished(gate, task)).state.value == "paused"

    assert held_rows(world) == [] and moves(world)[-1][0] == "alert_pause"
    await assert_waits_for_a_person(world)


@pytest.mark.parametrize("name", ["stop", "takeover"])
async def test_an_order_another_persons_pause_overtook_is_still_refused(world, name):
    await world.running()
    gate, task = await held(world, order(world, name))
    await pause(world)

    with pytest.raises(Denied) as caught:
        await finished(gate, task)

    assert caught.value.reason == "stage_changed_concurrently"
    assert world.state() == "paused" and moves(world)[-1][0] == "pause"


async def test_an_order_overtaken_by_the_end_of_the_stage_is_refused(world):
    await world.running()
    gate, task = await held(world, order(world, "pause"))
    await order(world, "stop")

    with pytest.raises(Denied) as caught:
        await finished(gate, task)

    assert caught.value.reason == "stage_changed_concurrently"
    assert world.state() == "stopped"


async def test_a_pause_a_kill_cut_off_holds_and_may_be_given_again(world):
    await world.running()
    _, task = await held(world, order(world, "pause"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await restarted(world)
    assert moves(world)[-1][0] == "recovery_exit" and noted(world) == ["pause"]
    await assert_waits_for_a_person(world)  # nothing has to be pressed again

    await pause(world)

    assert len(held_rows(world)) == 1
    assert world.svc.orders.unfinished(STAGE, world.svc.history(STAGE)) is None
    await assert_waits_for_a_person(world)


async def test_an_overtaken_order_that_is_cancelled_is_not_given_again(world):
    await world.running()
    gate, task = await held(world, order(world, "stop"))
    await world.report(Kind.DISCONNECT_AFFECTS)
    task.cancel()
    gate.go.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert world.state() == "paused" and noted(world) == ["stop"]
    await assert_waits_for_a_person(world)
