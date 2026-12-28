"""Halting and closing an SSH session whose reader has ended: nobody is left to take the edge's
answer, so the server waits for none, reads the halt as not confirmed, and still asks for it."""

import asyncio

import pytest
from test_transport_ssh import PUMP_OFF, PUMP_ON, Process, RecordingPipe, guard_events, spawner
from test_transport_ssh import config as config  # the shared fixture

from growbridge import remote_ble
from growbridge.remote_ble import SSHTransport

AT_ONCE = 2.0  # far below RPC_SECONDS, which these tests leave as it is
BAD_PACKET = b"bad"
# What ends the server's reader while the edge itself is still alive (None: end of stream).
READER_ENDS = {
    "stream-closed": None,
    "unreadable-line": b"not json\n",
    "packet-callback-error": b'{"event": "packet", "data": "%s"}\n' % BAD_PACKET.hex().encode(),
}


class MutedProcess(Process):
    """A live edge whose ops are recorded and whose answers can stop reaching the server."""

    def __init__(self, root):
        super().__init__(root)
        self.ops = []
        self.muted = False
        self.stdin = RecordingPipe(self.edge_reader, self.ops)

    def emit(self, item):
        if not self.muted:
            super().emit(item)

    def end_reader(self, data):
        self.muted = True
        if data is None:
            self.stdout.feed_eof()
        else:
            self.stdout.feed_data(data)


def callback(packet):
    if packet == BAD_PACKET:
        raise RuntimeError("boom")


async def pumping(config, process):
    """A connected session in the middle of a pump run: the edge holds the pump-off."""
    transport = SSHTransport(config, spawn=spawner(process))
    await transport.connect(callback)
    assert await transport.arm(PUMP_OFF, "req-1") is True
    await transport.send(PUMP_ON)
    return transport


async def end_reader(transport, process, how):
    process.end_reader(READER_ENDS[how])
    async with asyncio.timeout(AT_ONCE):
        await asyncio.wait({transport.reader_task})


def assert_edge_stopped_safely(process, root):
    # The radio refuses writes once halted, so this proves the pump-off went first.
    assert process.radio.commands == [PUMP_ON, PUMP_OFF]
    assert process.radio.halted
    assert process.radio.closed
    [event] = guard_events(root)
    assert (event["request_id"], event["sent"], event["error"]) == ("req-1", True, None)


@pytest.mark.parametrize("how", sorted(READER_ENDS))
async def test_close_after_the_reader_ended_waits_for_no_answer(config, tmp_path, how):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    await end_reader(transport, process, how)

    async with asyncio.timeout(AT_ONCE):
        await transport.close()

    assert transport.confirmed is False
    assert not transport.connected
    assert process.returncode == 0
    assert process.ops == ["connect", "arm", "send", "halt"]
    assert_edge_stopped_safely(process, tmp_path)


@pytest.mark.parametrize("how", sorted(READER_ENDS))
async def test_halt_after_the_reader_ended_still_asks_the_edge_to_stop(config, tmp_path, how):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    await end_reader(transport, process, how)

    async with asyncio.timeout(AT_ONCE):
        assert await transport.halt() is False
        # A halt without a close leaves stdin open: only the request itself stops the edge now.
        await process.wait()

    assert transport.confirmed is False
    assert_edge_stopped_safely(process, tmp_path)
    assert await transport.halt() is False  # the edge being gone is no confirmation either
    await transport.close()


async def test_a_blocked_write_does_not_delay_the_close(config, tmp_path):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    blocked = asyncio.Event()

    async def drain():
        blocked.set()
        await asyncio.Event().wait()

    process.stdin.drain = drain
    sending = asyncio.create_task(transport.send(PUMP_ON))  # holds the write lock in drain
    await blocked.wait()
    try:
        await end_reader(transport, process, "stream-closed")
        async with asyncio.timeout(AT_ONCE):
            assert await transport.halt() is False
            await transport.close()
        assert not sending.done()
        assert process.radio.commands == [PUMP_ON, PUMP_ON, PUMP_OFF]
        assert process.radio.closed
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)


async def test_a_broken_pipe_after_the_reader_ended_is_not_confirmed(config, tmp_path):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    await end_reader(transport, process, "stream-closed")

    def write(data):
        raise BrokenPipeError("pipe closed")

    process.stdin.write = write
    async with asyncio.timeout(AT_ONCE):
        assert await transport.halt() is False
        await transport.close()
    assert transport.confirmed is False
    assert process.radio.commands == [PUMP_ON, PUMP_OFF]  # the end of stdin ends the session
    assert process.radio.closed


async def test_a_reader_that_ends_while_halt_waits_fails_it_at_once(config, tmp_path):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    process.muted = True  # the edge halts, but its answer never arrives
    halting = asyncio.create_task(transport.halt())
    async with asyncio.timeout(AT_ONCE):
        while "halt" not in process.ops:
            await asyncio.sleep(0)
        assert not halting.done()
        process.end_reader(None)
        assert await halting is False
        await transport.close()
    assert transport.confirmed is False
    assert_edge_stopped_safely(process, tmp_path)


async def test_a_reader_that_ends_while_halt_queues_behind_a_send_fails_both_at_once(
    config, tmp_path
):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    process.muted = True  # the next send reaches the edge, but its answer never arrives
    sending = asyncio.create_task(transport.send(PUMP_ON))
    async with asyncio.timeout(AT_ONCE):
        while process.ops.count("send") < 2:
            await asyncio.sleep(0)
        halting = asyncio.create_task(transport.halt())
        while not transport.halted:
            await asyncio.sleep(0)
        assert transport.write_lock.locked()  # the send holds it, so the halt is queued
        assert not halting.done()
        assert "halt" not in process.ops

        process.end_reader(None)

        assert await halting is False
        with pytest.raises(ConnectionError):
            await sending
        await process.wait()  # stdin is still open: the halt request ended the session
    assert transport.confirmed is False
    assert process.ops.count("halt") == 1
    # The radio refuses writes once halted, so this proves the pump-off went first.
    assert process.radio.commands == [PUMP_ON, PUMP_ON, PUMP_OFF]
    assert process.radio.halted
    await transport.close()


async def test_a_running_reader_still_waits_for_the_confirmation(config, tmp_path):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    release = asyncio.Event()
    radio_halt = process.radio.halt

    async def slow_halt():
        await release.wait()
        return await radio_halt()

    process.radio.halt = slow_halt
    halting = asyncio.create_task(transport.halt())
    await asyncio.sleep(0.05)
    assert not halting.done()
    release.set()
    async with asyncio.timeout(AT_ONCE):
        assert await halting is True
        await asyncio.wait({transport.reader_task})
        # The edge confirmed before the reader ended: that evidence stays.
        assert await transport.halt() is True
        await transport.close()
    assert process.ops.count("halt") == 1
    assert_edge_stopped_safely(process, tmp_path)


async def test_a_stop_during_the_close_after_the_reader_ended_still_cancels_it(
    config, tmp_path, monkeypatch
):
    process = MutedProcess(tmp_path)
    transport = await pumping(config, process)
    await end_reader(transport, process, "stream-closed")
    waiting, exited = asyncio.Event(), asyncio.Event()

    async def wait():
        waiting.set()
        await exited.wait()

    monkeypatch.setattr(process, "wait", wait)
    # A SIGTERM ends the server's own ssh. The program at the edge is not cancelled by it: it sees
    # the end of its input, after what it was already sent.
    monkeypatch.setattr(process, "terminate", process.stdin.close)
    monkeypatch.setattr(remote_ble, "CLOSE_SECONDS", 60)
    closing = asyncio.create_task(transport.close())
    async with asyncio.timeout(AT_ONCE):
        await waiting.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        await process.task
    assert_edge_stopped_safely(process, tmp_path)
