"""Exercise both ends of the actual stdio protocol, with no radio or network."""

import asyncio
import json
import os
import signal

import pytest

from growbridge import remote_ble
from growbridge.config import Settings
from growbridge.remote_ble import SSHTransport, edge_session
from growbridge.sim.device import SimulatedTransport
from growbridge.transport import BleakTransport, NativeTransport, make_transport

PUMP_ON = {"method": "setConfigField", "msgId": "on", "params": {"O4": {"mOnOff": 1}}}
PUMP_OFF = {"method": "setConfigField", "msgId": "off", "params": {"O4": {"mOnOff": 0}}}


class Radio:
    def __init__(self, device, data_dir):
        self.connected = False
        self.closed = False
        self.halted = False
        self.commands = []
        self.confirm = True

    async def connect(self, callback):
        self.connected = True
        callback(b"sample-packet")

    async def send(self, command):
        # A real radio cannot write once halted or closed: a late pump-off would fail here.
        if self.closed or self.halted:
            raise ConnectionError("radio already stopped")
        self.commands.append(command)

    async def halt(self):
        self.halted = True
        if self.confirm:
            self.connected = False
        return self.confirm

    async def close(self):
        self.connected = False
        self.closed = True


class Pipe:
    def __init__(self, reader):
        self.reader = reader

    def write(self, data):
        self.reader.feed_data(data)

    async def drain(self):
        pass

    def close(self):
        self.reader.feed_eof()


class Process:
    def __init__(self, root):
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.edge_reader = asyncio.StreamReader()
        self.stdin = Pipe(self.edge_reader)
        self.radio = None
        self.root = root
        self.task = asyncio.create_task(self.run())

    async def run(self):
        def make(*args):
            self.radio = Radio(*args)
            return self.radio

        try:
            await edge_session(self.edge_reader, self.emit, make, self.root)
        finally:
            self.returncode = 0
            self.stdout.feed_eof()

    def emit(self, item):
        self.stdout.feed_data(json.dumps(item).encode() + b"\n")

    async def wait(self):
        await self.task
        return self.returncode

    def terminate(self):
        self.task.cancel()

    kill = terminate


class RecordingPipe(Pipe):
    def __init__(self, reader, ops):
        super().__init__(reader)
        self.ops = ops

    def write(self, data):
        self.ops.append(json.loads(data)["op"])
        super().write(data)


class OldEdgeProcess(Process):
    """An edge from before protocol 2: its replies carry no protocol; it records every op."""

    def __init__(self, root):
        super().__init__(root)
        self.ops = []
        self.stdin = RecordingPipe(self.edge_reader, self.ops)

    def emit(self, item):
        new = ("protocol", "fired", "fired_total")
        old = {key: value for key, value in item.items() if key not in new}
        super().emit(old)


def spawner(process):
    async def spawn(*args, **kwargs):
        return process

    return spawn


def guard_events(root):
    path = root / "edge-guard.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def feed(reader, *messages):
    for message in messages:
        reader.feed_data(json.dumps(message).encode() + b"\n")


CONNECT = {"op": "connect", "id": 1, "device": "AA"}
ARM = {"op": "arm", "id": 2, "command": PUMP_OFF, "request_id": "req-1"}


@pytest.fixture
def config(tmp_path):
    return Settings(
        device="AA:BB:CC:DD:EE:FF",
        token="x" * 32,
        data_dir=tmp_path,
        ble_ssh_host="pi@edge.example",
        ble_ssh_python="/home/user/edge/.venv/bin/python",
        ble_ssh_identity=tmp_path / "key",
        ble_ssh_known_hosts=tmp_path / "known_hosts",
    )


async def test_packet_forwarding_write_ack_and_confirmed_halt(config, tmp_path):
    process = Process(tmp_path)

    async def spawn(*args, **kwargs):
        return process

    transport = SSHTransport(config, spawn=spawn)
    packets = []
    await transport.connect(packets.append)
    assert transport.connected
    assert packets == [b"sample-packet"]
    command = {"method": "getDevSta", "msgId": "one"}
    await transport.send(command)
    assert process.radio.commands == [command]
    assert await transport.halt() is True
    assert await transport.halt() is True
    with pytest.raises(ConnectionError):
        await transport.send(command)
    await transport.close()
    assert process.radio.closed


async def test_disconnected_ssh_is_not_a_halt_confirmation(config, tmp_path):
    process = Process(tmp_path)

    async def spawn(*args, **kwargs):
        return process

    transport = SSHTransport(config, spawn=spawn)
    await transport.connect(lambda data: None)
    process.stdin.close()  # abrupt upstream EOF, rather than the halt protocol
    await process.wait()
    assert process.radio.closed
    assert await transport.halt() is False
    await transport.close()


async def test_device_refusing_disconnect_cannot_confirm_halt(config, tmp_path):
    process = Process(tmp_path)

    async def spawn(*args, **kwargs):
        return process

    transport = SSHTransport(config, spawn=spawn)
    await transport.connect(lambda data: None)
    process.radio.confirm = False
    assert await transport.halt() is False
    await transport.close()


async def test_idle_edge_closes_radio_and_rejects_concurrent_owner(tmp_path):
    reader = asyncio.StreamReader()
    reader.feed_data(b'{"op":"connect","id":1,"device":"AA"}\n')
    radio = Radio("AA", tmp_path)
    ready = asyncio.Event()

    def emit(message):
        if message.get("id") == 1:
            ready.set()

    first = asyncio.create_task(
        edge_session(reader, emit, lambda *args: radio, tmp_path, idle_seconds=0.05)
    )
    await ready.wait()
    second_messages = []
    await edge_session(
        asyncio.StreamReader(), second_messages.append, lambda *args: radio, tmp_path
    )
    assert second_messages[0]["ok"] is False
    await first
    assert radio.closed


async def test_failed_write_drops_later_queued_commands(tmp_path):
    class BrokenRadio(Radio):
        async def send(self, command):
            self.commands.append(command)
            raise ConnectionError("radio lost")

    radio = BrokenRadio("AA", tmp_path)
    reader = asyncio.StreamReader()
    for message in (
        {"op": "connect", "id": 1, "device": "AA"},
        {"op": "send", "id": 2, "command": {"msgId": "first"}},
        {"op": "send", "id": 3, "command": {"msgId": "must-not-run"}},
    ):
        reader.feed_data(json.dumps(message).encode() + b"\n")
    await edge_session(reader, lambda item: None, lambda *args: radio, tmp_path)
    assert radio.commands == [{"msgId": "first"}]
    assert radio.closed


def test_ssh_backend_and_host_key_enforcement(config):
    transport = make_transport(config)
    assert isinstance(transport, SSHTransport)
    args = transport.argv()
    assert "StrictHostKeyChecking=yes" in args
    assert "BatchMode=yes" in args
    assert "ForwardAgent=no" in args
    assert str(config.ble_ssh_identity) in args
    config.ble_ssh_host = ""
    # The local Linux backend remains available; this test runs on macOS too.
    from unittest.mock import patch

    with patch("growbridge.transport.sys.platform", "linux"):
        assert isinstance(make_transport(config), BleakTransport)


def test_remote_python_must_be_absolute(config):
    with pytest.raises(ValueError, match="absolute"):
        Settings(**(config.model_dump() | {"ble_ssh_python": "python3"}))


async def test_armed_command_is_sent_when_the_session_ends(config, tmp_path):
    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    assert transport.protocol == remote_ble.EDGE_PROTOCOL == 2
    assert await transport.arm(PUMP_OFF, "req-1") is True
    await transport.send(PUMP_ON)
    assert process.radio.commands == [PUMP_ON]  # arming writes nothing to the radio
    process.stdin.close()  # the server vanishes mid-run
    await process.wait()
    # Radio refuses writes after close, so this proves the pump-off went first.
    assert process.radio.commands == [PUMP_ON, PUMP_OFF]
    assert process.radio.closed
    [event] = guard_events(tmp_path)
    assert event == {"at": event["at"], "request_id": "req-1", "sent": True, "error": None}
    assert isinstance(event["at"], float)
    await transport.close()


async def test_disarmed_session_sends_nothing_on_end(config, tmp_path):
    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    assert await transport.arm(PUMP_OFF, "req-1") is True
    assert await transport.disarm() is True
    process.stdin.close()
    await process.wait()
    assert process.radio.commands == []
    assert process.radio.closed
    assert guard_events(tmp_path) == []
    await transport.close()


async def test_idle_timeout_also_fires_the_armed_command(tmp_path):
    radio = Radio("AA", tmp_path)
    reader = asyncio.StreamReader()
    feed(reader, CONNECT, ARM)  # then silence: no EOF, no heartbeat
    replies = []
    await edge_session(reader, replies.append, lambda *args: radio, tmp_path, idle_seconds=0.05)
    assert [reply["ok"] for reply in replies if "id" in reply] == [True, True]
    assert radio.commands == [PUMP_OFF]
    assert radio.closed
    [event] = guard_events(tmp_path)
    assert (event["request_id"], event["sent"], event["error"]) == ("req-1", True, None)


async def test_fired_events_are_reported_on_next_connect_and_cleared_by_ack(config, tmp_path):
    first = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(first))
    await transport.connect(lambda data: None)
    assert transport.edge_events == ()
    assert await transport.arm(PUMP_OFF, "req-1") is True
    first.stdin.close()
    await first.wait()
    await transport.close()

    second = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(second))
    await transport.connect(lambda data: None)
    [event] = transport.edge_events
    assert (event["request_id"], event["sent"], event["error"]) == ("req-1", True, None)
    assert event == guard_events(tmp_path)[0]
    await transport.ack_events()
    assert transport.edge_events == ()
    assert guard_events(tmp_path) == []
    assert transport.connected
    await transport.close()

    third = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(third))
    await transport.connect(lambda data: None)
    assert transport.edge_events == ()
    await transport.close()


async def test_old_edge_without_protocol_is_never_sent_arm(config, tmp_path):
    process = OldEdgeProcess(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    assert transport.protocol == 1
    assert await transport.arm(PUMP_OFF, "req-1") is False
    assert await transport.disarm() is True  # nothing can be armed on an old edge
    await transport.ack_events()
    assert transport.connected
    await transport.send(PUMP_ON)
    assert process.radio.commands == [PUMP_ON]
    assert not {"arm", "disarm", "ack"} & set(process.ops)
    await transport.close()


async def test_local_transports_need_no_guard(config, tmp_path):
    simulator = SimulatedTransport()
    for transport in (
        NativeTransport("AA", tmp_path, run_root=tmp_path),
        BleakTransport("AA", tmp_path),
        simulator,
    ):
        assert transport.guard_required is False
        assert await transport.arm(PUMP_OFF, "req-1") is True
        assert await transport.disarm() is True
        assert transport.edge_events == ()
        assert await transport.ack_events() is None
    assert simulator.commands == []
    assert SSHTransport(config).guard_required is True


async def test_halt_fires_the_armed_command_before_the_radio_stops(config, tmp_path):
    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    assert await transport.arm(PUMP_OFF, "req-1") is True
    assert await transport.halt() is True
    # Radio refuses writes once halted, so this proves the pump-off went first.
    assert process.radio.commands == [PUMP_OFF]
    assert [event["sent"] for event in guard_events(tmp_path)] == [True]
    await transport.close()


class ArmPipe(Pipe):
    """The server's end of stdin: an arm line reaches the edge, then ``process.on_arm`` acts."""

    def __init__(self, process):
        super().__init__(process.edge_reader)
        self.process = process

    def write(self, data):
        op, ident = json.loads(data)["op"], json.loads(data)["id"]
        if op == "arm" and self.process.on_arm == "lose":
            self.process.lost.add(ident)
        if op == "arm" and self.process.on_arm == "refuse":
            self.process.radio.connected = False  # the edge answers an error, stores nothing
        super().write(data)
        if op == "arm" and self.process.on_arm == "end":
            self.process.end()


class ArmProcess(Process):
    """The edge takes the arm line, and its answer is lost ("lose"), or the server's reader ends
    before it ("end"); or the edge refuses it ("refuse")."""

    def __init__(self, root, on_arm):
        self.on_arm, self.lost, self.ended = on_arm, set(), False
        super().__init__(root)
        self.stdin = ArmPipe(self)

    def emit(self, item):
        if not self.ended and item.get("id") not in self.lost:
            super().emit(item)

    def end(self):
        if not self.ended:
            self.ended = True
            self.stdout.feed_eof()


@pytest.mark.parametrize("on_arm", ["lose", "end"])
async def test_a_written_arm_without_an_answer_may_be_armed(config, tmp_path, monkeypatch, on_arm):
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", 0.2)
    process = ArmProcess(tmp_path, on_arm)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)

    assert await transport.arm(PUMP_OFF, "req-1") == remote_ble.MAY_BE_ARMED
    assert not transport.connected  # the session is over: the edge sends what it holds
    await transport.close()
    await process.wait()
    assert process.radio.commands == [PUMP_OFF]
    assert [(e["request_id"], e["sent"]) for e in guard_events(tmp_path)] == [("req-1", True)]


async def test_an_arm_whose_pipe_breaks_after_the_write_may_be_armed(config, tmp_path):
    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)

    async def broken():
        raise BrokenPipeError("the SSH pipe broke")

    process.stdin.drain = broken  # the arm line is already with the edge
    assert await transport.arm(PUMP_OFF, "req-1") == remote_ble.MAY_BE_ARMED
    assert not transport.connected
    process.stdin.close()
    await process.wait()
    assert process.radio.commands == [PUMP_OFF]
    await transport.close()


async def test_an_arm_never_written_or_refused_is_not_armed(config, tmp_path):
    process = ArmProcess(tmp_path, "refuse")
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    assert await transport.arm(PUMP_OFF, "req-1") is False  # ok: false from the edge
    await transport.close()
    await process.wait()
    assert process.radio.commands == [] and guard_events(tmp_path) == []

    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    transport.connected = False  # the write path is closed
    assert await transport.arm(PUMP_OFF, "req-2") is False
    transport.connected, process.returncode = True, 1  # the process is gone
    assert await transport.arm(PUMP_OFF, "req-3") is False
    process.returncode = None
    process.stdin.close()
    await process.wait()
    assert guard_events(tmp_path) == []  # nothing reached the edge to send
    await transport.close()


UNREADABLE = {
    "garbled": b"{not json\n",
    "non-utf-8": b'{"id": 2, "ok": true, "note": "\xff\xfe"}\n',
    "over-limit": b"x" * (2**16 + 10) + b"\n",
    # valid JSON, but not a reply the server can read
    "number": b"42\n",
    "list": b"[1]\n",
    "string": b'"x"\n',
    "null": b"null\n",
    "packet-without-data": b'{"event": "packet"}\n',
    "packet-with-number-data": b'{"event": "packet", "data": 42}\n',
    "unhashable-id": b'{"id": [2], "ok": true}\n',
}


class UnreadablePipe(ArmPipe):
    """The edge takes the arm line; the server's reader then gets an unreadable line instead
    of the answer."""

    def write(self, data):
        super().write(data)
        if json.loads(data)["op"] == "arm":
            self.process.stdout.feed_data(UNREADABLE[self.process.reply])


@pytest.mark.parametrize("reply", sorted(UNREADABLE))
async def test_a_written_arm_with_an_unreadable_reply_may_be_armed(config, tmp_path, caplog, reply):
    caplog.set_level("WARNING", logger="growbridge.remote_ble")
    process = ArmProcess(tmp_path, "lose")
    process.reply = reply
    process.stdin = UnreadablePipe(process)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)

    assert await transport.arm(PUMP_OFF, "req-1") == remote_ble.MAY_BE_ARMED
    assert not transport.connected
    # the reader ended on its own path, not on an exception nobody retrieves
    await asyncio.wait_for(asyncio.shield(transport.reader_task), 1)
    assert transport.reader_task.exception() is None
    messages = [r.getMessage() for r in caplog.records]
    # the pending arm got the unreadable-reply error, not "connection ended"
    assert any("ConnectionError: Edge sent an unreadable reply" in m for m in messages)
    assert sum(m.startswith("Edge sent an unreadable reply") for m in messages) == 1
    assert not any("Packet callback failed" in m for m in messages)
    process.stdin.close()  # the session ends: the edge sends what it holds
    await process.wait()
    assert process.radio.commands == [PUMP_OFF]
    await transport.close()


# NotSent and EdgeRefused would read as "not armed" if they reached the pending arm unchanged
@pytest.mark.parametrize(
    "error", [ValueError, OSError, KeyError, remote_ble.NotSent, remote_ble.EdgeRefused]
)
async def test_a_packet_callback_error_is_not_an_unreadable_reply(config, tmp_path, caplog, error):
    caplog.set_level("WARNING", logger="growbridge.remote_ble")
    process = ArmProcess(tmp_path, "lose")
    transport = SSHTransport(config, spawn=spawner(process))

    def callback(packet):
        if packet == b"bad":
            raise error("boom")

    await transport.connect(callback)
    arming = asyncio.create_task(transport.arm(PUMP_OFF, "req-1"))
    while not process.lost:  # until the arm line is written
        await asyncio.sleep(0)
    process.emit({"event": "packet", "data": b"bad".hex()})

    assert await arming == remote_ble.MAY_BE_ARMED
    assert not transport.connected
    await asyncio.wait_for(asyncio.shield(transport.reader_task), 1)  # ended without raising
    [record] = [r for r in caplog.records if r.getMessage().startswith("Packet callback failed")]
    assert record.exc_info[0] is error  # the traceback is in the log
    messages = [r.getMessage() for r in caplog.records]
    assert any("ConnectionError: Packet callback failed" in m for m in messages)
    assert not any("unreadable reply" in m for m in messages)
    process.stdin.close()  # the session ends: the edge sends what it holds
    await process.wait()
    assert process.radio.commands == [PUMP_OFF]
    await transport.close()


@pytest.mark.parametrize("bad", ["unserialisable", "circular"])
async def test_an_arm_that_cannot_be_serialised_is_not_armed(config, tmp_path, bad):
    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    command = {"method": "setConfigField", "params": object()}
    if bad == "circular":
        command = dict(PUMP_OFF)
        command["self"] = command

    assert await transport.arm(command, "req-1") is False
    process.stdin.close()
    await process.wait()
    assert process.radio.commands == [] and guard_events(tmp_path) == []
    await transport.close()


def test_the_may_be_armed_value_is_the_one_the_server_reads():
    from growbridge.ports import PUMP_OFF_MAY_BE_ARMED

    assert remote_ble.MAY_BE_ARMED == PUMP_OFF_MAY_BE_ARMED


async def test_failed_pump_off_is_still_recorded(tmp_path):
    class DeadRadio(Radio):
        async def send(self, command):
            raise ConnectionError("radio lost")

    radio = DeadRadio("AA", tmp_path)
    reader = asyncio.StreamReader()
    feed(reader, CONNECT, ARM)
    reader.feed_eof()
    await edge_session(reader, lambda item: None, lambda *args: radio, tmp_path)
    assert radio.closed
    [event] = guard_events(tmp_path)
    assert event["sent"] is False
    assert event["error"] == "ConnectionError: radio lost"


async def test_termination_signal_still_fires_the_armed_command(tmp_path):
    radio = Radio("AA", tmp_path)
    reader = asyncio.StreamReader()
    feed(reader, CONNECT, ARM)
    armed = asyncio.Event()

    def emit(message):
        if message.get("id") == ARM["id"]:
            armed.set()

    session = edge_session(reader, emit, lambda *args: radio, tmp_path)
    running = asyncio.create_task(remote_ble.run_until_signalled(session))
    await armed.wait()
    os.kill(os.getpid(), signal.SIGTERM)  # e.g. logind ending the SSH session's processes
    await running
    assert radio.commands == [PUMP_OFF]
    assert radio.closed
    assert [event["sent"] for event in guard_events(tmp_path)] == [True]


class SlowRadio(Radio):
    """A pump-off that takes a few GATT writes: signals can land while it is being sent."""

    seconds = 0.3

    def __init__(self, device, data_dir):
        super().__init__(device, data_dir)
        self.sending = asyncio.Event()

    async def send(self, command):
        self.sending.set()
        await asyncio.sleep(self.seconds)
        await super().send(command)


async def signalled_session(radio, tmp_path, *messages, idle_seconds=remote_ble.EDGE_IDLE_SECONDS):
    """Start a session under the signal handlers; return it once ``messages`` are answered."""
    reader = asyncio.StreamReader()
    feed(reader, *messages)
    answered = asyncio.Event()

    def emit(message):
        if message.get("id") == ARM["id"]:
            answered.set()

    session = edge_session(reader, emit, lambda *args: radio, tmp_path, idle_seconds=idle_seconds)
    running = asyncio.create_task(remote_ble.run_until_signalled(session))
    await answered.wait()
    return running


async def test_second_signal_during_the_pump_off_does_not_abort_it(tmp_path):
    radio = SlowRadio("AA", tmp_path)
    running = await signalled_session(radio, tmp_path, CONNECT, ARM)
    os.kill(os.getpid(), signal.SIGTERM)
    await radio.sending.wait()  # the session is ending and the pump-off is being written
    await asyncio.sleep(0.05)
    os.kill(os.getpid(), signal.SIGHUP)
    await running
    assert radio.commands == [PUMP_OFF]
    assert [(event["sent"], event["error"]) for event in guard_events(tmp_path)] == [(True, None)]
    assert radio.closed


async def test_signal_during_the_halt_pump_off_does_not_abort_it(tmp_path):
    radio = SlowRadio("AA", tmp_path)
    running = await signalled_session(radio, tmp_path, CONNECT, ARM, {"op": "halt", "id": 3})
    await radio.sending.wait()  # the halt op is sending the pump-off before it halts
    os.kill(os.getpid(), signal.SIGTERM)
    await running
    assert radio.commands == [PUMP_OFF]
    assert [(event["sent"], event["error"]) for event in guard_events(tmp_path)] == [(True, None)]
    assert radio.closed


async def test_signal_during_the_idle_pump_off_does_not_abort_it(tmp_path):
    radio = SlowRadio("AA", tmp_path)
    running = await signalled_session(radio, tmp_path, CONNECT, ARM, idle_seconds=0.05)
    await radio.sending.wait()  # the idle timeout ended the session; the pump-off is going out
    os.kill(os.getpid(), signal.SIGTERM)
    await running
    assert radio.commands == [PUMP_OFF]
    assert [(event["sent"], event["error"]) for event in guard_events(tmp_path)] == [(True, None)]
    assert radio.closed


async def test_pump_off_wait_is_still_bounded_after_a_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_ble, "EDGE_SEND_SECONDS", 0.2)
    radio = SlowRadio("AA", tmp_path)
    radio.seconds = 3600  # a write that never completes
    running = await signalled_session(radio, tmp_path, CONNECT, ARM)
    os.kill(os.getpid(), signal.SIGTERM)
    await radio.sending.wait()
    os.kill(os.getpid(), signal.SIGHUP)
    await asyncio.wait_for(running, 5)
    assert radio.commands == []
    [event] = guard_events(tmp_path)
    assert event["sent"] is False
    assert event["error"].startswith("TimeoutError")
    assert radio.closed


def queue_guard_events(root, count, *, error="TimeoutError: not sent within 13 s"):
    """Fill the edge's guard log with ``count`` events, the way EdgeGuard writes them."""
    events = (
        {"at": 1_700_000_000.0 + n, "request_id": f"req-{n:05d}", "sent": False, "error": error}
        for n in range(count)
    )
    lines = (json.dumps(event) for event in events)
    (root / "edge-guard.jsonl").write_text("".join(f"{line}\n" for line in lines))


async def drain_guard_log(config, root):
    """Connect and ack until the edge reports no more events; the request ids seen, in order."""
    seen = []
    for _ in range(100):
        process = Process(root)
        transport = SSHTransport(config, spawn=spawner(process))
        await transport.connect(lambda data: None)
        reported = [event["request_id"] for event in transport.edge_events]
        await transport.ack_events()
        await transport.close()
        if not reported:
            return seen
        seen += reported
    raise AssertionError("the guard log never drained")


async def test_a_long_guard_backlog_still_connects_and_drains_over_sessions(config, tmp_path):
    queue_guard_events(tmp_path, 1200)
    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)  # the reply line stays under the 64 KiB limit
    assert transport.connected
    assert len(transport.edge_events) == remote_ble.EDGE_FIRED_LIMIT
    assert transport.edge_events[0]["request_id"] == "req-00000"
    await transport.ack_events()  # forgets only the events it reported
    assert len(guard_events(tmp_path)) == 1200 - remote_ble.EDGE_FIRED_LIMIT
    await transport.close()
    rest = await drain_guard_log(config, tmp_path)
    assert rest == [f"req-{n:05d}" for n in range(remote_ble.EDGE_FIRED_LIMIT, 1200)]
    assert guard_events(tmp_path) == []


async def test_long_guard_events_still_fit_one_connect_reply(config, tmp_path):
    queue_guard_events(tmp_path, 300, error="OSError: " + "x" * 5000)
    seen = await drain_guard_log(config, tmp_path)
    assert seen == [f"req-{n:05d}" for n in range(300)]


async def test_a_torn_last_line_does_not_swallow_the_next_event(tmp_path):
    (tmp_path / "edge-guard.jsonl").write_text('{"at": 1700000000.0, "request_id": "req-to')
    radio = Radio("AA", tmp_path)
    reader = asyncio.StreamReader()
    feed(reader, CONNECT, ARM)
    reader.feed_eof()
    await edge_session(reader, lambda item: None, lambda *args: radio, tmp_path)
    text = (tmp_path / "edge-guard.jsonl").read_text()
    torn, fired = [remote_ble._logged_event(line) for line in text.splitlines() if line.strip()]
    assert torn["error"].startswith("Unreadable")
    assert (fired["request_id"], fired["sent"], fired["error"]) == ("req-1", True, None)


async def test_connect_logs_the_edge_protocol_and_the_fired_events(config, tmp_path, caplog):
    queue_guard_events(tmp_path, 3)
    caplog.set_level("INFO", logger="growbridge.remote_ble")
    process = Process(tmp_path)
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(lambda data: None)
    await transport.close()
    old = OldEdgeProcess(tmp_path)
    transport = SSHTransport(config, spawn=spawner(old))
    await transport.connect(lambda data: None)
    await transport.close()
    lines = [r.getMessage() for r in caplog.records if r.message.startswith("Edge connected")]
    assert lines == [
        "Edge connected: protocol 2, 3 guard event(s) received of 3 logged",
        "Edge connected: protocol 1, no edge pump-off guard",
    ]
