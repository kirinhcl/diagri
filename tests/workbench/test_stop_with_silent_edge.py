"""A service stop while the edge does not answer stays within its budget, and a write by hand that
the edge still answers is read back and confirmed before the link closes.

The real runtime over the simulated SSH edge, with every limit of the stop cut to a tenth
(``SCALE``). A stop is timed only where its limit is what the test proves; ``SLACK`` is what a busy
machine may add, and without the limit every one of those stops takes longer than both together.
"""

import asyncio
import contextlib
import gc
import json
import logging
import signal
import socket
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
import test_stage_orders_stop_time as edge_world
from fastapi import APIRouter
from test_stage_orders_stop_time import STAGE, EdgeProcess, pressed, stage
from test_stage_orders_stop_time import runtime as runtime  # the shared fixtures
from test_stage_orders_stop_time import world as world

from growbridge import cli, remote_ble, runtime_auto, runtime_background, runtime_backup, service
from growbridge.api import create_app
from growbridge.archive.models import ActionState, Channel
from growbridge.ports import ActionRequest
from growbridge.remote_ble import edge_session
from growbridge.runtime_auto import before_bridge_closes
from growbridge.workbench.kept import kept
from growbridge.workflow.states import StageState

SCALE = 0.1
SLACK = 0.6  # real seconds
LIMIT = 30.0  # real seconds before a test that hangs fails
WRITE = "hand-write-0001"
LEVEL = 55  # of the light: a level the run sheet does not use
PUMP_RUN = "pump-run-0001"
NOT_CLOSED = "did not close in time"
NOT_CONFIRMED = "did not confirm that it stopped writing"
LIMITS = [
    (remote_ble, "RPC_SECONDS"),
    (remote_ble, "CLOSE_SECONDS"),
    (runtime_auto, "SHUTDOWN_HOOK_SECONDS"),
    (service, "LINK_CLOSE_SECONDS"),
    (runtime_background, "CLOSE_SECONDS"),
    (runtime_backup, "CLOSE_SECONDS"),
    (cli, "GRACEFUL_SHUTDOWN_SECONDS"),
]


class Ssh(EdgeProcess):
    """The ssh process, apart from the edge session behind it: the session can end while ssh
    stays, and requests can be slow, unanswered (``silent``) or stuck in a full pipe."""

    made: list["Ssh"] = []

    def __init__(self, sim, root):
        self.gone, self.leave = asyncio.Event(), asyncio.Event()
        self.blocked = False  # the pipe to the edge takes nothing any more
        self.delay = 0.0  # seconds before the edge gets each request
        self.exits = True  # with its session
        self.obeys = True  # a SIGTERM
        self.signals: list[str] = []
        self.ops: list[str] = []  # as written by the server
        self.line: asyncio.Queue = asyncio.Queue()
        super().__init__(sim, root)
        self.carrier = asyncio.create_task(self._carry())
        Ssh.made.append(self)

    async def _run(self, sim, root) -> None:
        await edge_session(self.requests, self._emit, lambda *_: sim, root)
        if not self.exits:
            await self.leave.wait()
        self.returncode = 0
        self.stdout.feed_eof()
        self.gone.set()

    async def _carry(self) -> None:
        while (data := await self.line.get()) is not None:
            await asyncio.sleep(self.delay)
            super().write(data)
        self.requests.feed_eof()

    def write(self, data: bytes) -> None:
        self.ops.append(json.loads(data)["op"])
        if self.blocked:
            self.unanswered.set()
        else:
            self.line.put_nowait(data)

    async def drain(self) -> None:
        if self.blocked:
            await self.gone.wait()
            raise BrokenPipeError("ssh is gone")

    def close(self) -> None:
        if not self.blocked:
            self.line.put_nowait(None)

    async def wait(self) -> int:
        await self.gone.wait()
        return 0

    def terminate(self) -> None:
        self.signals.append("TERM")
        if self.obeys:
            self.end()

    def kill(self) -> None:
        self.signals.append("KILL")
        self.end()

    def end(self) -> None:
        self.leave.set()
        self.line.put_nowait(None)


@pytest_asyncio.fixture(autouse=True)
async def ssh_processes(monkeypatch):
    monkeypatch.setattr(edge_world, "EdgeProcess", Ssh)
    monkeypatch.setattr(Ssh, "made", [])
    yield
    for ssh in Ssh.made:
        ssh.delay = 0.0
        ssh.end()
        async with asyncio.timeout(LIMIT):
            await asyncio.gather(ssh.session, ssh.carrier)


@pytest.fixture
def scaled(runtime, monkeypatch):
    """The runtime, connected, with its limits scaled from now on."""
    for module, name in LIMITS:
        monkeypatch.setattr(module, name, getattr(module, name) * SCALE)
    runtime.bridge.request_timeout = 8.0 * SCALE
    return runtime


def asked_for(runtime, request_id: str, channel: Channel, level: int) -> ActionRequest:
    """Under the right of the stage under way."""
    row = stage(runtime)
    return ActionRequest(
        request_id=request_id,
        right_number=row.right_number,
        channel=channel,
        level=level,
        trigger="test",
        experiment_id=row.experiment_id,
        stage_id=STAGE,
    )


async def left_by_its_request(give, name: str) -> asyncio.Task:
    """The task of the kept order ``give``, whose request the stop has cancelled."""
    given = asyncio.Event()
    orders = []

    async def noted(at_edge):
        orders.append(asyncio.current_task())
        given.set()
        return await give(at_edge)

    request = asyncio.create_task(kept(noted, name))
    await given.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    return orders[0]


async def hand_write(runtime) -> asyncio.Task:
    """A write by hand on its way to the edge."""
    request = asked_for(runtime, WRITE, Channel.LIGHT, LEVEL)
    ops = runtime.bridge.transport.process.ops
    written = ops.count("send")
    order = await left_by_its_request(lambda _edge: runtime.control.submit(request), "level write")
    async with asyncio.timeout(LIMIT):
        while ops.count("send") == written:
            await asyncio.sleep(0)
    return order


async def closed(runtime) -> float:
    """The lifespan's stop: the hook, then the bridge. How long both took."""
    began = time.monotonic()
    async with asyncio.timeout(LIMIT):
        await before_bridge_closes(runtime)()
        await runtime.bridge.stop()
    return time.monotonic() - began


async def cut_off(*orders: asyncio.Task) -> None:
    """As the end of the event loop does with what still runs."""
    for order in orders:
        order.cancel()
    await asyncio.wait(orders)


def written_levels(world) -> list[int]:
    sent = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    return [params["light"]["mLevel"] for params in sent if "light" in params]


def silent(ssh: Ssh) -> None:
    ssh.silent = {"send", "arm", "disarm", "ack", "halt", "ping"}


def silent_and_stays(ssh: Ssh) -> None:
    silent(ssh)
    ssh.exits = ssh.obeys = False


def blocked(ssh: Ssh) -> None:
    ssh.blocked = True


def blocked_and_stays(ssh: Ssh) -> None:
    ssh.blocked, ssh.obeys = True, False


STUCK = [silent, silent_and_stays, blocked, blocked_and_stays]


# --- the write ----------------------------------------------------------------------------------


async def test_a_write_the_edge_answers_slowly_is_read_back_and_confirmed(world, scaled, caplog):
    scaled.bridge.transport.process.delay = 0.5 * SCALE
    order = await hand_write(scaled)

    with caplog.at_level(logging.WARNING):
        await closed(scaled)

    assert order.done() and order.result().state is ActionState.CONFIRMED
    assert scaled.control.receipt(WRITE).state is ActionState.CONFIRMED
    assert world.sim.config["device"]["light"]["mLevel"] == LEVEL
    assert scaled.bridge.transport.confirmed
    assert NOT_CLOSED not in caplog.text and NOT_CONFIRMED not in caplog.text


@pytest.mark.parametrize("stuck", STUCK)
async def test_a_stop_with_a_write_the_edge_does_not_answer_keeps_its_budget(
    world, scaled, caplog, stuck
):
    transport = scaled.bridge.transport
    ssh = transport.process
    stuck(ssh)
    order = await hand_write(scaled)
    written = len(ssh.ops)

    with caplog.at_level(logging.WARNING):
        took = await closed(scaled)

    assert took <= 13.0 * SCALE + SLACK
    assert not transport.confirmed and NOT_CONFIRMED in caplog.text
    if not order.done():
        await cut_off(order)
    assert scaled.control.receipt(WRITE).state is not ActionState.CONFIRMED
    assert set(ssh.ops[written:]) <= {"halt", "ping"}  # nothing new was sent to the device
    await scaled.stop()

    ssh.kill()  # the service manager ends what is left of the service
    async with asyncio.timeout(LIMIT):
        await ssh.gone.wait()
    again = await world.boot()
    for _ in range(3):
        await world.beat(again)
    assert again.control.receipt(WRITE).state is not ActionState.CONFIRMED
    assert LEVEL not in written_levels(world)  # it never reached the edge, and is not sent again


async def test_the_edge_sends_the_pump_off_it_holds_when_the_link_is_cut_off(world, scaled):
    await scaled.control.guard.arm(PUMP_RUN, scaled.control.device_id)
    world.sim.external_change("outlet", "O4", mOnOff=1)
    ssh = scaled.bridge.transport.process
    silent(ssh)
    order = await hand_write(scaled)

    took = await closed(scaled)

    assert took <= 13.0 * SCALE + SLACK
    async with asyncio.timeout(LIMIT):
        await ssh.gone.wait()
        await asyncio.wait({order})
    assert world.sim.config["outlet"]["O4"]["mOnOff"] == 0


async def test_a_pump_run_the_edge_does_not_answer_leaves_the_interlock_set(world, scaled, caplog):
    request = asked_for(scaled, PUMP_RUN, Channel.PUMP, 1)
    run = asyncio.create_task(scaled.control.irrigate(request, 5.0, planned=True))
    async with asyncio.timeout(LIMIT):
        await world.sim.on_event.wait()
    ssh = scaled.bridge.transport.process
    silent(ssh)

    with caplog.at_level(logging.WARNING):
        took = await closed(scaled)

    assert took <= 13.0 * SCALE + SLACK
    async with asyncio.timeout(LIMIT):
        await ssh.gone.wait()  # the edge switched the pump off as its session ended
        await asyncio.wait({run})
    assert world.sim.config["outlet"]["O4"]["mOnOff"] == 0
    await scaled.stop()
    assert (await world.boot()).control.interlocked()


async def test_a_command_cut_off_in_a_full_pipe_leaves_no_unread_error(scaled):
    """asyncio logs a failure nobody read, with its traceback, whenever it is collected."""
    unread = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: unread.append(context["message"]))
    blocked(scaled.bridge.transport.process)
    asking = asyncio.create_task(scaled.bridge.request("getDevSta"))
    async with asyncio.timeout(LIMIT):
        await scaled.bridge.transport.process.unanswered.wait()

        scaled.bridge.close_within(0.0)
        await scaled.bridge.stop()
        await asyncio.wait({asking})

    assert isinstance(asking.exception(), ConnectionError)
    del asking
    gc.collect()
    assert unread == []


async def test_a_request_whose_send_fails_after_its_answer_did_reads_both(scaled, monkeypatch):
    """The bridge ends every pending answer first; the send fails only when the pipe breaks. The
    request alone: a stopped bridge's task would keep the answer from being collected here."""
    unread = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: unread.append(context["message"]))
    bridge = scaled.bridge

    async def send(_command) -> None:
        for answer in bridge.pending.values():
            answer.set_exception(service.BridgeError("BLE connection ended"))
        raise BrokenPipeError("ssh is gone")

    monkeypatch.setattr(bridge.transport, "send", send)
    with contextlib.suppress(BrokenPipeError):
        await bridge.request("getDevSta")
        raise AssertionError("the request did not fail")

    gc.collect()
    assert unread == []


# --- orders -------------------------------------------------------------------------------------


async def test_an_order_cut_off_behind_the_write_is_still_noted_after_the_restart(
    world, scaled, monkeypatch
):
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", LIMIT)  # the write outlasts the whole stop
    ssh = scaled.bridge.transport.process
    blocked_and_stays(ssh)
    write = await hand_write(scaled)
    others = asyncio.all_tasks()
    request = asyncio.create_task(pressed(world, scaled, "takeover"))
    async with asyncio.timeout(LIMIT):
        while not (kept_by_the_route := asyncio.all_tasks() - others - {request}):
            await asyncio.sleep(0)
        (takeover,) = kept_by_the_route
        await asyncio.sleep(0)  # it has begun
        request.cancel()
        await asyncio.wait({request})

    await closed(scaled)
    await scaled.stop()
    assert not takeover.done()  # the write never ended, so the takeover never got its turn
    await cut_off(write, takeover)
    ssh.kill()
    async with asyncio.timeout(LIMIT):
        await ssh.gone.wait()

    again = await world.boot()
    for _ in range(15):
        await world.beat(again, 60.0)
    assert stage(again).state is StageState.PAUSED
    exits = [r for r in again.workflow.history(STAGE) if r["event"] == "recovery_exit"]
    assert exits[-1]["detail"]["unfinished_order"] == "takeover"


# --- the whole stop -----------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def asked(port: int) -> asyncio.StreamWriter:
    """An open request; waits for the listener to come up."""
    while True:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.01)
            continue
        writer.write(f"GET /hold HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        await writer.drain()
        return writer


async def test_the_whole_stop_with_two_listeners_keeps_its_budget(world, scaled, monkeypatch):
    """The worst case: a request that never ends on each listener, a write the edge does not
    answer, an ssh that does not exit, a background job and a backup that ignore their cancel."""
    # one call has the limit twice: to go into the pipe, then for its answer
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", 2 * remote_ble.RPC_SECONDS)
    released = asyncio.Event()

    async def ignores_its_cancel() -> None:
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                continue

    held, both, one_drained = [], asyncio.Event(), asyncio.Event()
    router = APIRouter()

    @router.get("/hold")
    async def hold() -> None:
        held.append(1)
        if len(held) == 2:
            both.set()
        try:
            await asyncio.Event().wait()
        finally:
            one_drained.set()

    ports = SimpleNamespace(port=free_port(), lan_bind="127.0.0.1", lan_port=free_port())
    hook = before_bridge_closes(scaled)
    app = create_app(scaled.settings, bridge=scaled.bridge, workbench=router, on_shutdown=hook)
    signals: list[int] = []
    serving = asyncio.create_task(cli._serve_listeners(app, ports, signals))
    async with asyncio.timeout(LIMIT):
        clients = [await asked(ports.port), await asked(ports.lan_port)]
        await both.wait()
    silent_and_stays(scaled.bridge.transport.process)
    scaled.background.start("outbox", ignores_its_cancel)
    scaled.backups.task = asyncio.create_task(ignores_its_cancel())
    await asyncio.sleep(0)

    began = time.monotonic()
    try:
        signal.raise_signal(signal.SIGTERM)
        async with asyncio.timeout(LIMIT):
            await one_drained.wait()  # the write is given while the second listener drains
            order = await hand_write(scaled)
            await serving
            await scaled.stop()
        took = time.monotonic() - began
    finally:
        released.set()
        for writer in clients:
            writer.close()
    if not order.done():
        await cut_off(order)
    assert signals == [signal.SIGTERM]
    assert took >= 27.0 * SCALE  # the parts of the budget were used
    assert took <= 29.0 * SCALE + 3 * SLACK  # more steps than above; without the limit over 7 s


# --- a healthy edge, and no deadline ------------------------------------------------------------


async def test_a_healthy_edge_confirms_and_nothing_is_warned_about(scaled, caplog):
    transport = scaled.bridge.transport

    with caplog.at_level(logging.WARNING):
        await closed(scaled)

    assert transport.confirmed and transport.process.signals == []
    assert NOT_CLOSED not in caplog.text and NOT_CONFIRMED not in caplog.text


@pytest.mark.parametrize("edge", [True, False], ids=["no-deadline", "no-edge"])
async def test_a_link_without_a_deadline_or_an_edge_gets_all_the_time_it_needs(
    scaled, monkeypatch, caplog, edge
):
    transport = scaled.bridge.transport
    if not edge:
        monkeypatch.setattr(transport, "guard_required", False, raising=False)
        scaled.bridge.close_within(0.0)
    closing, release = asyncio.Event(), asyncio.Event()
    close = transport.close

    async def slow() -> None:
        closing.set()
        await release.wait()
        await close()

    monkeypatch.setattr(transport, "close", slow)
    with caplog.at_level(logging.WARNING):
        stopping = asyncio.create_task(scaled.bridge.stop())
        async with asyncio.timeout(LIMIT):
            await closing.wait()
            await asyncio.wait({stopping}, timeout=3 * SCALE)  # three times the least time
            assert not stopping.done()
            release.set()
            await stopping

    assert transport.confirmed
    assert NOT_CLOSED not in caplog.text and NOT_CONFIRMED not in caplog.text


async def test_a_deadline_already_past_still_leaves_the_link_the_least_time(scaled, monkeypatch):
    monkeypatch.setattr(service, "LINK_CLOSE_SECONDS", LIMIT)
    transport = scaled.bridge.transport
    scaled.bridge.close_within(0.0)

    await scaled.bridge.stop()

    assert transport.confirmed
