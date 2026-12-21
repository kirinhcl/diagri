"""An edge arm whose answer never comes back may still have left the pump-off on the edge.

The transport tells the cases apart, since only it knows whether the request was written: True
(stored), False (never written, or refused by the edge) or ``PUMP_OFF_MAY_BE_ARMED`` (written,
no answer). On the last the run is refused ``edge_guard_unavailable`` and never switches the
pump on, and the guard keeps ``(transport, request_id)`` on record, as for a cancelled arm.

The first part drives the real ``SSHTransport`` and the real edge session
(``remote_ble.edge_session``) over in-process pipes, the simulated AC5 as the edge's radio. A
written arm that is not answered ends the SSH session, so the edge sends the pump-off itself
when the bridge closes it and reports it on the next session; the next confirmed pump-off then
only forgets the record (that session is gone). The second part uses the transport double of
test_control_edge_guard.py for what the guard does with each result.
"""

import asyncio
import json
from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from test_control_edge_guard import build, edge  # noqa: F401
from test_control_interlock import PUMP_SECONDS

from growbridge import remote_ble
from growbridge.archive.db import Database
from growbridge.archive.models import ActionState, Channel, RightKind
from growbridge.control.pump_guard import LEFT_ARMED
from growbridge.control.service import ControlService
from growbridge.ports import PUMP_OFF_MAY_BE_ARMED, ActionRequest, Denied, RightScope
from growbridge.remote_ble import SSHTransport
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport

LIMIT = 2.0  # seconds any single wait on the double may take
STACK_LIMIT = 10.0  # the bridge reconnects on real time (1 s back-off, then the connect)
HOST = "host-a"


# --- the real SSH transport and edge session ---------------------------------------------------


class EdgeProcess:
    """A stand-in for the ``ssh`` process: the real edge session over in-process pipes.

    ``on_arm`` decides what happens to an arm request: "answer" (as the edge does), "lose" (the
    edge takes it, its answer never comes back), "end" (the edge takes it, then the server's
    reader ends before the answer) or "refuse" (the edge's radio is gone, so it answers an
    error and stores nothing)."""

    def __init__(self, device: SimulatedTransport, root, on_arm: str):
        self.device, self.on_arm = device, on_arm
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.edge_reader = asyncio.StreamReader()
        self.stdin = self
        self.ops: list[str] = []
        self.lost: set[int] = set()
        self.ended = False
        self.task = asyncio.create_task(self.run(root))

    async def run(self, root):
        try:
            await remote_ble.edge_session(self.edge_reader, self.emit, lambda *_: self.device, root)
        finally:
            self.returncode = 0
            self.end()

    def write(self, data: bytes) -> None:
        message = json.loads(data)
        self.ops.append(message["op"])
        if message["op"] == "arm":
            if self.on_arm == "lose":
                self.lost.add(message["id"])
            elif self.on_arm == "refuse":
                self.device.connected = False
        self.edge_reader.feed_data(data)
        if message["op"] == "arm" and self.on_arm == "end":
            self.end()

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.edge_reader.feed_eof()

    def emit(self, item: dict) -> None:
        if not self.ended and item.get("id") not in self.lost:
            self.stdout.feed_data(json.dumps(item).encode() + b"\n")

    def end(self) -> None:
        if not self.ended:
            self.ended = True
            self.stdout.feed_eof()

    async def wait(self) -> int:
        await asyncio.gather(self.task, return_exceptions=True)
        return self.returncode

    def terminate(self) -> None:
        self.task.cancel()

    kill = terminate


@dataclass
class Stack:
    service: ControlService
    bridge: Bridge
    device: SimulatedTransport
    root: object
    processes: list = field(default_factory=list)

    def pump_ons(self) -> list[dict]:
        return [c for c in self.device.commands if _pump(c) == 1]

    def pump_offs(self) -> list[dict]:
        return [c for c in self.device.commands if _pump(c) == 0]

    def guard_log(self) -> list[dict]:
        path = self.root / remote_ble.GUARD_LOG
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(line) for line in lines if line.strip()]

    async def session(self) -> SSHTransport:
        """Wait for a live session the control service may use (not the halted one)."""
        async with asyncio.timeout(STACK_LIMIT):
            while not (
                self.bridge.connected and self.bridge.identity and not self.bridge.transport.halted
            ):
                await asyncio.sleep(0.01)
        return self.bridge.transport

    def manual(self, request_id: str = "run-1") -> ActionRequest:
        scope = RightScope(device_id="SIMULATED", channels=(Channel.PUMP,))
        right = self.service.grant(RightKind.MANUAL, scope, operator="alice")
        return ActionRequest(
            request_id=request_id, right_number=right, channel=Channel.PUMP, level=1, trigger="test"
        )


def _pump(command: dict) -> int | None:
    params = command.get("params", {})
    return params.get("O4", {}).get("mOnOff") if command["method"] == "setConfigField" else None


@pytest_asyncio.fixture
async def stack(settings, tmp_path, monkeypatch):
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", 0.3)  # an unanswered request times out fast
    made = []

    async def factory(on_arm: str) -> Stack:
        device, root = SimulatedTransport(), tmp_path / "edge"
        processes: list[EdgeProcess] = []

        def transport(config):
            async def spawn(*args, **kwargs):
                processes.append(EdgeProcess(device, root, on_arm))
                return processes[-1]

            return SSHTransport(config, spawn=spawn)

        clock = FakeClock()
        bridge = Bridge(settings, transport, clock=clock)
        bridge.request_timeout = 1.0
        bridge.readback_interval = 0.01
        await bridge.start()
        db = Database(tmp_path / "control.sqlite3")
        service = ControlService(bridge, db, clock, HOST)
        service.register_host()
        made.append(Stack(service, bridge, device, root, processes))
        await made[-1].session()
        await service.startup()  # halts the first session; the bridge connects a new one
        await made[-1].session()
        return made[-1]

    yield factory
    for item in made:
        await item.bridge.stop()
        item.service.db.close()


@pytest.mark.parametrize("on_arm", ["lose", "end"])
async def test_an_unanswered_ssh_arm_is_kept_and_the_edge_sends_it_when_the_session_ends(
    stack, on_arm
):
    rig = await stack(on_arm)
    first = await rig.session()

    with pytest.raises(Denied) as refused:
        async with asyncio.timeout(STACK_LIMIT):
            await rig.service.irrigate(rig.manual(), PUMP_SECONDS)

    assert (refused.value.code, refused.value.reason) == ("edge_guard", "edge_guard_unavailable")
    assert rig.pump_ons() == [] and rig.service.receipt("run-1") is None
    assert rig.service.guard._armed == (first, "run-1")  # the edge may hold it
    assert rig.service.guard.holds("run-1") is False

    second = await rig.session()  # the bridge closed the failed session: the edge sent it
    assert second is not first
    assert [(e["request_id"], e["sent"]) for e in rig.guard_log()] == [("run-1", True)]
    assert len(rig.pump_offs()) == 1
    assert [e["request_id"] for e in second.edge_events] == ["run-1"]

    async with asyncio.timeout(STACK_LIMIT):
        assert await rig.service.pump_off() is True
    assert rig.service.guard._armed is None  # forgotten: its session is gone
    assert "disarm" not in rig.processes[-1].ops


async def test_an_arm_the_edge_refuses_records_nothing(stack):
    rig = await stack("refuse")
    with pytest.raises(Denied) as refused:
        async with asyncio.timeout(STACK_LIMIT):
            await rig.service.irrigate(rig.manual(), PUMP_SECONDS)

    assert refused.value.reason == "edge_guard_unavailable"
    assert rig.pump_ons() == [] and rig.service.guard._armed is None
    await rig.session()
    assert rig.guard_log() == []  # the edge held nothing, so it sent nothing


async def test_an_answered_ssh_arm_runs_and_is_disarmed(stack):
    rig = await stack("answer")
    async with asyncio.timeout(STACK_LIMIT):
        record = await rig.service.irrigate(rig.manual(), PUMP_SECONDS)
    assert record.state is ActionState.CONFIRMED
    assert rig.processes[-1].ops.count("arm") == rig.processes[-1].ops.count("disarm") == 1
    assert rig.service.guard._armed is None and rig.guard_log() == []


# --- the guard, with the transport double ------------------------------------------------------


def lose_answer(edge, session_ends: bool) -> None:  # noqa: F811
    """The edge stores the pump-off; the transport reports that the answer never came."""

    async def arm(command, request_id):
        edge.calls.append(("arm", request_id))
        edge.session.armed = (command, request_id)
        if session_ends:  # as SSHTransport: a failed request ends the session
            edge.session.connected = False
        return PUMP_OFF_MAY_BE_ARMED

    edge.session.arm = arm


async def refused(edge, request_id: str = "run-1") -> None:  # noqa: F811
    right = edge.manual_right()
    async with asyncio.timeout(LIMIT):
        with pytest.raises(Denied) as error:
            await edge.service.irrigate(edge.pump(right, request_id), PUMP_SECONDS)
    assert (error.value.code, error.value.reason) == ("edge_guard", "edge_guard_unavailable")
    assert edge.pump_writes() == [] and edge.service.receipt(request_id) is None
    assert edge.service.guard.holds(request_id) is False  # it may never switch the pump on


async def test_a_kept_pump_off_whose_session_ended_is_forgotten_not_disarmed(edge):  # noqa: F811
    old = edge.session
    lose_answer(edge, session_ends=True)
    await refused(edge)
    assert edge.service.guard._armed == (old, "run-1")

    new = await edge.reconnect(fired=[{"request_id": old.fire(), "at": 1.0, "sent": True}])
    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True

    assert edge.service.guard._armed is None
    assert ("disarm",) not in edge.calls and new.armed is None
    assert edge.control_events(LEFT_ARMED) == []


async def test_a_kept_pump_off_on_a_live_session_is_disarmed_by_the_next_pump_off(
    edge,  # noqa: F811
):
    """Any transport whose session outlives the lost answer: the guard asks the edge to drop it."""
    lose_answer(edge, session_ends=False)
    await refused(edge)
    assert edge.session.armed is not None

    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True

    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None
    assert edge.control_events(LEFT_ARMED) == []


async def test_the_next_run_with_a_confirmed_off_also_disarms(edge):  # noqa: F811
    """A pin only: the next run's own arm replaces the record, so this held before the change."""
    arm = edge.session.arm
    lose_answer(edge, session_ends=False)
    await refused(edge)

    edge.session.arm = arm
    async with asyncio.timeout(LIMIT):
        record = await edge.service.irrigate(edge.pump(edge.manual_right(), "run-2"), PUMP_SECONDS)

    assert record.state is ActionState.CONFIRMED
    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None


async def test_a_cancelled_arm_keeps_the_pump_off_but_never_holds_it(edge):  # noqa: F811
    stored, never = asyncio.Event(), asyncio.Event()

    async def arm_and_hang(command, request_id):
        edge.calls.append(("arm", request_id))
        edge.session.armed = (command, request_id)
        stored.set()
        await never.wait()

    edge.session.arm = arm_and_hang
    caller = asyncio.create_task(edge.service.irrigate(edge.pump(edge.manual_right()), 1))
    async with asyncio.timeout(LIMIT):
        await stored.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

    assert edge.service.guard.holds("run-1") is False
    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True
    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None


def fail_once(owner, name: str, error: Exception, first=None) -> None:
    """The next call of ``owner.name`` (with first argument ``first``, when given) raises."""
    original = getattr(owner, name)

    def failing(*args, **kwargs):
        if first is not None and args[:1] != (first,):
            return original(*args, **kwargs)
        setattr(owner, name, original)  # only this one call fails
        raise error

    setattr(owner, name, failing)


@pytest.mark.parametrize(
    "where",
    ["configuration", "command", "transport"],
    ids=["configuration", "command", "transport_raises"],
)
async def test_a_failure_with_no_request_written_leaves_nothing_on_record(
    edge,  # noqa: F811
    where,
):
    if where == "configuration":
        configuration = edge.bridge.configuration

        async def unreadable():
            edge.bridge.configuration = configuration
            raise remote_ble.NotSent("the live configuration could not be read")

        edge.bridge.configuration = unreadable
    elif where == "command":
        # the pump-off command itself (the configuration read builds a getConfigFile one)
        error = TypeError("the command could not be built")
        fail_once(edge.bridge, "command", error, first="setConfigField")
    else:
        fail_once(edge.session, "arm", OSError("the transport raised before writing"))

    await refused(edge)
    assert edge.service.guard._armed is None

    async with asyncio.timeout(LIMIT):
        assert await edge.service.pump_off() is True
    assert ("disarm",) not in edge.calls
