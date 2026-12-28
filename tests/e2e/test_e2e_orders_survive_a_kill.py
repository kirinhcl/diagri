"""A pause, stop, takeover or abort whose process dies while it waits for the device.

The real runtime over the simulated device. The kill is a copy of the data directory made while the
order waits: the next process starts from that copy, on the device as it is then, and time passes
the point where the stage could resume by itself and 22:00, when its run sheet switches the light.
"""

import asyncio
import copy
import shutil

import pytest
import pytest_asyncio
from e2e_support import STAGE, World, local

from growbridge.archive.models import CareRule, Channel, TimedAction
from growbridge.config import Settings
from growbridge.ports import Denied, StageEvent, StageEventKind
from growbridge.runtime_auto import before_bridge_closes
from growbridge.sim.clock import FakeClock
from growbridge.workflow.states import StageState

S = StageState
LIMIT = 30.0  # real seconds before a test that hangs fails
FAN_CARE = TimedAction(id="care-fan-day", channel=Channel.FAN, at="06:00", level=1)
CARE = CareRule(id="care-fan", channel=Channel.FAN, schedule=(FAN_CARE,))


class Waiting:
    """The calls of ``owner.name`` wait here before they do their work."""

    def __init__(self, owner, name: str):
        self.reached = asyncio.Event()
        setattr(owner, name, self)

    async def __call__(self, *_args):
        self.reached.set()
        await asyncio.Event().wait()


class LastActionOnItsWay:
    """Hand-overs revoke their right and then wait here for a receipt that never comes."""

    def __init__(self, runtime):
        self.reached = asyncio.Event()
        runtime.control.gate.acquire = lambda _priority: self

    async def __aenter__(self) -> None:
        self.reached.set()
        await asyncio.Event().wait()

    async def __aexit__(self, *_error) -> None:
        return None


@pytest_asyncio.fixture
async def worlds(tmp_path):
    """``worlds()`` is a new installation; ``worlds(old)`` the next process after a kill of it."""
    made: list[World] = []

    def new(killed: World | None = None) -> World:
        folder = tmp_path / f"installation-{len(made)}"
        if killed is not None:
            shutil.copytree(killed.settings.data_dir, folder / "data")
        settings = Settings(
            device="SIMULATED",
            token="x" * 32,
            data_dir=folder / "data",
            controls_enabled=True,
            auto_research=True,
            idle={Channel.FAN: 1},
        )
        clock = FakeClock(now=local("21:50") if killed is None else killed.clock.now())
        world = World(settings, clock)
        if killed is not None:
            world.sim.config = copy.deepcopy(killed.sim.config)
        made.append(world)
        return world

    yield new
    for world in reversed(made):
        await world.shutdown()


async def beats(world, runtime, times: int, seconds: float = 1.0) -> None:
    for _ in range(times):
        await world.beat(runtime, seconds)


def light_writes(world) -> list[dict]:
    sent = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    return [params["light"] for params in sent if "light" in params]


def stage(runtime):
    return runtime.workflow.store.stage(STAGE)


def noted(runtime) -> list[str]:
    db = runtime.workflow.db
    return [row["order_name"] for row in db.query("SELECT order_name FROM so_orders ORDER BY id")]


def last_exit(runtime) -> dict:
    rows = [r for r in runtime.workflow.history(STAGE) if r["event"] == "recovery_exit"]
    return rows[-1]["detail"]


def waiting_alerts(runtime) -> list:
    return [alert for alert in runtime.book.open() if alert.kind == "stage_waiting"]


# --- the state the stage is in when the order comes ---------------------------------------------


async def running(worlds):
    world = worlds()
    runtime = await world.boot(channels={})
    await world.approved_stage(runtime, duration_seconds=2 * 86400, care_rules=(CARE,))
    await beats(world, runtime, 2)
    assert stage(runtime).state is S.RUNNING and light_writes(world)
    return world, runtime


async def paused_by_an_outage(worlds):
    world, runtime = await running(worlds)
    await disconnected(world, runtime, "outage-0001")
    return world, runtime


async def disconnected(world, runtime, event_id: str) -> None:
    kind = StageEventKind.DISCONNECT_AFFECTS
    at = world.clock.now()
    await runtime.workflow.report(StageEvent(event_id=event_id, kind=kind, stage_id=STAGE, at=at))
    assert stage(runtime).state is S.PAUSED


async def recovering(worlds):
    """A restart found the stage running; its recovery check is still open, since the device's
    state could not be read yet. Care is back."""
    first, _ = await running(worlds)
    world = worlds(first)
    runtime = await world.boot(channels={})
    differences = runtime.control.differences

    async def unreadable(_expected):
        raise Denied("device_state_unknown", "no answer")

    runtime.control.differences = unreadable
    await world.beat(runtime)
    runtime.control.differences = differences
    assert stage(runtime).state is S.RECOVERY_CHECK and stage(runtime).care_right is not None
    return world, runtime


async def paused_by_a_restart(worlds):
    world, runtime = await recovering(worlds)
    await world.beat(runtime)
    assert stage(runtime).state is S.PAUSED
    return world, runtime


async def manual(worlds):
    world, runtime = await running(worlds)
    await runtime.workflow.takeover(STAGE, world.operator)
    return world, runtime


# --- the orders and the kill --------------------------------------------------------------------


def given(world, runtime, order: str):
    flow, operator = runtime.workflow, world.operator
    if order == "pause":
        return flow.pause_stage(STAGE, operator, "look")
    if order == "stop":
        return flow.stop_stage(STAGE, operator)
    if order == "takeover":
        return flow.takeover(STAGE, operator)
    return flow.abort_round(stage(runtime).round_id, operator)


async def killed_while_waiting(worlds, world, runtime, order: str, wait):
    """The next installation: what the disk held while ``order`` waited. The old process then ends
    without having saved the order; nothing it does reaches the copy."""
    task = asyncio.ensure_future(given(world, runtime, order))
    async with asyncio.timeout(LIMIT):
        await wait.reached.wait()
    assert not task.done()
    after = worlds(world)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return after


async def past_every_resume(world):
    runtime = await world.boot(channels={})
    await beats(world, runtime, 15, 60.0)  # past the stable window and 22:00
    return runtime


RESUMED = [  # each came back by itself before the orders were noted
    (running, "pause"),
    (running, "stop"),
    (running, "takeover"),
    (running, "abort"),
    (paused_by_an_outage, "takeover"),
    (paused_by_an_outage, "abort"),
    (paused_by_a_restart, "takeover"),
    (paused_by_a_restart, "abort"),
    (recovering, "abort"),
]
CASES = [pytest.param(*case, id=f"{case[0].__name__}-{case[1]}") for case in RESUMED]


def assert_waits_for_a_person(world, runtime, order: str) -> None:
    assert stage(runtime).state is S.PAUSED
    assert light_writes(world) == []
    assert last_exit(runtime)["unfinished_order"] == order
    (alert,) = waiting_alerts(runtime)
    assert alert.params["detail"]["unfinished_order"] == order


@pytest.mark.parametrize(("prepare", "order"), CASES)
async def test_a_stage_does_not_go_on_after_a_kill_during_the_order(worlds, prepare, order):
    world, runtime = await prepare(worlds)
    wait = LastActionOnItsWay(runtime)
    after = await killed_while_waiting(worlds, world, runtime, order, wait)

    again = await past_every_resume(after)

    assert_waits_for_a_person(after, again, order)


async def test_nor_after_a_kill_while_a_takeover_reads_the_device(worlds):
    world, runtime = await running(worlds)
    wait = Waiting(runtime.control, "reconcile_unsettled")
    after = await killed_while_waiting(worlds, world, runtime, "takeover", wait)

    again = await past_every_resume(after)

    assert_waits_for_a_person(after, again, "takeover")


@pytest.mark.parametrize("order", ["stop", "abort"])
async def test_a_manual_stage_stays_with_its_operator(worlds, order):
    world, runtime = await manual(worlds)
    wait = LastActionOnItsWay(runtime)
    after = await killed_while_waiting(worlds, world, runtime, order, wait)

    again = await past_every_resume(after)

    row = stage(again)
    assert row.state is S.MANUAL and row.manual_operator == world.operator.id
    assert light_writes(after) == []
    assert last_exit(again)["unfinished_order"] == order


async def test_a_kill_with_no_order_under_way_still_resumes_by_itself(worlds):
    world, _ = await running(worlds)
    after = worlds(world)

    again = await past_every_resume(after)

    assert stage(again).state is S.RUNNING
    assert waiting_alerts(again) == []


# --- the receipt never comes and the loop ends --------------------------------------------------


@pytest.mark.parametrize("order", ["pause", "stop", "takeover"])
async def test_an_order_the_end_of_the_loop_cuts_off_is_not_forgotten(worlds, order):
    """Through the real route: a stop cancels the request, the order goes on without it, and the
    end of the event loop cancels the order."""
    world, runtime = await running(worlds)
    wait = LastActionOnItsWay(runtime)
    path = f"/wb/stages/{{stage_id}}/{order}"
    route = next(r.endpoint for r in runtime.workbench().routes if r.path == path)
    others = asyncio.all_tasks()
    request = asyncio.ensure_future(route(stage_id=STAGE, actor=world.operator))
    async with asyncio.timeout(LIMIT):
        await wait.reached.wait()
        (kept,) = asyncio.all_tasks() - others - {request}
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await before_bridge_closes(runtime)()
        await runtime.bridge.stop()
        await runtime.stop()
    assert not kept.done()
    kept.cancel()
    await asyncio.wait({kept})
    assert kept.cancelled()

    after = worlds(world)
    again = await past_every_resume(after)

    assert_waits_for_a_person(after, again, order)


# --- and the stage is not stuck -----------------------------------------------------------------


async def test_a_person_resumes_the_stage_and_the_next_outage_is_the_systems_again(worlds):
    world, runtime = await running(worlds)
    wait = LastActionOnItsWay(runtime)
    after = await killed_while_waiting(worlds, world, runtime, "stop", wait)
    again = await past_every_resume(after)
    assert noted(again) == ["stop"]

    await again.workflow.resume_stage(STAGE, after.operator)
    await beats(after, again, 2)

    assert stage(again).state is S.RUNNING and noted(again) == []
    assert light_writes(after)[-1]["mOnOff"] == 0  # 22:00 has passed: put back to the run sheet
    assert waiting_alerts(again) == []
    await disconnected(after, again, "outage-0002")
    await beats(after, again, 15, 60.0)
    assert stage(again).state is S.RUNNING


@pytest.mark.parametrize(
    ("order", "state"), [("takeover", S.MANUAL), ("stop", S.STOPPED), ("abort", S.STOPPED)]
)
async def test_the_order_can_be_given_again(worlds, order, state):
    world, runtime = await running(worlds)
    wait = LastActionOnItsWay(runtime)
    after = await killed_while_waiting(worlds, world, runtime, order, wait)
    again = await past_every_resume(after)

    await given(after, again, order)
    await beats(after, again, 2)

    assert stage(again).state is state
    assert light_writes(after) == [] and waiting_alerts(again) == []


async def test_a_second_kill_changes_nothing(worlds):
    world, runtime = await running(worlds)
    wait = LastActionOnItsWay(runtime)
    after = await killed_while_waiting(worlds, world, runtime, "takeover", wait)
    await past_every_resume(after)

    third = worlds(after)
    again = await past_every_resume(third)

    assert_waits_for_a_person(third, again, "takeover")
