"""No write right of a round survives its abort, whatever request was on its way meanwhile.

An abort waits on the device for each right it hands back, and so does every request that ends in
a new right. Each test stops both at every one of those waits in turn (events, no sleeps), lets
them finish in each order, and then looks for a right of the round that is still valid.
"""

import asyncio
from collections.abc import Awaitable, Callable
from itertools import count
from typing import Any, NamedTuple

import pytest
from hand_support import make_hand_rig
from test_workflow_round_gates import next_stage_ready

from growbridge.archive.db import Database
from growbridge.archive.models import ActionState, Channel, RightKind, RuleAction
from growbridge.ports import Denied
from growbridge.ports import StageEventKind as Kind
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl, WritingFakeControl
from growbridge.sim.fixtures import DEVICE
from growbridge.workflow.idle import IdleCare
from growbridge.workflow.operator_pump_off import OperatorPumpOff

AWAITED = ("handover", "differences", "reconcile_unsettled")  # what the requests wait for
IDLE = (RuleAction(channel=Channel.LIGHT, level=0),)
LIMIT = 30  # seconds before a test that hangs fails

Request = Callable[[], Awaitable[Any]]


class Stop:
    """One request in its own task, stopped at its ``at``-th wait on the control port."""

    def __init__(self, at: int, then: Callable[[], None] | None = None):
        self.at = at
        self.then = then  # called at the stop instead of waiting there
        self.waits = 0
        self.reached = asyncio.Event()
        self.go = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def wait(self) -> None:
        self.waits += 1
        if self.waits != self.at:
            return
        self.reached.set()
        if self.then is None:
            await self.go.wait()
        else:
            self.then()


class Stops:
    """Wraps the control port: a stopped request waits before its call reaches the device, or
    (``sent``) after it, when a hand-over has revoked its right and waits for the last action."""

    def __init__(self, control: FakeControl, sent: bool):
        self.stops: list[Stop] = []
        for name in AWAITED:
            setattr(control, name, self._wrapped(getattr(control, name), sent))

    def _wrapped(self, call: Callable[..., Awaitable[Any]], sent: bool):
        async def stepped(*args, **kwargs):
            task = asyncio.current_task()
            stop = next((stop for stop in self.stops if stop.task is task), None)
            if stop is not None and not sent:
                await stop.wait()
            result = await call(*args, **kwargs)
            if stop is not None and sent:
                await stop.wait()
            return result

        return stepped

    async def run(self, request: Request, at: int, then: Callable[[], None] | None = None) -> Stop:
        """Start the request; returns once it is stopped, or over when it waits less often."""
        stop = Stop(at, then)
        self.stops.append(stop)
        stop.task = asyncio.ensure_future(request())
        reached = asyncio.ensure_future(stop.reached.wait())
        await asyncio.wait({stop.task, reached}, return_when=asyncio.FIRST_COMPLETED)
        reached.cancel()
        return stop


# --- the requests that end in a new right ------------------------------------------------------


async def paused(world):
    await world.running()
    await world.svc.pause_stage("stage-1", world.op, "look")


async def paused_by_an_outage(world):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)


async def paused_with_new_capabilities(world):
    await paused(world)
    world.control.capability_version = "caps-2"


async def taken_over(world):
    await world.running()
    await world.svc.takeover("stage-1", world.op)


async def taken_over_with_new_capabilities(world):
    await taken_over(world)
    world.control.capability_version = "caps-2"


async def recovering(world):
    """A restart found the stage running; the old writes are confirmed gone only now."""
    await world.running()
    await restarted(world)


async def recovering_by_hand(world):
    await taken_over(world)
    await restarted(world)


async def restarted(world):
    world.control.stopped = False
    world.control.revoked.update(world.control.rights)
    await world.svc.on_restart()
    world.control.stopped = True


async def care_again(world):
    """What a start of the next stage does that fails after its hand-over, and the next tick."""
    care = world.svc.store.stage("stage-1").care_right
    if care is not None:
        await world.control.handover(care, "next stage starts")
        world.svc.store.drop_care("stage-1", care)
    await world.svc.restore_care()


class Case(NamedTuple):
    prepare: Callable[[Any], Awaitable[Any]]
    request: Callable[[Any], Awaitable[Any]]
    during: bool = True  # it can be granted a right while an abort waits


CASES = {
    "start": Case(next_stage_ready, lambda w: w.svc.start_stage("stage-2", w.op)),
    "care restored": Case(next_stage_ready, care_again),
    "resume": Case(paused, lambda w: w.svc.resume_stage("stage-1", w.op)),
    "automatic resume": Case(  # refused while an abort waits
        paused_by_an_outage, lambda w: w.svc.auto_resume_stage("stage-1", 300.0), during=False
    ),
    "renewed resume": Case(
        paused_with_new_capabilities,
        lambda w: w.svc.resume_stage("stage-1", w.op, renew_approval=True),
    ),
    "takeover": Case(lambda w: w.running(), lambda w: w.svc.takeover("stage-1", w.op)),
    "takeover of a paused stage": Case(paused, lambda w: w.svc.takeover("stage-1", w.op)),
    "hand back": Case(taken_over, lambda w: w.svc.handback("stage-1", w.op, False)),
    "renewed hand back": Case(
        taken_over_with_new_capabilities,
        lambda w: w.svc.handback("stage-1", w.op, False, renew_approval=True),
    ),
    "run sheet switch": Case(
        lambda w: w.running(),
        lambda w: w.svc.switch_run_sheet("stage-1", w.sheet(version=2), w.op),
    ),
    # nothing is held in these two, so the abort does not wait: only the request does
    "recovery": Case(recovering, lambda w: w.svc.try_exit_recovery("stage-1"), during=False),
    "recovery by hand": Case(
        recovering_by_hand, lambda w: w.svc.try_exit_recovery("stage-1"), during=False
    ),
}


# --- what must hold afterwards -----------------------------------------------------------------


def valid_rights(world) -> list[tuple[int, RightKind]]:
    """Every right still valid that names a stage."""
    numbers = (n for n, right in world.control.rights.items() if right.stage_id is not None)
    return [(n, world.control.rights[n].kind) for n in numbers if world.control.right(n)]


async def nothing_may_write(world):
    """The round is over: no valid right, stages that say so, and no way back to either."""
    assert world.round_state() == "aborted"
    assert valid_rights(world) == []
    for stage in world.svc.store.stages_of_round(world.round_id):
        assert stage.state.value in ("ended", "stopped")
        assert stage.right_number is stage.manual_right is stage.care_right is None
    granted = len(world.control.grants)

    await world.svc.restore_care()  # the next tick
    for stage in world.svc.store.stages_of_round(world.round_id):
        name = stage.stage_id
        for request in (
            lambda name=name: world.svc.start_stage(name, world.op),
            lambda name=name: world.svc.resume_stage(name, world.op),
            lambda name=name: world.svc.auto_resume_stage(name, 300.0),
            lambda name=name: world.svc.takeover(name, world.op),
            lambda name=name: world.svc.handback(name, world.op, False),
        ):
            with pytest.raises(Denied):
                await request()
        await world.svc.try_exit_recovery(name)

    assert len(world.control.grants) == granted  # neither for a stage nor for idle care
    assert world.svc.active_stage() is None and world.svc.idle_runtime() is None


class Rig:
    """Fresh worlds, one for each order of events, all closed at the end."""

    def __init__(self, world_class, folder):
        self.world_class, self.folder = world_class, folder
        self.databases: list[Database] = []

    async def new(self, prepare: Callable[[Any], Awaitable[Any]], sent: bool):
        db = Database(self.folder / f"abort-{len(self.databases)}.db")
        self.databases.append(db)
        clock = FakeClock()
        world = self.world_class(db, clock, FakeControl(clock))
        world.svc.idle_care = IdleCare(world.svc.store, world.control, DEVICE, IDLE)
        await prepare(world)
        return world, Stops(world.control, sent)


@pytest.fixture
def rig(world, tmp_path):
    made = Rig(type(world), tmp_path)
    yield made
    for db in made.databases:
        db.close()


def abort_of(world) -> Request:
    return lambda: world.svc.abort_round(world.round_id, world.op)


async def finish(world, request: Stop, abort: Stop) -> None:
    """Both are over: the abort went through; the request did too, or was refused."""
    assert (await abort.task).value == "aborted"
    try:
        await request.task
    except Denied as refused:
        assert refused.code == "state"
    await nothing_may_write(world)


every_request = pytest.mark.parametrize("name", CASES)
both_sides = pytest.mark.parametrize("sent", [False, True], ids=["unsent", "sent"])


@every_request
@both_sides
async def test_a_request_that_ends_while_the_abort_waits_leaves_no_right(rig, name, sent):
    """It begins before the abort, at each of its own waits, or only once the abort waits."""
    case, late_grants, begun, more = CASES[name], 0, 0, True
    async with asyncio.timeout(LIMIT):
        while more:
            for at in count(1):
                world, stops = await rig.new(case.prepare, sent)
                request = None
                if begun:
                    request = await stops.run(lambda w=world: case.request(w), begun)
                    more = not request.task.done()
                abort = await stops.run(abort_of(world), at)
                waits, before = not abort.task.done(), len(world.control.grants)
                if request is None:
                    request = await stops.run(lambda w=world: case.request(w), 0)
                request.go.set()
                await asyncio.wait({request.task})
                late_grants += waits and len(world.control.grants) > before
                abort.go.set()
                await finish(world, request, abort)
                if not waits:
                    break
            begun += 1
    assert bool(late_grants) is case.during  # the race this file is about did take place


@every_request
@both_sides
async def test_a_request_that_goes_on_after_the_abort_leaves_no_right(rig, name, sent):
    case = CASES[name]
    async with asyncio.timeout(LIMIT):
        for begun in count(1):
            world, stops = await rig.new(case.prepare, sent)
            request = await stops.run(lambda w=world: case.request(w), begun)
            if request.task.done():
                break
            abort = await stops.run(abort_of(world), 0)
            request.go.set()
            await finish(world, request, abort)


@every_request
async def test_a_request_let_go_as_a_hand_over_returns_leaves_no_right(rig, name):
    """It goes on one loop turn after a hand-over of the abort: after the last one, any wait
    between the abort's last look and its save would let the request in."""
    case, more = CASES[name], True
    async with asyncio.timeout(LIMIT):
        for begun in count(1):
            for at in count(1):
                world, stops = await rig.new(case.prepare, True)
                request = await stops.run(lambda w=world: case.request(w), begun)
                more = not request.task.done()
                abort = await stops.run(abort_of(world), at, request.go.set)
                await asyncio.wait({abort.task})
                request.go.set()
                await finish(world, request, abort)
                if not abort.reached.is_set():
                    break
            if not more:
                break


# --- idle care and hand control are not the round's --------------------------------------------


async def test_idle_care_comes_back_when_the_first_start_loses_to_the_abort(rig):
    """The stage never started, so the greenhouse is idle again, at its idle levels."""
    world, stops = await rig.new(lambda w: w.approved(), True)
    await world.svc.restore_care()
    before = world.svc.idle_runtime().right
    async with asyncio.timeout(LIMIT):
        start = await stops.run(lambda: world.svc.start_stage("stage-1", world.op), 1)
        await world.svc.abort_round(world.round_id, world.op)
        await world.svc.restore_care()  # a tick while the start still waits
        assert world.svc.idle_runtime() is None
        start.go.set()
        with pytest.raises(Denied):
            await start.task

    assert valid_rights(world) == []
    await world.svc.restore_care()
    idle = world.svc.idle_runtime()
    assert idle.right != before and idle.levels == IDLE
    assert world.control.live(RightKind.CARE) == [idle.right]


@pytest.mark.parametrize("wait", [0, 1], ids=["open", "being taken"])
async def test_an_abort_leaves_a_hand_session_and_its_pump_off_alone(db, clock, world, wait):
    by_hand = type(world)(db, clock, WritingFakeControl(clock))
    hand_rig = make_hand_rig(by_hand)
    alice = hand_rig.people.alice
    hand_rig.people.pending()
    hand_rig.idle.restore()
    stops = Stops(by_hand.control, True)
    async with asyncio.timeout(LIMIT):
        taking = await stops.run(lambda: hand_rig.hand.take("gh-01", alice), wait)
        assert taking.task.done() is (wait == 0)  # 1: the idle right is on its way back
        await by_hand.svc.abort_round(by_hand.round_id, alice)
        taking.go.set()
        session = await taking.task

    assert by_hand.round_state() == "aborted"
    assert by_hand.control.live(RightKind.HAND) == [session.right_number]
    store, access = by_hand.svc.store, hand_rig.people.access
    off = OperatorPumpOff(by_hand.control, store, clock, DEVICE, access, hand_rig.hand)
    done = await off.press_in("gh-01", "off-1", alice)
    assert done.state is ActionState.CONFIRMED and done.trigger == f"hand:{session.session_id}"
    # The pump-off needs no right, so another write shows that the session's own still works.
    light = await hand_rig.hand.set_level("gh-01", Channel.LIGHT, 40, "light-1", "", alice)
    assert light.state is ActionState.CONFIRMED and light.right_number == session.right_number
    assert by_hand.control.live(RightKind.HAND) == [session.right_number]
