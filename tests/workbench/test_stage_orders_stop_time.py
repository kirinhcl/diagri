"""A kept stage order must not lengthen the service stop behind an SSH edge that does not answer.

An edge call holds ``SSHTransport.write_lock`` until its answer or ``RPC_SECONDS``, and closing the
link waits for that lock. So when its request is cancelled, a kept order gives up the edge step it
waits in, at once, and is still saved. Here ``RPC_SECONDS`` is far longer than any test may take:
a stop that waited for one unanswered call would never pass as a slow machine.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from e2e_support import STAGE, World, local

from growbridge import remote_ble
from growbridge.archive.models import Channel
from growbridge.config import Settings
from growbridge.control.ledger import FLAG_INTERLOCK
from growbridge.ports import ActionRequest, Denied, StageEvent, StageEventKind
from growbridge.remote_ble import SSHTransport, edge_session
from growbridge.runtime import build_runtime
from growbridge.runtime_auto import before_bridge_closes
from growbridge.sim.clock import FakeClock
from growbridge.workbench.api import Note
from growbridge.workbench.kept import kept
from growbridge.workflow.states import StageState

S = StageState
UNANSWERED = 1000.0  # seconds an edge call waits for its answer here
LIMIT = 30.0  # real seconds before a test that hangs fails


class EdgeProcess:
    """The SSH process: the real edge session over the simulated device. A request whose op is in
    ``silent`` never reaches the session, so it gets no answer."""

    def __init__(self, sim, root):
        self.returncode, self.stdin = None, self
        self.stdout, self.requests = asyncio.StreamReader(), asyncio.StreamReader()
        self.silent: set[str] = set()
        self.unanswered = asyncio.Event()
        self.session = asyncio.create_task(self._run(sim, root))

    async def _run(self, sim, root) -> None:
        await edge_session(self.requests, self._emit, lambda *_: sim, root)
        self.returncode = 0
        self.stdout.feed_eof()

    def _emit(self, message) -> None:
        self.stdout.feed_data(json.dumps(message).encode() + b"\n")

    def write(self, data: bytes) -> None:
        if json.loads(data)["op"] in self.silent:
            self.unanswered.set()
        else:
            self.requests.feed_data(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.requests.feed_eof()

    async def wait(self) -> int:
        await self.session
        return 0

    def terminate(self) -> None:
        self.session.cancel()

    kill = terminate


class EdgeWorld(World):
    """The end-to-end world with its device behind an SSH edge."""

    async def boot(self, **options):
        async def spawn(*_args, **_kwargs):
            return EdgeProcess(self.sim, self.settings.data_dir / "edge")

        def transport(settings):
            return SSHTransport(settings, spawn=spawn)

        runtime = build_runtime(self.settings, transport, self.clock, channels={}, **options)
        runtime.bridge.request_timeout = 0.2
        runtime.bridge.readback_interval = 0.01
        runtime.control.register_host()
        self.runtimes.append(runtime)
        await runtime.start()  # it halts its first session on purpose: wait for the next one
        async with asyncio.timeout(LIMIT):
            while not (runtime.bridge.connected and runtime.bridge.identity):
                await asyncio.sleep(0.01)
        return runtime


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        auto_research=True,
        ble_ssh_host="edge.example",
        ble_ssh_python="/opt/edge/bin/python",
    )
    instance = EdgeWorld(settings, FakeClock(now=local("21:50")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    runtime = await world.boot()
    await world.approved_stage(runtime, duration_seconds=2 * 86400)
    for _ in range(2):
        await world.beat(runtime)
    return runtime


def stage(runtime):
    return runtime.workflow.store.stage(STAGE)


def pressed(world, runtime, order: str, **body):
    path = f"/wb/stages/{{stage_id}}/{order}"
    route = next(r.endpoint for r in runtime.workbench().routes if r.path == path)
    return route(stage_id=STAGE, actor=world.operator, **body)


async def takeover_reading_the_device(world, runtime):
    """An action whose result is unknown: the takeover first reads the device to settle it."""
    row = stage(runtime)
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
    await runtime.control.submit(write)
    world.sim.lose_replies = False
    assert runtime.control.unsettled_actions()
    return "send", pressed(world, runtime, "takeover")


async def onsite_check_disarming_the_edge(world, runtime):
    """The edge still holds the pump-off of a run whose off was not confirmed."""
    control = runtime.control
    await control.guard.arm("run-0001", control.device_id)
    await control.guard.end("run-0001", keep=True)
    control.ledger.set_flag(FLAG_INTERLOCK, True)
    kind = StageEventKind.PUMP_OFF_UNCONFIRMED
    at = world.clock.now()
    event = StageEvent(event_id="unconfirmed-0001", kind=kind, stage_id=STAGE, at=at)
    await runtime.workflow.report(event)
    assert stage(runtime).state is S.RECOVERY_CHECK
    return "disarm", pressed(world, runtime, "onsite-check", body=Note(note="pump is off"))


async def cancelled_at_the_edge(world, runtime, waiting):
    """The order's request is cancelled while its edge call gets no answer."""
    op, order = await waiting(world, runtime)
    transport = runtime.bridge.transport
    transport.process.silent = {op}
    request = asyncio.ensure_future(order)
    async with asyncio.timeout(LIMIT):
        await transport.process.unanswered.wait()
        assert transport.write_lock.locked()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    for _ in range(50):
        await asyncio.sleep(0)
    return transport


ORDERS = [
    pytest.param(takeover_reading_the_device, "takeover", S.MANUAL, id="takeover"),
    pytest.param(onsite_check_disarming_the_edge, "onsite_check", S.PAUSED, id="onsite-check"),
]


@pytest.mark.parametrize(("waiting", "event", "state"), ORDERS)
async def test_a_stop_waits_for_no_edge_call_of_a_kept_order(
    world, runtime, monkeypatch, waiting, event, state
):
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", UNANSWERED)
    transport = await cancelled_at_the_edge(world, runtime, waiting)

    # as with the order cut off: nothing holds what the stop and a pump-off need, and the order
    # is saved before the stop has begun
    assert not transport.write_lock.locked() and not runtime.bridge.query_lock.locked()
    assert event in [row["event"] for row in runtime.workflow.history(STAGE)]
    assert not runtime.control.interlocked()
    async with asyncio.timeout(LIMIT):
        await before_bridge_closes(runtime)()
        await runtime.bridge.stop()
        await runtime.stop()
    assert transport.confirmed  # the edge was asked to halt, and did

    monkeypatch.undo()
    again = await world.boot()
    for _ in range(15):
        await world.beat(again, 60.0)
    assert stage(again).state is state


@pytest.mark.parametrize(("order", "state"), [("pause", S.PAUSED), ("stop", S.STOPPED)])
async def test_a_pause_and_a_stop_ask_the_edge_for_nothing(
    world, runtime, monkeypatch, order, state
):
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", UNANSWERED)
    process = runtime.bridge.transport.process
    process.silent = {"send", "arm", "disarm", "ack"}

    async with asyncio.timeout(LIMIT):
        await pressed(world, runtime, order)

    assert stage(runtime).state is state and not process.unanswered.is_set()


async def test_a_cut_off_disarm_leaves_the_pump_off_known_as_armed(world, runtime, monkeypatch):
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", UNANSWERED)
    transport = await cancelled_at_the_edge(world, runtime, onsite_check_disarming_the_edge)

    transport.process.silent = set()
    assert runtime.control.guard._armed == (transport, "run-0001")
    await runtime.control.guard.drop_kept()
    assert runtime.control.guard._armed is None


async def test_a_pump_off_does_not_wait_for_a_kept_takeover(world, runtime, monkeypatch):
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", UNANSWERED)
    transport = await cancelled_at_the_edge(world, runtime, takeover_reading_the_device)

    transport.process.silent = set()
    async with asyncio.timeout(LIMIT):
        assert await runtime.control.pump_off("test")


# --- the helper --------------------------------------------------------------------------------


class Order:
    """An order that waits once, then does an edge step, then is saved."""

    def __init__(self, step):
        self.step, self.first, self.log = step, asyncio.Event(), []
        self.task: asyncio.Task | None = None

    async def give(self, at_edge):
        self.task = asyncio.current_task()
        await self.first.wait()
        await at_edge(self.step(self.log))
        await asyncio.sleep(0)  # a later wait of the order is not cut off
        self.log.append("saved")
        return "answer"


async def answered(log) -> None:
    log.append("begun")


async def slow(log) -> None:
    log.append("begun")
    await asyncio.sleep(0)
    log.append("answered")


async def silent(log) -> None:
    log.append("begun")
    await asyncio.Event().wait()


async def passes(times: int = 20) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


async def test_the_edge_step_of_an_open_request_runs_to_its_end():
    order = Order(slow)
    order.first.set()

    assert await kept(order.give, "order") == "answer"

    assert order.log == ["begun", "answered", "saved"]


@pytest.mark.parametrize("step", [answered, slow, silent])
async def test_a_step_reached_after_the_request_is_gone_begins_and_waits_for_nothing(step):
    """Its part before the first wait is always done: the on-site check clears the interlock
    there, and its record follows."""
    order = Order(step)
    request = asyncio.create_task(kept(order.give, "order"))
    await passes()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    order.first.set()
    await passes()

    assert order.log == ["begun", "saved"]
    assert order.task.done() and not order.task.cancelled()


@pytest.mark.parametrize("request_gone", [False, True])
async def test_the_end_of_the_loop_still_ends_an_order_in_its_edge_step(request_gone):
    order = Order(silent)
    order.first.set()
    request = asyncio.create_task(kept(order.give, "order"))
    await passes()
    if request_gone:
        request.cancel()
    order.task.cancel()  # as asyncio.run does with every task left
    await asyncio.gather(request, return_exceptions=True)
    await passes()

    assert order.task.cancelled() and order.log == ["begun"]


async def test_a_refusal_in_the_edge_step_is_the_answer():
    async def refused(_log) -> None:
        raise Denied("state", "refused")

    order = Order(refused)
    order.first.set()

    with pytest.raises(Denied):
        await kept(order.give, "order")
