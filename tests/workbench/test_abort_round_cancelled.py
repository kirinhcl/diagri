"""An abort whose request is cancelled while a hand-over waits for the device, on the real runtime.

A browser that goes away does not cancel its request, but a service stop does once the requests
have had their time to finish. The right is revoked by then. The abort must still take effect:
otherwise the restart finds the round open and lets the stage go on by itself.
"""

import asyncio
import logging
import sqlite3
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
from growbridge.ports import ActionRequest
from growbridge.runtime_auto import before_bridge_closes
from growbridge.sim.clock import FakeClock
from growbridge.workbench.rounds import ChoiceIn
from growbridge.workflow.states import RoundState, StageState

S = StageState
LIMIT = 30.0  # real seconds before a test that hangs fails
SOON = 10.0  # real seconds a stop may take here; nothing in it waits for the abort
ABORT, CHOICE = "/wb/rounds/{round_id}/abort", "/wb/rounds/{round_id}/choice"
FAN_CARE = TimedAction(id="care-fan-day", channel=Channel.FAN, at="06:00", level=1)
CARE = CareRule(id="care-fan", channel=Channel.FAN, schedule=(FAN_CARE,))


def new_world(tmp_path) -> World:
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        auto_research=True,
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


def round_state(runtime) -> RoundState:
    return runtime.workflow.store.round(stage(runtime).round_id).state


def named(runtime) -> set[int]:
    row = stage(runtime)
    return {n for n in (row.right_number, row.care_right, row.manual_right) if n is not None}


def valid(runtime) -> set[int]:
    return {right.number for right in runtime.control.rights_at_rest()}


async def bring_to(world, runtime, state: StageState) -> None:
    flow, operator = runtime.workflow, world.operator
    if state is S.PAUSED:
        await flow.pause_stage(STAGE, operator, "look")
    elif state is S.MANUAL:
        await flow.takeover(STAGE, operator)
    elif state is S.STOPPED:
        await flow.stop_stage(STAGE, operator)
    assert stage(runtime).state is state


def pressed(world, runtime, path: str):
    """The operator's request, as the route serves it."""
    routes = runtime.workbench().routes
    route = next(route.endpoint for route in routes if route.path == path)
    body = {"body": ChoiceIn(choice="abort", stage_id=STAGE)} if path == CHOICE else {}
    return route(round_id=stage(runtime).round_id, actor=world.operator, **body)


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


async def cancelled_while_waiting(call, action: LastActionOnItsWay) -> None:
    request = asyncio.ensure_future(call)
    async with asyncio.timeout(LIMIT):
        await action.reached.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request


PRESSED = [(ABORT, S.RUNNING), (ABORT, S.PAUSED), (ABORT, S.MANUAL), (ABORT, S.STOPPED)]


@pytest.mark.parametrize(("path", "state"), [*PRESSED, (CHOICE, S.STOPPED)])
async def test_an_abort_whose_request_is_cancelled_still_ends_the_round(
    world, runtime, path, state
):
    await bring_to(world, runtime, state)
    action = LastActionOnItsWay(runtime)
    await cancelled_while_waiting(pressed(world, runtime, path), action)
    action.arrives()

    await beats(world, runtime, 3)

    assert round_state(runtime) is RoundState.ABORTED and stage(runtime).state is S.STOPPED
    assert named(runtime) == valid(runtime) == set()


@pytest.mark.parametrize(("path", "state"), [(ABORT, S.RUNNING), (CHOICE, S.STOPPED)])
async def test_an_abort_that_fails_after_its_request_is_logged_once(
    world, runtime, caplog, monkeypatch, path, state
):
    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    await bring_to(world, runtime, state)
    action = LastActionOnItsWay(runtime)
    await cancelled_while_waiting(pressed(world, runtime, path), action)
    monkeypatch.setattr(runtime.workflow.store, "update_round", locked)
    action.arrives()
    for _ in range(50):
        await asyncio.sleep(0)

    (record,) = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert "whose request was cancelled then failed" in record.getMessage()
    assert isinstance(record.exc_info[1], sqlite3.OperationalError)
    assert round_state(runtime) is not RoundState.ABORTED


async def test_an_abort_the_service_stop_cancels_is_kept_after_the_restart(
    world, runtime, monkeypatch
):
    """The stage's last write gets no answer, so the abort waits until the stop closes the link."""
    monkeypatch.setattr(runtime_auto, "SHUTDOWN_HOOK_SECONDS", 0.2)  # what the write still gets
    row, control = stage(runtime), runtime.control
    runtime.bridge.request_timeout = LIMIT
    world.sim.lose_replies = True
    write = ActionRequest(
        request_id="unanswered-0001",
        right_number=row.right_number,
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
        request = asyncio.create_task(pressed(world, runtime, ABORT))
        while control.right(row.right_number).revoked_at is None:
            await asyncio.sleep(0)
        assert not writing.done() and not request.done()
        request.cancel()  # the server's time for its requests is up
        with pytest.raises(asyncio.CancelledError):
            await request
    async with asyncio.timeout(SOON):  # then as ``serve`` stops
        await before_bridge_closes(runtime)()
        await runtime.bridge.stop()
        await runtime.stop()
        await asyncio.gather(writing, return_exceptions=True)
    world.sim.lose_replies = False
    before = len(light(world))

    again = await world.boot(channels={})
    await beats(world, again, 15, 60.0)  # past 22:00

    assert round_state(again) is RoundState.ABORTED and stage(again).state is S.STOPPED
    assert named(again) == valid(again) == set()
    assert light(world)[before:] == []


def test_a_stop_does_not_wait_for_an_abort_whose_hand_over_never_returns(tmp_path):
    stopped = []

    async def serve() -> None:
        world = new_world(tmp_path)
        runtime = await started(world)
        action = LastActionOnItsWay(runtime)
        await cancelled_while_waiting(pressed(world, runtime, ABORT), action)
        await before_bridge_closes(runtime)()
        await runtime.stop()
        stopped.append("runtime")  # the loop then ends with the abort still waiting

    def process() -> None:
        asyncio.run(serve())
        stopped.append("process")

    thread = threading.Thread(target=process, daemon=True)
    thread.start()
    thread.join(LIMIT)

    assert stopped == ["runtime", "process"]


@pytest.mark.parametrize("state", [S.RUNNING, S.PAUSED, S.MANUAL, S.STOPPED])
async def test_the_tick_settles_the_rights_of_an_abort_that_did_not_finish(world, runtime, state):
    """The abort itself is cancelled, which no route does: two ticks later no dead right is named
    and the stage is where a person decides."""
    await bring_to(world, runtime, state)
    action = LastActionOnItsWay(runtime)
    call = runtime.workflow.abort_round(stage(runtime).round_id, world.operator)
    await cancelled_while_waiting(call, action)
    action.arrives()
    assert named(runtime) - valid(runtime)

    await beats(world, runtime, 2)

    assert named(runtime) == valid(runtime) != set()
    assert stage(runtime).state is (S.PAUSED if state is S.RUNNING else state)
    assert round_state(runtime) is RoundState.STAGE_RUNNING
    await runtime.workflow.abort_round(stage(runtime).round_id, world.operator)  # pressed again
    assert round_state(runtime) is RoundState.ABORTED and valid(runtime) == set()
