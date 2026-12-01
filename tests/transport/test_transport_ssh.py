"""Exercise both ends of the actual stdio protocol, with no radio or network."""

import asyncio
import json

import pytest

from growbridge.config import Settings
from growbridge.remote_ble import SSHTransport, edge_session
from growbridge.transport import BleakTransport, make_transport


class Radio:
    def __init__(self, device, data_dir):
        self.connected = False
        self.closed = False
        self.commands = []
        self.confirm = True

    async def connect(self, callback):
        self.connected = True
        callback(b"sample-packet")

    async def send(self, command):
        self.commands.append(command)

    async def halt(self):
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
            await edge_session(
                self.edge_reader,
                lambda item: self.stdout.feed_data(json.dumps(item).encode() + b"\n"),
                make,
                self.root,
            )
        finally:
            self.returncode = 0
            self.stdout.feed_eof()

    async def wait(self):
        await self.task
        return self.returncode

    def terminate(self):
        self.task.cancel()

    kill = terminate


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
