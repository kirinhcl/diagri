"""A stop that lands as a device step finishes must still cancel the step, on every Python.

On 3.11, ``asyncio.wait_for`` returns the result and drops the cancel when the awaited step ends
in the same event-loop pass. The task then runs on, and none of its later awaits is cancelled
either: a stopped pump run goes on to its hold, a stopped bridge reconnects. Each test ends the
step and cancels in one synchronous step, as a stop meeting it would. 3.12+ rebuilt
``wait_for`` on ``asyncio.timeout`` and passes these either way; 3.11 is the supported floor.
"""

import asyncio

import pytest

from growbridge import remote_ble
from growbridge.config import Settings
from growbridge.remote_ble import SSHTransport

PUMP_ON = {"method": "setConfigField", "msgId": "on", "params": {"O4": {"mOnOff": 1}}}


class Channel:
    """A child process's stdin. With ``hold``, each drain waits until the test ends it."""

    def __init__(self, hold=False):
        self.hold = hold
        self.flushing = None
        self.drained = 0

    def write(self, data):
        pass

    async def drain(self):
        if self.hold:
            self.flushing = asyncio.get_running_loop().create_future()
            await self.flushing
        self.drained += 1

    def close(self):
        pass


class HeldProcess:
    """A child process that exits only when the test says so; a SIGTERM is only noted."""

    def __init__(self, *, hold_drain=False):
        self.returncode = None
        self.stdin = Channel(hold_drain)
        self.waiting = asyncio.Event()
        self.terminated = asyncio.Event()
        self._exited = asyncio.Event()

    async def wait(self):
        self.waiting.set()
        await self._exited.wait()
        return self.returncode

    def exit(self):
        self.returncode = 0
        self._exited.set()

    def terminate(self):
        self.terminated.set()

    def kill(self):
        self.exit()


async def settle(reached):
    """Let the loop run until ``reached()`` holds; the steps here take only a few passes."""
    for _ in range(100):
        if reached():
            return
        await asyncio.sleep(0)
    raise AssertionError("the task never reached the step under test")


async def stopped(task, finish):
    """``finish`` the step ``task`` awaits and cancel ``task`` in one synchronous step, as a stop
    landing in the same loop pass would; return what the task ended with."""
    finish()
    task.cancel()
    (outcome,) = await asyncio.gather(task, return_exceptions=True)
    return outcome


def linked(process, tmp_path):
    """An SSHTransport connected over ``process``: no edge answers unless the test does."""
    settings = Settings(
        device="AA:BB:CC:DD:EE:FF",
        token="x" * 32,
        data_dir=tmp_path,
        ble_ssh_host="pi@edge.example",
        ble_ssh_python="/home/user/edge/.venv/bin/python",
        ble_ssh_identity=tmp_path / "key",
        ble_ssh_known_hosts=tmp_path / "known_hosts",
    )
    transport = SSHTransport(settings)
    transport.process = process
    transport.connected = True
    return transport


# --- the macOS helper transport ----------------------------------------------------------------


async def test_a_stop_that_meets_the_write_ack_still_cancels_the_native_send(make_native):
    # the pump-on's send: a dropped stop here lets the run go on to the reply and the hold
    transport = make_native()
    await transport.connect(lambda _: None)
    sending = asyncio.create_task(transport.send(PUMP_ON))
    await settle(lambda: "on" in transport.pending)
    written = {"event": "command_written", "msgId": "on"}
    outcome = await stopped(sending, lambda: transport._handle_event(written))
    assert isinstance(outcome, asyncio.CancelledError), outcome
    await transport.close()


async def test_a_stop_that_meets_the_helper_ready_still_cancels_the_native_connect(make_native):
    # Bridge.stop only cancels the bridge task: a dropped stop here and the bridge runs on
    spawned = asyncio.Event()

    async def spawn(*args, **kwargs):
        spawned.set()
        return HeldProcess()

    transport = make_native(spawn=spawn)
    connecting = asyncio.create_task(transport.connect(lambda _: None))
    await spawned.wait()  # connect now waits for the helper to say it takes commands
    transport._handle_event({"event": "connected"})
    ready = {"event": "command_mode_ready"}
    outcome = await stopped(connecting, lambda: transport._handle_event(ready))
    assert isinstance(outcome, asyncio.CancelledError), outcome
    await transport.close()


async def test_a_stop_that_meets_the_helper_exit_still_cancels_the_native_close(
    make_native, helper
):
    # the bridge closes the transport before it reconnects: a dropped stop there and it reconnects
    helper.exits_on_hangup = False  # it ends on SIGTERM; its process ends when the test says
    transport = make_native()
    await transport.connect(lambda _: None)
    process = helper.process
    reaped = process.wait
    waiting = asyncio.Event()

    async def wait():
        waiting.set()
        return await reaped()

    process.wait = wait
    closing = asyncio.create_task(transport.close())
    await waiting.wait()  # the halt is confirmed and close waits for the helper process
    outcome = await stopped(closing, process.finish)
    assert isinstance(outcome, asyncio.CancelledError), outcome
    transport.server.close()  # the cancelled close left the event channel open
    await transport.server.wait_closed()
    await helper.shutdown()


# --- the SSH edge transport (server side) ------------------------------------------------------


async def test_a_stop_that_meets_the_end_of_the_write_still_cancels_the_edge_call(tmp_path):
    process = HeldProcess(hold_drain=True)
    transport = linked(process, tmp_path)
    sending = asyncio.create_task(transport.send(PUMP_ON))
    await settle(lambda: process.stdin.flushing is not None)
    (reply,) = transport.pending.values()

    def drained():
        process.stdin.flushing.set_result(None)  # the write drains ...
        # ... with the reply already in, so a dropped stop shows as a finished send, not a wait
        reply.set_result({"ok": True})

    outcome = await stopped(sending, drained)
    assert isinstance(outcome, asyncio.CancelledError), outcome


async def test_a_stop_that_meets_the_edge_reply_still_cancels_the_edge_call(tmp_path):
    process = HeldProcess()
    transport = linked(process, tmp_path)
    sending = asyncio.create_task(transport.send(PUMP_ON))
    await settle(lambda: process.stdin.drained)  # the send now waits for the edge's reply
    (reply,) = transport.pending.values()
    outcome = await stopped(sending, lambda: reply.set_result({"ok": True}))
    assert isinstance(outcome, asyncio.CancelledError), outcome


@pytest.mark.parametrize("ends", ["at hangup", "at SIGTERM"])
async def test_a_stop_that_meets_the_edge_exit_still_cancels_the_close(tmp_path, monkeypatch, ends):
    process = HeldProcess()
    transport = linked(process, tmp_path)
    transport.confirmed = True  # the edge confirmed its halt: close only waits for the process
    if ends == "at SIGTERM":
        monkeypatch.setattr(remote_ble, "CLOSE_SECONDS", 0.05)  # it ignores the hangup
    closing = asyncio.create_task(transport.close())
    await (process.terminated if ends == "at SIGTERM" else process.waiting).wait()
    outcome = await stopped(closing, process.exit)
    assert isinstance(outcome, asyncio.CancelledError), outcome
