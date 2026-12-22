"""A connect whose reader ends right behind the reply is a failed connect, not a live session."""

import asyncio

import pytest
from test_transport_ssh import (
    Process,
    guard_events,
    queue_guard_events,
    spawner,
)
from test_transport_ssh import config as config  # the shared fixture

from growbridge import remote_ble
from growbridge.remote_ble import SSHTransport
from growbridge.service import Bridge

BAD_PACKET = b"bad"
# What the server's reader finds already buffered behind the connect reply (None: end of stream).
BEHIND_THE_REPLY = {
    "stream-closed": None,
    "unreadable-line": b"not json\n",
    "packet-callback-error": b'{"event": "packet", "data": "%s"}\n' % BAD_PACKET.hex().encode(),
}


class EndingProcess(Process):
    """An edge whose connect reply is followed at once by something that ends the reader."""

    def __init__(self, root, behind):
        self.behind, self.ended = behind, False
        super().__init__(root)

    def emit(self, item):
        if self.ended:
            return
        super().emit(item)
        if "protocol" in item:
            if self.behind is None:
                self.ended = True
                self.stdout.feed_eof()
            else:
                self.stdout.feed_data(self.behind)


def callback(packet):
    if packet == BAD_PACKET:
        raise RuntimeError("boom")


@pytest.fixture(autouse=True)
def short_rpc(monkeypatch):
    # closing asks the edge to halt, and no reader is left to take its answer
    monkeypatch.setattr(remote_ble, "RPC_SECONDS", 0.05)


@pytest.mark.parametrize("behind", sorted(BEHIND_THE_REPLY))
async def test_connect_fails_when_the_reader_ended_behind_the_reply(
    config, tmp_path, caplog, behind
):
    caplog.set_level("INFO", logger="growbridge.remote_ble")
    process = EndingProcess(tmp_path, BEHIND_THE_REPLY[behind])
    transport = SSHTransport(config, spawn=spawner(process))
    try:
        with pytest.raises(ConnectionError, match="ended right after the connect reply"):
            await transport.connect(callback)

        assert transport.reader_task.done()
        assert not transport.connected
        assert transport.heartbeat_task is None
        assert not any(r.getMessage().startswith("Edge connected") for r in caplog.records)
    finally:
        await transport.close()
    assert not transport.connected
    assert process.returncode == 0
    assert process.radio.closed


@pytest.mark.parametrize("behind", sorted(BEHIND_THE_REPLY))
async def test_guard_events_of_a_failed_connect_are_reported_on_the_next(config, tmp_path, behind):
    queue_guard_events(tmp_path, 2)
    logged = guard_events(tmp_path)
    failed = SSHTransport(config, spawn=spawner(EndingProcess(tmp_path, BEHIND_THE_REPLY[behind])))
    try:
        with pytest.raises(ConnectionError):
            await failed.connect(callback)
        with pytest.raises(ConnectionError):
            await failed.ack_events()  # a failed session cannot make the edge forget them
    finally:
        await failed.close()
    assert guard_events(tmp_path) == logged

    following = SSHTransport(config, spawn=spawner(Process(tmp_path)))
    await following.connect(callback)
    assert list(following.edge_events) == logged
    await following.ack_events()
    assert guard_events(tmp_path) == []
    await following.close()


async def test_the_bridge_cleans_up_the_failed_connect_and_reconnects(config, tmp_path):
    queue_guard_events(tmp_path, 1)
    logged = guard_events(tmp_path)
    processes, transports = [], []

    async def spawn(*args, **kwargs):
        process = Process(tmp_path) if processes else EndingProcess(tmp_path, b"not json\n")
        processes.append(process)
        return process

    def factory(settings):
        transports.append(SSHTransport(settings, spawn=spawn))
        return transports[-1]

    bridge = Bridge(config, factory)
    await bridge.start()
    try:
        async with asyncio.timeout(5):
            while not processes or processes[0].returncode is None:
                await asyncio.sleep(0.01)
        # read before the reconnect, whose first packet replaces it
        assert "ended right after the connect reply" in bridge.last_error
        async with asyncio.timeout(5):
            while len(transports) < 2 or not transports[1].connected:
                await asyncio.sleep(0.01)
        failed, following = transports
        assert processes[0].radio.closed
        assert failed.reader_task.done()
        assert failed.heartbeat_task is None
        assert list(following.edge_events) == logged
    finally:
        await bridge.stop()
