"""A stop that cuts off the close of an SSH session: wherever the close waits, stdin is closed, ssh
gets a SIGTERM, the reader ends, no further write goes out and the halt does not read as confirmed.

The bridge's task is cancelled twice: the first cancel starts the close, the second cuts it off.
"""

import asyncio
import json

import pytest
from test_transport_cancel import HeldProcess, settle
from test_transport_ssh import PUMP_OFF, PUMP_ON
from test_transport_ssh import config as config  # the shared fixture

from growbridge.remote_ble import SSHTransport
from growbridge.service import Bridge

LIMIT = 10.0  # real seconds before a test that hangs fails


class Ssh(HeldProcess):
    """An ssh that ends only when told to; its edge answers only the ops in ``answered``. It is
    its own stdin."""

    def __init__(self, *answered):
        super().__init__()
        self.answered = answered
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.ops = []
        self.closed = False

    def write(self, data):
        assert not self.closed, "written after the end of stdin"
        request = json.loads(data)
        self.ops.append(request["op"])
        if request["op"] in self.answered:
            reply = {"id": request["id"], "ok": True, "protocol": 2, "confirmed": True}
            self.stdout.feed_data(json.dumps(reply).encode() + b"\n")

    async def drain(self):
        pass

    def close(self):
        self.closed = True


def spawner(ssh, spawned=None):
    async def spawn(*_args, **_kwargs):
        if spawned is not None:
            spawned.append(ssh)
        return ssh

    return spawn


async def linked(config, ssh):
    transport = SSHTransport(config, spawn=spawner(ssh))
    await transport.connect(lambda _packet: None)
    return transport


async def closing_after_one_cancel(transport):
    """A task in ``transport.close()`` the way the bridge's is at a stop."""

    async def run():
        try:
            await asyncio.Event().wait()
        finally:
            await transport.close()

    task = asyncio.create_task(run())
    await asyncio.sleep(0)
    task.cancel()
    await settle(lambda: transport.halted)
    return task


async def cut_off(task):
    async with asyncio.timeout(LIMIT):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def assert_ended(transport, ssh, ops):
    async with asyncio.timeout(LIMIT):
        await asyncio.wait({transport.reader_task})
    assert ssh.closed and ssh.terminated.is_set()
    assert not transport.connected and transport.halted
    with pytest.raises(ConnectionError):
        await transport.send(PUMP_ON)
    assert ssh.ops == ops


async def test_cut_off_while_a_write_holds_the_lock(config):
    ssh = Ssh("connect")
    transport = await linked(config, ssh)
    sending = asyncio.create_task(transport.send(PUMP_OFF))
    queued = asyncio.create_task(transport.send(PUMP_ON))
    await settle(lambda: "send" in ssh.ops)
    closing = await closing_after_one_cancel(transport)
    assert transport.write_lock.locked() and "halt" not in ssh.ops

    await cut_off(closing)

    async with asyncio.timeout(LIMIT):
        ended = await asyncio.gather(sending, queued, return_exceptions=True)
    assert all(isinstance(error, ConnectionError) for error in ended)
    assert transport.confirmed is False
    await assert_ended(transport, ssh, ["connect", "send"])


async def test_cut_off_while_the_halt_has_no_answer(config):
    ssh = Ssh("connect")
    transport = await linked(config, ssh)
    closing = await closing_after_one_cancel(transport)
    await settle(lambda: "halt" in ssh.ops)

    await cut_off(closing)

    assert transport.confirmed is False
    await assert_ended(transport, ssh, ["connect", "halt"])


async def test_cut_off_while_ssh_does_not_exit(config):
    ssh = Ssh("connect", "halt")
    transport = await linked(config, ssh)
    closing = await closing_after_one_cancel(transport)
    await settle(ssh.waiting.is_set)

    await cut_off(closing)

    assert transport.confirmed is True  # the edge had answered by then: that evidence stays
    await assert_ended(transport, ssh, ["connect", "halt"])


async def test_cut_off_before_the_halt_was_reached(config):
    """The heartbeat has not ended yet; no write may go out after that either."""
    ssh = Ssh("connect")
    transport = await linked(config, ssh)
    closing = asyncio.create_task(transport.close())
    await asyncio.sleep(0)  # the close has cancelled the heartbeat and waits for it
    assert not transport.halted

    await cut_off(closing)

    await assert_ended(transport, ssh, ["connect"])


async def test_a_stop_cuts_off_the_close_before_a_reconnect(config):
    """The session was lost and the bridge is closing it when the stop comes: its first cancel
    lands in that close, and the bridge does not connect again."""
    ssh, spawned = Ssh("connect"), []
    bridge = Bridge(config, lambda settings: SSHTransport(settings, spawn=spawner(ssh, spawned)))
    # telemetry is there from the start, so that the bridge goes on to watch the link
    bridge.recover = lambda: asyncio.sleep(0)
    await bridge.start()
    await settle(lambda: bridge.connected)
    transport = bridge.transport
    bridge.identity, bridge.decoder.version = {"pid": "p", "uid": "u"}, 1
    async with asyncio.timeout(LIMIT):
        transport.connected = False
        while "halt" not in ssh.ops:
            await asyncio.sleep(0.01)
        bridge.close_within(LIMIT)
        await bridge.stop()

    assert spawned == [ssh] and transport.confirmed is False
    await assert_ended(transport, ssh, ["connect", "halt"])
