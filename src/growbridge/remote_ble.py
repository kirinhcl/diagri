"""Linux edge radio over SSH stdio; all decisions and durable data stay on the server.

The edge has one radio owner, no listening TCP port, and disconnects on EOF or missed
heartbeats. A lost SSH connection is never evidence that a hardware write was halted.
Run the helper with ``python -m growbridge.remote_ble`` (normally an SSH forced command).

Protocol 2 adds a dead man's switch: before a pump runs, the server arms the edge with a
complete pump-off command. However the session ends, the edge sends that command verbatim on
the still-open radio, logs the outcome, and reports the log when the next session connects.
The edge never parses or decides; it only sends what it was given.
"""

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import shlex
import signal
import sys
import time
from pathlib import Path

RPC_SECONDS = 12.0
CONNECT_SECONDS = 50.0
HEARTBEAT_SECONDS = 3.0
CLOSE_SECONDS = 5.0  # at close, the SSH process gets this long to exit, then again after SIGTERM
EDGE_IDLE_SECONDS = 15.0
EDGE_SEND_SECONDS = RPC_SECONDS - 2
EDGE_PROTOCOL = 2  # 2: connect replies carry "protocol" and "fired"; arm, disarm and ack exist
GUARD_LOG = "edge-guard.jsonl"
# A connect reply is one line, and the server reads lines of at most 64 KiB: the reply carries
# only the oldest logged events that fit, and an ack forgets only those, so a long backlog
# drains over later sessions instead of failing every connect.
EDGE_FIRED_LIMIT = 200
EDGE_FIRED_BYTES = 32 * 1024
EDGE_EVENT_TEXT = 500  # characters kept of one logged text field
# What ``SSHTransport.arm`` returns when the arm line was written but no answer came back: the
# edge may hold the pump-off. Equal to ``ports.PUMP_OFF_MAY_BE_ARMED`` (this module runs on the
# edge and imports only the standard library).
MAY_BE_ARMED = "may_be_armed"

log = logging.getLogger(__name__)


class NotSent(ConnectionError):
    """The request was never written to the edge."""


class EdgeRefused(ConnectionError):
    """The edge answered the request with an error: it did not carry it out."""


def _refuse_model_ssh_write(command):
    """Independent real SSH-BLE transport gate (D-sim-ai-setpoint-autonomy rule 8): refuses any
    model/agent write unconditionally while keeping edge execution stdlib-only."""
    role = None
    driver_mod = sys.modules.get("growbridge.control.driver")
    if driver_mod is not None:
        getter = getattr(driver_mod, "active_agent_write_role", None)
        if callable(getter):
            role = getter()
    if role is None and isinstance(command, dict):
        sources = [command]
        for nested_key in ("params", "metadata", "_meta"):
            nested = command.get(nested_key)
            if isinstance(nested, dict):
                sources.append(nested)
        for mapping in sources:
            rk = mapping.get("right_kind")
            if isinstance(rk, str) and rk.strip().lower() == "agent":
                role = str(mapping.get("agent_role") or mapping.get("actor_id") or "agent")
                break
            ak = mapping.get("actor_kind")
            if isinstance(ak, str) and ak.strip().lower() == "model":
                role = str(mapping.get("agent_role") or mapping.get("actor_id") or "model")
                break
            if mapping.get("agent_role"):
                role = str(mapping["agent_role"])
                break
    if role is not None:
        refusals_mod = sys.modules.get("growbridge.control.refusals")
        if refusals_mod is not None:
            maker = getattr(refusals_mod, "agent_not_allowed_on_real_device", None)
            if callable(maker):
                raise maker(role)
        raise PermissionError(
            f"real SSH BLE transport refuses model/agent write ({role}) unconditionally"
        )


def edge_features(reply):
    """Protocol, fired guard events and how many the edge has logged, from a connect reply.

    An old edge sends none of them; an edge that sends no total reported every logged event."""
    protocol, fired = reply.get("protocol", 1), reply.get("fired", [])
    if type(protocol) is not int or protocol < 1:
        raise ConnectionError(f"Edge reported an invalid protocol: {protocol!r}")
    if not isinstance(fired, list) or not all(isinstance(event, dict) for event in fired):
        raise ConnectionError("Edge reported malformed guard events")
    total = reply.get("fired_total", len(fired))
    if type(total) is not int or total < len(fired):
        raise ConnectionError(f"Edge reported an invalid guard event total: {total!r}")
    return protocol, tuple(fired), total


def _parse_reply(line):
    """One edge line as ``(message, packet)``: a packet event gives its bytes, anything else
    the answer object. A line the server cannot read raises ValueError, whatever is wrong."""
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError(f"expected a JSON object, got {type(message).__name__}")
    if message.get("event") == "packet":
        data = message.get("data")
        if not isinstance(data, str):
            raise ValueError("packet event without hex data")
        return message, bytes.fromhex(data)
    if isinstance(message.get("id"), (list, dict)):
        raise ValueError("reply id is not a scalar")
    return message, None


class SSHTransport:
    # The radio sits behind a link that can drop mid-run, so a pump run needs an armed pump-off.
    guard_required = True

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
        self.protocol = 1
        self.edge_events = ()  # pump-offs the edge sent for the server, reported at connect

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
        reply = await self._call("connect", timeout=CONNECT_SECONDS, device=self.settings.device)
        self.protocol, self.edge_events, logged = edge_features(reply)
        if self.reader_task.done():
            # What came right behind the reply ended the reader before this task resumed: no
            # later answer could be read. The edge keeps its guard events, as none is acked.
            raise ConnectionError("Edge SSH session ended right after the connect reply")
        if self.protocol < EDGE_PROTOCOL:
            log.info("Edge connected: protocol %d, no edge pump-off guard", self.protocol)
        else:
            log.info(
                "Edge connected: protocol %d, %d guard event(s) received of %d logged",
                self.protocol,
                len(self.edge_events),
                logged,
            )
        self.connected = True
        self.heartbeat_task = asyncio.create_task(self._heartbeats())

    async def _call(self, op, *, timeout=None, **fields):
        timeout = RPC_SECONDS if timeout is None else timeout
        self.serial += 1
        ident = self.serial
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            if self.process is None or self.process.returncode is not None:
                raise NotSent("Edge SSH process is unavailable")
            try:
                data = json.dumps({"id": ident, "op": op, **fields}).encode() + b"\n"
            except (TypeError, ValueError) as error:
                raise NotSent(f"Edge request could not be serialised: {error}") from error
            self.process.stdin.write(data)
            # not wait_for: on 3.11 it drops a stop that lands as a step ends, and the caller
            # runs on (a stopped pump run to its hold, a cancelled heartbeat on forever)
            async with asyncio.timeout(timeout):
                await self.process.stdin.drain()
            async with asyncio.timeout(timeout):
                return await future
        finally:
            self.pending.pop(ident, None)

    async def _read(self, callback):
        try:
            while line := await self.process.stdout.readline():
                message, packet = _parse_reply(line)
                if packet is not None:
                    try:
                        callback(packet)
                    except Exception as error:
                        # The server's own fault, not the edge's. Pending calls get a plain
                        # ConnectionError: the error itself could be a NotSent or EdgeRefused,
                        # and a written arm would then read as not armed.
                        reason = f"{type(error).__name__}: {error}"
                        log.exception("Packet callback failed; ending the session: %s", reason)
                        self._fail(ConnectionError(f"Packet callback failed: {reason}"))
                        return
                else:
                    future = self.pending.get(message.get("id"))
                    if future is not None and not future.done():
                        if message.get("ok"):
                            future.set_result(message)
                        else:
                            future.set_exception(EdgeRefused(message.get("error", "Edge error")))
        except ValueError as error:
            # A garbled, non-UTF-8, over-long or malformed line: a request already written got
            # no answer it can read, so callers see a lost answer, not a parsing error.
            log.warning("Edge sent an unreadable reply; ending the session: %s", error)
            self._fail(ConnectionError(f"Edge sent an unreadable reply: {error}"))
        except OSError as error:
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

    async def _edge_call(self, op, **fields):
        # Serialize with halt: no queued write can cross a halt acknowledgement.
        async with self.write_lock:
            if self.halted or not self.connected:
                raise NotSent("Edge BLE write path is closed")
            try:
                return await self._call(op, **fields)
            except (OSError, TimeoutError, ConnectionError):
                self.connected = False  # the edge ends its session after any failed op
                raise

    async def _guard_call(self, op, **fields):
        try:
            await self._edge_call(op, **fields)
        except (OSError, TimeoutError, ConnectionError) as error:
            log.warning("Edge %s failed: %s: %s", op, type(error).__name__, error)
            return False
        return True

    async def send(self, command):
        _refuse_model_ssh_write(command)
        await self._edge_call("send", command=command)

    async def arm(self, command, request_id):
        """True once the edge holds ``command`` to send verbatim if this session ends; False
        when it does not (the request was never written, or the edge refused it);
        ``MAY_BE_ARMED`` when the request was written but no answer came back (a timeout, a
        broken pipe, an unreadable reply, the session ending), so the edge may hold it."""
        if self.protocol < EDGE_PROTOCOL:
            return False  # an old edge treats unknown ops as errors and closes the radio
        try:
            await self._edge_call("arm", command=command, request_id=request_id)
        except (NotSent, EdgeRefused) as error:
            log.warning("Edge arm failed: %s: %s", type(error).__name__, error)
            return False
        except (OSError, TimeoutError, ConnectionError) as error:
            name = type(error).__name__
            log.warning("Edge arm unanswered; it may hold the pump-off: %s: %s", name, error)
            return MAY_BE_ARMED
        return True

    async def disarm(self):
        """True once the edge holds no command; an old edge never held one."""
        if self.protocol < EDGE_PROTOCOL:
            return True
        return await self._guard_call("disarm")

    async def ack_events(self):
        """Let the edge forget the events it reported at connect, once they are recorded."""
        if self.protocol < EDGE_PROTOCOL or not self.edge_events:
            return
        await self._edge_call("ack", count=len(self.edge_events))
        self.edge_events = ()

    async def halt(self):
        self.halted = True
        self.connected = False
        if self._reader_ended():
            # Not under write_lock: a write stuck in a full pipe may hold it, and there is no
            # acknowledgement for a queued write to cross (``halted`` already refuses those).
            return self.confirmed or self._halt_unheard()
        async with self.write_lock:
            if self.confirmed:
                return True
            if self._reader_ended():  # while this call waited for the lock
                return self._halt_unheard()
            try:
                reply = await self._call("halt")
                self.confirmed = reply.get("confirmed") is True
            except (OSError, TimeoutError, ConnectionError):
                return False
            return self.confirmed

    def _reader_ended(self):
        return self.reader_task is not None and self.reader_task.done()

    def _halt_unheard(self):
        """Ask the edge to halt when nobody can read its answer: never confirmed, never waits.

        The request still goes out, as the edge may be alive and its session open: it then
        sends the pump-off it holds and stops the radio now, not at its idle timeout."""
        if self.process is not None and self.process.returncode is None:
            self.serial += 1
            data = json.dumps({"id": self.serial, "op": "halt"}).encode() + b"\n"
            with contextlib.suppress(OSError):
                self.process.stdin.write(data)
        return False

    async def close(self):
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
            await asyncio.gather(self.heartbeat_task, return_exceptions=True)
        if self.process:
            await self.halt()
            self.process.stdin.close()
            # not wait_for (twice): on 3.11 it drops a stop that lands as the process exits, and
            # the bridge, closing before it reconnects, would then reconnect after the stop
            try:
                async with asyncio.timeout(CLOSE_SECONDS):
                    await self.process.wait()
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.process.terminate()
                try:
                    async with asyncio.timeout(CLOSE_SECONDS):
                        await self.process.wait()
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        self.process.kill()
                    await self.process.wait()
        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)
        self.connected = False


def _logged_event(line):
    """One logged event; a torn line (power lost mid-write) is still reported, never dropped."""
    try:
        event = json.loads(line)
    except ValueError:
        event = None
    if isinstance(event, dict):
        return {k: v[:EDGE_EVENT_TEXT] if isinstance(v, str) else v for k, v in event.items()}
    return {"at": None, "request_id": None, "sent": None, "error": f"Unreadable: {line[:200]}"}


async def _send_through_cancellation(transport, command):
    """Send ``command`` within EDGE_SEND_SECONDS, even if the caller is cancelled meanwhile.

    Returns the outcome and the cancellation to re-raise once it is logged (or None).
    ``asyncio.wait`` never cancels the send itself, so only the deadline can stop it.
    """
    loop = asyncio.get_running_loop()
    sending = asyncio.ensure_future(transport.send(command))
    deadline = loop.time() + EDGE_SEND_SECONDS
    interrupted = None
    while not sending.done() and (left := deadline - loop.time()) > 0:
        try:
            await asyncio.wait({sending}, timeout=left)
        except asyncio.CancelledError as cancel:
            interrupted = cancel  # keep waiting: an aborted pump-off is never retried
    if not sending.done():
        sending.cancel()
        error = f"TimeoutError: not sent within {EDGE_SEND_SECONDS:g} s"
        return {"sent": False, "error": error}, interrupted
    if sending.cancelled():
        return {"sent": False, "error": "Cancelled before the send finished"}, interrupted
    if (failure := sending.exception()) is not None:
        return {"sent": False, "error": f"{type(failure).__name__}: {failure}"}, interrupted
    return {"sent": True, "error": None}, interrupted


class EdgeGuard:
    """The pump-off armed for this session, and the log of the ones the edge sent.

    The command is kept verbatim and sent exactly as given; the edge never looks inside it.
    The log lives only on the edge and holds one JSON object per line.
    """

    def __init__(self, path):
        self.path = path
        self.armed = None

    def arm(self, command, request_id):
        if not isinstance(command, dict) or not isinstance(request_id, str):
            raise ValueError("arm needs a command object and a request id")
        self.armed = (command, request_id)

    def disarm(self):
        self.armed = None

    async def fire(self, transport):
        """Send the armed command on the still-open radio, then log the outcome either way.

        A cancellation (a second signal, say) never aborts the pump-off: it is re-raised
        only after the send finished or ran out of time and the outcome is logged.
        """
        if self.armed is None:
            return
        (command, request_id), self.armed = self.armed, None
        outcome = {"sent": False, "error": "Interrupted before the send finished"}
        interrupted = None
        try:
            outcome, interrupted = await _send_through_cancellation(transport, command)
        finally:
            self._append({"at": time.time(), "request_id": request_id, **outcome})
        if interrupted is not None:
            raise interrupted

    def events(self, limit=EDGE_FIRED_LIMIT, budget=EDGE_FIRED_BYTES):
        """The oldest logged events that fit one connect reply, and how many are logged."""
        lines = self._lines()
        shown, size = [], 0
        for line in lines[:limit]:
            event = _logged_event(line)
            size += len(json.dumps(event))
            if shown and size > budget:
                break
            shown.append(event)
        return shown, len(lines)

    def ack(self, count):
        """Forget the first ``count`` events (those the server recorded), atomically."""
        if type(count) is not int or count < 0:
            raise ValueError("ack needs a non-negative count")
        kept = self._lines()[count:]
        temporary = self.path.with_name(self.path.name + ".tmp")
        self._write(temporary, "w", "".join(f"{line}\n" for line in kept))
        temporary.replace(self.path)

    def _lines(self):
        try:
            text = self.path.read_bytes().decode(errors="replace")
        except FileNotFoundError:
            return []
        return [line for line in text.splitlines() if line.strip()]

    def _append(self, event):
        # The leading newline ends a line torn by a power loss, so it cannot swallow this one.
        self._write(self.path, "a", "\n" + json.dumps(event) + "\n")

    @staticmethod
    def _write(path, mode, text):
        with path.open(mode) as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())


async def edge_session(
    reader, emit, transport_factory, data_dir, *, idle_seconds=EDGE_IDLE_SECONDS
):
    """One SSH channel. Timeout/EOF closes the radio; the lock spans disconnect cleanup.

    However the session ends, an armed pump-off goes out on the still-open radio first.
    """
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    transport = None
    guard = EdgeGuard(data_dir / GUARD_LOG)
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
                        fired, total = guard.events()
                        reply = {
                            **reply,
                            "protocol": EDGE_PROTOCOL,
                            "fired": fired,
                            "fired_total": total,
                        }
                    elif op == "ping" and transport is not None and transport.connected:
                        pass
                    elif op == "send" and transport is not None and transport.connected:
                        command = message["command"]
                        await asyncio.wait_for(transport.send(command), EDGE_SEND_SECONDS)
                    elif op == "arm" and transport is not None and transport.connected:
                        guard.arm(message["command"], message["request_id"])
                    elif op == "disarm" and transport is not None:
                        guard.disarm()
                    elif op == "ack" and transport is not None:
                        guard.ack(message["count"])
                    elif op == "halt" and transport is not None:
                        await guard.fire(transport)  # halt ends the session: the radio is open now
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
                try:
                    await guard.fire(transport)
                finally:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(transport.close(), RPC_SECONDS)


async def run_until_signalled(session):
    """Await ``session``; SIGTERM or SIGHUP cancels it, so its cleanup still fires the guard."""
    task = asyncio.ensure_future(session)
    loop = asyncio.get_running_loop()
    stops = (signal.SIGTERM, signal.SIGHUP)
    for number in stops:
        loop.add_signal_handler(number, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise  # this caller was cancelled too, not just the session by a signal
    finally:
        for number in stops:
            loop.remove_signal_handler(number)


async def main():
    from .transport import BleakTransport

    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )

    def emit(message):
        print(json.dumps(message), flush=True)

    data_dir = Path.home() / ".local" / "share" / "spiderfarmer-growbridge"
    await run_until_signalled(edge_session(reader, emit, BleakTransport, data_dir))


if __name__ == "__main__":
    asyncio.run(main())
