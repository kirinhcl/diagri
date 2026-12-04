"""Linux edge radio over SSH stdio; all decisions and durable data stay on the server.

The edge has one radio owner, no listening TCP port, and disconnects on EOF or missed
heartbeats. A lost SSH connection is never evidence that a hardware write was halted.
Run the helper with ``python -m growbridge.remote_ble`` (normally an SSH forced command).
"""

import asyncio
import contextlib
import fcntl
import json
import shlex
import sys
from pathlib import Path

RPC_SECONDS = 12.0
CONNECT_SECONDS = 50.0
HEARTBEAT_SECONDS = 3.0
EDGE_IDLE_SECONDS = 15.0


class SSHTransport:
    def __init__(self, settings, *, spawn=asyncio.create_subprocess_exec):
        self.settings = settings
        self.spawn = spawn
        self.process = None
        self.reader_task = None
        self.heartbeat_task = None
        self.pending = {}
        self.serial = 0
        self.connected = False
        self.halted = False
        self.confirmed = False
        self.write_lock = asyncio.Lock()

    def argv(self):
        args = [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=2",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ClearAllForwardings=yes",
        ]
        if self.settings.ble_ssh_identity:
            args += ["-o", "IdentitiesOnly=yes", "-i", str(self.settings.ble_ssh_identity)]
        if self.settings.ble_ssh_known_hosts:
            args += ["-o", f"UserKnownHostsFile={self.settings.ble_ssh_known_hosts}"]
        return args + [
            self.settings.ble_ssh_host,
            shlex.join([self.settings.ble_ssh_python, "-m", "growbridge.remote_ble"]),
        ]

    async def connect(self, callback):
        self.process = await self.spawn(
            *self.argv(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            # SSH diagnostics go to the journal; never leave a stderr pipe undrained.
            stderr=None,
        )
        self.reader_task = asyncio.create_task(self._read(callback))
        await self._call("connect", timeout=CONNECT_SECONDS, device=self.settings.device)
        self.connected = True
        self.heartbeat_task = asyncio.create_task(self._heartbeats())

    async def _call(self, op, *, timeout=RPC_SECONDS, **fields):
        self.serial += 1
        ident = self.serial
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            if self.process is None or self.process.returncode is not None:
                raise ConnectionError("Edge SSH process is unavailable")
            data = json.dumps({"id": ident, "op": op, **fields}).encode() + b"\n"
            self.process.stdin.write(data)
            await asyncio.wait_for(self.process.stdin.drain(), timeout)
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(ident, None)

    async def _read(self, callback):
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                if message.get("event") == "packet":
                    callback(bytes.fromhex(message["data"]))
                else:
                    future = self.pending.get(message.get("id"))
                    if future is not None and not future.done():
                        if message.get("ok"):
                            future.set_result(message)
                        else:
                            future.set_exception(
                                ConnectionError(message.get("error", "Edge error"))
                            )
        except (ValueError, OSError) as error:
            self._fail(error)
        finally:
            self.connected = False
            self._fail(ConnectionError("Edge SSH connection ended"))

    def _fail(self, error):
        for future in self.pending.values():
            if not future.done():
                future.set_exception(error)

    async def _heartbeats(self):
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                await self._call("ping")
        except (OSError, TimeoutError, ConnectionError):
            self.connected = False

    async def send(self, command):
        # Serialize with halt: no queued write can cross a halt acknowledgement.
        async with self.write_lock:
            if self.halted or not self.connected:
                raise ConnectionError("Edge BLE write path is closed")
            try:
                await self._call("send", command=command)
            except (OSError, TimeoutError, ConnectionError):
                self.connected = False
                raise

    async def halt(self):
        self.halted = True
        self.connected = False
        async with self.write_lock:
            if self.confirmed:
                return True
            try:
                reply = await self._call("halt")
                self.confirmed = reply.get("confirmed") is True
            except (OSError, TimeoutError, ConnectionError):
                return False
            return self.confirmed

    async def close(self):
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
            await asyncio.gather(self.heartbeat_task, return_exceptions=True)
        if self.process:
            await self.halt()
            self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), 5)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        self.process.kill()
                    await self.process.wait()
        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)
        self.connected = False


async def edge_session(
    reader, emit, transport_factory, data_dir, *, idle_seconds=EDGE_IDLE_SECONDS
):
    """One SSH channel. Timeout/EOF closes the radio; the lock spans disconnect cleanup."""
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    transport = None
    with (data_dir / "edge-radio.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit({"id": 1, "ok": False, "error": "Another edge session owns the radio"})
            return
        try:
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), idle_seconds)
                except TimeoutError:
                    return
                if not line:
                    return
                message = json.loads(line)
                ident, op = message.get("id"), message.get("op")
                try:
                    reply = {"id": ident, "ok": True}
                    if op == "connect" and transport is None:
                        transport = transport_factory(message["device"], data_dir)
                        await asyncio.wait_for(
                            transport.connect(
                                lambda data: emit({"event": "packet", "data": data.hex()})
                            ),
                            CONNECT_SECONDS - 5,
                        )
                    elif op == "ping" and transport is not None and transport.connected:
                        pass
                    elif op == "send" and transport is not None and transport.connected:
                        await asyncio.wait_for(transport.send(message["command"]), RPC_SECONDS - 2)
                    elif op == "halt" and transport is not None:
                        reply["confirmed"] = await transport.halt()
                        emit(reply)
                        return
                    else:
                        raise ConnectionError("Invalid operation or BLE disconnected")
                    emit(reply)
                except Exception as error:
                    emit({"id": ident, "ok": False, "error": f"{type(error).__name__}: {error}"})
                    return  # never process later writes after a failed operation
        finally:
            if transport is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(transport.close(), RPC_SECONDS)


async def main():
    from .transport import BleakTransport

    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )

    def emit(message):
        print(json.dumps(message), flush=True)

    await edge_session(
        reader,
        emit,
        BleakTransport,
        Path.home() / ".local" / "share" / "spiderfarmer-growbridge",
    )


if __name__ == "__main__":
    asyncio.run(main())
