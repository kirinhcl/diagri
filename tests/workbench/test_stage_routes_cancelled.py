"""The stage routes when a service stop cancels their request, on the real runtime.

A stop cancels the requests still open after their drain time; a browser that goes away does not.
An order that ends or suspends automatic writing (pause, stop, takeover) and the record of an
on-site check must still take effect: otherwise the restart lets the stage go on by itself. An
order that gives writing back to the system (start, resume, hand-back) must not: it is cut off,
the stage stays where a person decides, and nothing is written for it.
"""

import asyncio
import logging
import sys
import threading
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from e2e_support import STAGE, World, local

from growbridge import runtime_auto
from growbridge.archive.models import CareRule, Channel, TimedAction
from growbridge.config import Settings
from growbridge.ports import ActionRequest, Denied, StageEvent, StageEventKind
from growbridge.runtime_auto import before_bridge_closes
from growbridge.sim.clock import FakeClock
from growbridge.workbench.api import Note
from growbridge.workflow.states import StageState

S = StageState
LIMIT = 30.0  # real seconds before a test that hangs fails
SOON = 10.0  # real seconds a stop may take here; behind an SSH edge: test_stage_orders_stop_time
FAN_CARE = TimedAction(id="care-fan-day", channel=Channel.FAN, at="06:00", level=1)
CARE = CareRule(id="care-fan", channel=Channel.FAN, schedule=(FAN_CARE,))
ENDS_IN = {"pause": S.PAUSED, "stop": S.STOPPED, "takeover": S.MANUAL}
# every order that hands a right back, and so waits, from each state it can be given in
KEPT = [
    ("pause", S.RUNNING),
    ("stop", S.RUNNING),
    ("stop", S.MANUAL),
    ("takeover", S.RUNNING),
    ("takeover", S.PAUSED),
]


def new_world(tmp_path) -> World:
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        auto_research=True,
        idle={Channel.FAN: 1},
    )
    return World(settings, FakeClock(now=local("21:50")))


async def started(world):
    """The stage runs: light 70 until 22:00, when the run sheet switches it off."""
    runtime = await world.boot(channels={})
    await world.approved_stage(runtime, duration_seconds=2 * 86400, care_rules=(CARE,))
    await beats(world, runtime, 2)
    assert light(world)[-1:] == [70]
    return runtime


@pytest_asyncio.fixture
async def world(tmp_path):
    instance = new_world(tmp_path)
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    return await started(world)


async def beats(world, runtime, times: int, seconds: float = 1.0) -> None:
    for _ in range(times):
        await world.beat(runtime, seconds)


def light(world) -> list[int]:
    """The level of each light write the simulated device received (0: off)."""
    sent = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    blocks = [params["light"] for params in sent if "light" in params]
    return [block["mLevel"] if block["mOnOff"] else 0 for block in blocks]


def stage(runtime):
    return runtime.workflow.store.stage(STAGE)


def events(runtime) -> list[str]:
    return [row["event"] for row in runtime.workflow.history(STAGE)]


def named(runtime) -> set[int]:
    row, idle = stage(runtime), runtime.workflow.idle_runtime()
    rights = (row.right_number, row.care_right, row.manual_right, idle and idle.right)
    return {number for number in rights if number is not None}


def valid(runtime) -> set[int]:
    return {right.number for right in runtime.control.rights_at_rest()}


async def bring_to(world, runtime, state: StageState) -> None:
    if state is S.PAUSED:
        await runtime.workflow.pause_stage(STAGE, world.operator, "look")
    elif state is S.MANUAL:
        await runtime.workflow.takeover(STAGE, world.operator)
    assert stage(runtime).state is state


def pressed(world, runtime, order: str, **body):
    """The operator's request, as the route serves it."""
    path = f"/wb/stages/{{stage_id}}/{order}"
    route = next(r.endpoint for r in runtime.workbench().routes if r.path == path)
    return route(stage_id=STAGE, actor=world.operator, **body)


class LastActionOnItsWay:
    """Hand-overs revoke their right and then wait here for the last action's receipt."""

    def __init__(self, runtime):
        self.gate = runtime.control.gate
        self.acquire = self.gate.acquire
        self.reached, self.receipt = asyncio.Event(), asyncio.Event()
        self.gate.acquire = lambda _priority: self

    async def __aenter__(self) -> None:
        self.reached.set()
        await self.receipt.wait()

    async def __aexit__(self, *_error) -> None:
        return None

    def arrives(self) -> None:
        self.gate.acquire = self.acquire
        self.receipt.set()


class SlowAnswer:
    """The calls of ``owner.name`` wait here before they do their work."""

    def __init__(self, owner, name: str):
        self.owner, self.name, self.work = owner, name, getattr(owner, name)
        self.reached, self.answer = asyncio.Event(), asyncio.Event()
        setattr(owner, name, self)

    async def __call__(self, *args):
        self.reached.set()
        await self.answer.wait()
        return await self.work(*args)

    def arrives(self) -> None:
        setattr(self.owner, self.name, self.work)
        self.answer.set()


async def cancelled_while_waiting(call, wait) -> None:
    request = asyncio.ensure_future(call)
    async with asyncio.timeout(LIMIT):
        await wait.reached.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request


async def settled() -> None:
    """Whatever still runs on its own gets the time to finish."""
    for _ in range(50):
        await asyncio.sleep(0)


async def service_stops(runtime) -> None:
    """As ``serve`` stops once the open requests are cancelled."""
    async with asyncio.timeout(SOON):
        await before_bridge_closes(runtime)()
        await runtime.bridge.stop()
        await runtime.stop()


async def cancelled_by_a_stop(world, runtime, order: str) -> None:
    """The last write gets no answer, so the order waits until the stop closes the link."""
    row, control = stage(runtime), runtime.control
    number = row.manual_right or row.right_number
    runtime.bridge.request_timeout = LIMIT
    world.sim.lose_replies = True
    write = ActionRequest(
        request_id="unanswered-0001",
        right_number=number,
        channel=Channel.LIGHT,
        level=70,
        trigger="test",
        experiment_id=row.experiment_id,
        stage_id=STAGE,
    )
    async with asyncio.timeout(LIMIT):
        writing = asyncio.create_task(control.submit(write))
        while not control.gate.locked():
            await asyncio.sleep(0)
        request = asyncio.create_task(pressed(world, runtime, order))
        while control.right(number).revoked_at is None:
            await asyncio.sleep(0)
        assert not writing.done() and not request.done()
        request.cancel()  # the server's time for its requests is up
        with pytest.raises(asyncio.CancelledError):
            await request
    await service_stops(runtime)
    await asyncio.gather(writing, return_exceptions=True)
    world.sim.lose_replies = False


# --- orders that end or suspend automatic writing: kept ----------------------------------------


@pytest.mark.parametrize(("order", "state"), KEPT)
async def test_an_order_to_stop_writing_takes_effect_though_its_request_is_cancelled(
    world, runtime, order, state
):
    await bring_to(world, runtime, state)
    action = LastActionOnItsWay(runtime)
    await cancelled_while_waiting(pressed(world, runtime, order), action)
    action.arrives()

    await beats(world, runtime, 3)

    assert stage(runtime).state is ENDS_IN[order]
    assert events(runtime)[-1] == order
    assert named(runtime) == valid(runtime)


@pytest.mark.parametrize("order", ["pause", "stop", "takeover"])
async def test_an_order_a_service_stop_cancels_is_kept_after_the_restart(
    world, runtime, monkeypatch, order
):
    # the stop gives the unanswered write this long, then closes the link: that ends its wait
    monkeypatch.setattr(runtime_auto, "SHUTDOWN_HOOK_SECONDS", 0.2)
    await cancelled_by_a_stop(world, runtime, order)
    before = len(light(world))

    again = await world.boot(channels={})
    await beats(world, again, 15, 60.0)  # past 22:00

    assert stage(again).state is ENDS_IN[order]
    assert light(world)[before:] == []  # the system does not write for the stage
    assert named(again) == valid(again)


async def test_an_onsite_check_is_recorded_though_its_request_is_cancelled(world, runtime):
    """The check has cleared the interlock by the time it waits for the edge."""
    event = StageEvent(
        event_id="unconfirmed-0001",
        kind=StageEventKind.PUMP_OFF_UNCONFIRMED,
        stage_id=STAGE,
        at=world.clock.now(),
    )
    await runtime.workflow.report(event)
    assert stage(runtime).state is S.RECOVERY_CHECK
    edge = SlowAnswer(runtime.control.guard, "drop_kept")
    check = pressed(world, runtime, "onsite-check", body=Note(note="pump is off"))
    await cancelled_while_waiting(check, edge)
    edge.arrives()
    await settled()
    await service_stops(runtime)

    again = await world.boot(channels={})
    await beats(world, again, 15, 60.0)

    assert "onsite_check" in events(again)
    assert stage(again).state is S.PAUSED  # a person decides whether it goes on


# --- orders that give writing back to the system: cut off --------------------------------------


async def cut_off(world, order: str):
    """The order's request is cancelled in its first wait, whose answer then comes."""
    if order == "start":
        runtime = await world.boot(channels={})
        await beats(world, runtime, 2)
        world.designed_stage(runtime, duration_seconds=2 * 86400, care_rules=(CARE,))
        runtime.workflow.approve(STAGE, world.operator)
        wait = LastActionOnItsWay(runtime)  # of idle care
    else:
        runtime = await started(world)
        await bring_to(world, runtime, S.PAUSED if order == "resume" else S.MANUAL)
        wait = SlowAnswer(runtime.control, "read_state")
    stays, written = stage(runtime).state, len(light(world))
    await cancelled_while_waiting(pressed(world, runtime, order), wait)
    wait.arrives()
    await settled()
    # the ticker goes on while the other listener still drains
    await beats(world, runtime, 3)
    assert stage(runtime).state is stays and named(runtime) == valid(runtime)
    assert light(world)[written:] == []
    return runtime, stays


@pytest.mark.parametrize("order", ["start", "resume", "handback"])
async def test_an_order_to_write_again_is_cut_off_with_its_request(world, order):
    """Nothing is written for it before the stop or after the restart."""
    runtime, stays = await cut_off(world, order)
    before = len(light(world))
    await service_stops(runtime)

    again = await world.boot(channels={})
    await beats(world, again, 15, 60.0)

    assert stage(again).state is stays and named(again) == valid(again)
    assert light(world)[before:] == []


@pytest.mark.parametrize("order", ["start", "resume", "handback"])
async def test_an_order_that_was_cut_off_can_be_given_again(world, order):
    runtime, _ = await cut_off(world, order)

    await pressed(world, runtime, order)

    assert stage(runtime).state is S.RUNNING and named(runtime) == valid(runtime)


async def test_a_handback_cut_off_after_its_hand_over_leaves_the_operator_in_charge(world, runtime):
    await bring_to(world, runtime, S.MANUAL)
    action = LastActionOnItsWay(runtime)
    await cancelled_while_waiting(pressed(world, runtime, "handback"), action)
    assert valid(runtime) == set()  # the manual right is gone already
    await service_stops(runtime)
    before = len(light(world))

    again = await world.boot(channels={})
    await beats(world, again, 15, 60.0)  # past 22:00

    row = stage(again)
    assert row.state is S.MANUAL and row.manual_operator == world.operator.id
    assert row.manual_right in valid(again) and named(again) == valid(again)
    assert light(world)[before:] == []


# --- answers, errors and the stop itself -------------------------------------------------------


def errors(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def change_meanwhile(runtime) -> None:
    runtime.workflow.store.update_stage(stage(runtime), end_pending=True)


async def test_a_refused_order_still_answers_its_refusal(world, runtime, caplog):
    action = LastActionOnItsWay(runtime)
    request = asyncio.ensure_future(pressed(world, runtime, "pause"))
    await action.reached.wait()
    change_meanwhile(runtime)
    action.arrives()

    with pytest.raises(Denied) as refused:
        await request

    assert refused.value.reason == "stage_changed_concurrently"
    assert errors(caplog) == []


async def test_an_error_nobody_waits_for_any_more_is_logged_once(world, runtime, caplog):
    action = LastActionOnItsWay(runtime)
    await cancelled_while_waiting(pressed(world, runtime, "pause"), action)
    change_meanwhile(runtime)
    action.arrives()
    await settled()

    (record,) = errors(caplog)
    assert "pause" in record.getMessage()
    assert record.exc_info[1].reason == "stage_changed_concurrently"


@pytest.mark.parametrize("order", ["pause", "stop", "takeover"])
def test_a_stop_does_not_wait_for_an_order_whose_hand_over_never_returns(tmp_path, caplog, order):
    stopped = []

    async def serve() -> None:
        world = new_world(tmp_path)
        runtime = await started(world)
        action = LastActionOnItsWay(runtime)
        await cancelled_while_waiting(pressed(world, runtime, order), action)
        await service_stops(runtime)
        stopped.append("runtime")  # the loop then ends with the order still waiting

    def process() -> None:
        asyncio.run(serve())
        stopped.append("process")

    thread = threading.Thread(target=process, daemon=True)
    thread.start()
    thread.join(LIMIT)

    assert stopped == ["runtime", "process"]
    assert [record for record in errors(caplog) if order in record.getMessage()]
