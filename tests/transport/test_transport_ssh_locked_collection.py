"""The real SSH transport ends its session when handling a packet fails; a locked collection
database must not be such a failure. No radio and no network: the edge is a fake process."""

import asyncio
import json
import sqlite3

from growbridge.config import Settings
from growbridge.protocol import encode
from growbridge.remote_ble import SSHTransport
from growbridge.service import Bridge

TEST_SECONDS = 20.0
IDENTITY = {"pid": "SYNTHETIC_DEVICE", "uid": "SYNTHETIC_USER", "code": 200}


class EdgeInput:
    """The server's end of stdin: every request is answered at once, as a healthy edge does."""

    def __init__(self, process):
        self.process = process

    def write(self, data):
        self.process.handle(json.loads(data))

    async def drain(self):
        pass

    def close(self):
        self.process.end()


class EdgeProcess:
    """The SSH process with an edge and its device behind it, as the transport sees them."""

    def __init__(self):
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stdin = EdgeInput(self)
        self.ended = asyncio.Event()

    def reply(self, item):
        self.stdout.feed_data(json.dumps(item).encode() + b"\n")

    def packets(self, message):
        for frame in encode({**IDENTITY, **message}):
            self.reply({"event": "packet", "data": frame.hex()})

    def handle(self, request):
        op = request["op"]
        extra = {"connect": {"protocol": 2, "fired": []}, "halt": {"confirmed": True}}
        self.reply({"id": request["id"], "ok": True, **extra.get(op, {})})
        if op == "connect":
            self.packets({"method": "getDevSta", "data": {"sensor": {"temp": 20.0}}})
        if op == "send":
            command = request["command"]
            answer = {"method": command["method"], "msgId": command["msgId"]}
            self.packets({**answer, "data": {"sensor": {"temp": 21.0}}})

    def end(self):
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()
            self.ended.set()

    async def wait(self):
        await self.ended.wait()
        return self.returncode

    terminate = kill = end


async def test_the_session_goes_on_and_answers_arrive_while_the_database_is_locked(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path,
        ble_ssh_host="pi@edge.example",
        ble_ssh_python="/opt/edge/bin/python",
    )
    processes = []

    async def spawn(*_args, **_kwargs):
        processes.append(EdgeProcess())
        return processes[-1]

    core = Bridge(settings, lambda configured: SSHTransport(configured, spawn=spawn))
    ready = asyncio.Event()
    recover = core.recover

    async def recovered():
        await recover()
        ready.set()

    core.recover = recovered
    await core.start()
    async with asyncio.timeout(TEST_SECONDS):
        await ready.wait()
    blocker = sqlite3.connect(core.store.path, isolation_level=None)
    try:
        before = blocker.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        blocker.execute("BEGIN IMMEDIATE")

        for _ in range(3):
            reply = await core.request("getDevSta")
            assert reply["data"]["sensor"]["temp"] == 21.0

        assert core.connected
        assert not core.transport.reader_task.done()
        assert len(processes) == 1  # the session it started with
        blocker.execute("ROLLBACK")
        await core.request("getDevSta")
        assert blocker.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == before + 4
    finally:
        blocker.close()
        await core.stop()
