"""``serve`` stops within systemd's stop timeout, and drains the on-site listener first.

systemd sends SIGTERM and kills the service ``TimeoutStopSec`` later (30 s in
``scripts/install_linux.py``, 45 s in ``scripts/bootstrap_split.py``). In that time uvicorn drains
the listeners' requests, then the lifespan shutdown runs the shutdown hook (it ends an automatic
irrigation in flight, so its pump-off goes out) and stops the bridge. Every part has a bound, so a
request that never ends cannot keep the hook from running; and the on-site listener is drained
before the lifespan shutdown, so none of its requests still runs when the bridge stops.
"""

import ast
import asyncio
import inspect
import logging
import re
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from growbridge import (
    api,
    cli,
    runtime,
    runtime_auto,
    runtime_background,
    runtime_backup,
    service,
    store,
)

ROOT = Path(__file__).resolve().parents[1]
SERVICE_SCRIPTS = ("scripts/install_linux.py", "scripts/bootstrap_split.py")
LIMIT = 20.0  # real seconds for the subprocess to start or stop
WRITE_UNDER_WAY = "a device write, which may be a pump-off, was still under way"

SERVED = r"""
import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from growbridge import cli

log = Path(sys.argv[1])
cli.GRACEFUL_SHUTDOWN_SECONDS = float(sys.argv[4])


def note(text):
    with log.open("a", encoding="utf-8") as handle:
        handle.write(text + "\n")


@asynccontextmanager
async def lifespan(app):  # as create_app's: the hook, then the bridge stops
    note("bridge started")
    yield
    note("hook ran")
    note("bridge stopped")


app = FastAPI(lifespan=lifespan)


@app.get("/slow")
async def slow():
    note("slow request started")
    await asyncio.sleep(0.5)
    note("slow request answered")
    return {}


@app.get("/hang")
async def hang():
    note("hanging request started")
    await asyncio.Event().wait()


settings = SimpleNamespace(port=int(sys.argv[2]), lan_bind="127.0.0.1", lan_port=int(sys.argv[3]))
asyncio.run(cli._serve_listeners(app, settings))
"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def lines(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def request_in_flight(port: int, path: str) -> threading.Thread:
    def ask():
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=LIMIT).read()
        except OSError:
            pass  # a request cut off at the stop

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    return asking


def stopped_while(tmp_path, path: str, on_site: bool, grace: float) -> list[str]:
    """Serve both listeners, each with ``grace`` seconds to drain, have ``path`` in flight on one
    of them, send SIGTERM: the order."""
    log, port, lan_port = tmp_path / "order.log", free_port(), free_port()
    args = [sys.executable, "-c", SERVED, str(log), str(port), str(lan_port), str(grace)]
    served = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + LIMIT
        while not (listening(port) and listening(lan_port)):
            assert served.poll() is None, served.stderr.read().decode()
            assert time.monotonic() < deadline, "the listeners did not start"
            time.sleep(0.05)
        asking = request_in_flight(lan_port if on_site else port, path)
        while not any(line.endswith("request started") for line in lines(log)):
            assert time.monotonic() < deadline, "the request did not start"
            time.sleep(0.01)

        served.send_signal(signal.SIGTERM)  # what systemd sends on stop and restart
        served.wait(timeout=LIMIT)
        asking.join(timeout=LIMIT)
    finally:
        if served.poll() is None:
            served.kill()
            served.wait()
    return lines(log)


def test_an_on_site_request_is_answered_before_the_bridge_stops(tmp_path):
    # A request still open when the grace runs out is cut off, by design. This grace outlasts the
    # test's own wait for the stop, so a stalled machine cannot use it up and change the order.
    order = stopped_while(tmp_path, "/slow", on_site=True, grace=LIMIT)

    assert order == [
        "bridge started",
        "slow request started",
        "slow request answered",
        "hook ran",
        "bridge stopped",
    ]


def test_a_request_that_never_ends_does_not_keep_the_hook_from_running(tmp_path):
    order = stopped_while(tmp_path, "/hang", on_site=False, grace=1)  # costs the test 1 s

    assert order == ["bridge started", "hanging request started", "hook ran", "bridge stopped"]


def test_a_hook_that_does_not_finish_in_its_budget_gives_way_to_the_bridge_stop(
    monkeypatch, caplog
):
    class Irrigation:  # ending the run in flight never returns: the device does not answer
        async def stop(self) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr(runtime_auto, "SHUTDOWN_HOOK_SECONDS", 0.05)
    control = Control(irrigating=False)
    runtime = SimpleNamespace(_auto_irrigation=Irrigation(), control=control, bridge=Bridge())
    hook = runtime_auto.before_bridge_closes(runtime)

    async def bounded() -> None:
        await asyncio.wait_for(hook(), timeout=LIMIT / 4)

    with caplog.at_level(logging.WARNING, logger="growbridge.runtime_auto"):
        asyncio.run(bounded())

    assert "pump may still be on" in caplog.text
    assert WRITE_UNDER_WAY not in caplog.text


def test_a_write_that_does_not_end_in_the_hooks_time_gets_its_own_warning(monkeypatch, caplog):
    monkeypatch.setattr(runtime_auto, "SHUTDOWN_HOOK_SECONDS", 0.05)
    control = Control(irrigating=False, writing=True)
    hook = runtime_auto.before_bridge_closes(SimpleNamespace(control=control, bridge=Bridge()))

    async def bounded() -> None:
        await asyncio.wait_for(hook(), timeout=LIMIT / 4)

    with caplog.at_level(logging.WARNING, logger="growbridge.runtime_auto"):
        asyncio.run(bounded())

    (record,) = caplog.records
    assert record.levelno == logging.WARNING and WRITE_UNDER_WAY in record.getMessage()
    assert "pump may still be on" not in caplog.text  # every pump run had ended


class Bridge:
    """The bridge as the hook uses it."""

    def __init__(self, order: list[str] | None = None):
        self.order = [] if order is None else order

    def close_within(self, seconds: float) -> None:
        self.order.append(f"the bridge closes within {seconds:g} s")


class Control:
    """The control service's stop: ``close_for_stop`` ends the run, ``irrigation_ended`` waits
    for its pump-off, ``writes_ended`` for the writes under way."""

    def __init__(self, irrigating: bool, order: list[str] | None = None, writing: bool = False):
        self.running = irrigating
        self.writing = writing
        self.order = [] if order is None else order

    def irrigating(self) -> bool:
        return self.running

    def close_for_stop(self) -> None:
        self.order.append("close_for_stop")

    async def irrigation_ended(self) -> None:
        self.order.append("waiting for the pump-off")
        while self.running:
            await asyncio.sleep(0.01)

    async def writes_ended(self) -> None:
        self.order.append("waiting for the writes")
        while self.writing:
            await asyncio.sleep(0.01)


def test_the_hook_ends_the_runs_first_then_waits_for_their_pump_off_and_then_for_the_writes():
    order: list[str] = []

    class Irrigation:
        async def stop(self) -> None:
            order.append("automatic run ended")

    async def ticker() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            order.append("ticker cancelled")
            raise

    async def stopping() -> None:
        control = Control(irrigating=False, order=order)
        parts = {"control": control, "bridge": Bridge(order)}
        runtime = SimpleNamespace(_auto_irrigation=Irrigation(), **parts)
        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        await runtime_auto.before_bridge_closes(runtime, task)()

    asyncio.run(stopping())

    assert order == [
        "the bridge closes within 13 s",
        "close_for_stop",
        "ticker cancelled",
        "automatic run ended",
        "waiting for the pump-off",
        "waiting for the writes",
    ]


def test_each_stop_signal_schedules_on_stop_on_the_loop_and_still_stops_uvicorn():
    import uvicorn

    held: list[int] = []
    calls: list[str] = []

    async def serving() -> tuple[list[str], bool]:
        server = cli._server_class(held, lambda: calls.append("on_stop"))(
            uvicorn.Config(lambda scope, receive, send: None)
        )
        with server.capture_signals():
            server.handle_exit(signal.SIGTERM, None)
            server.handle_exit(signal.SIGINT, None)
            seen_in_handler = list(calls)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        return seen_in_handler, server.should_exit

    seen_in_handler, should_exit = asyncio.run(serving())

    assert seen_in_handler == []  # never called inside the signal handler
    assert calls == ["on_stop", "on_stop"] and held == [signal.SIGTERM, signal.SIGINT]
    assert should_exit is True  # uvicorn's own handling still runs


def test_the_hook_lets_a_cancelled_run_switch_the_pump_off_before_the_bridge_stops():
    """uvicorn cancels the requests still open after its drain and does not wait for them: a
    person's irrigation goes on switching the pump off in the control service's own task, over
    the bridge still open."""
    order: list[str] = []
    control = Control(irrigating=True)
    hook = runtime_auto.before_bridge_closes(SimpleNamespace(control=control, bridge=Bridge()))

    async def pump_off_of_the_cancelled_run() -> None:
        await asyncio.sleep(0.05)
        order.append("pump off confirmed")
        control.running = False

    async def stopping() -> None:
        finishing = asyncio.create_task(pump_off_of_the_cancelled_run())
        await asyncio.wait_for(hook(), timeout=LIMIT / 4)
        order.append("hook done: the bridge stops next")
        await finishing

    asyncio.run(stopping())

    assert order == ["pump off confirmed", "hook done: the bridge stops next"]


def stop_timeouts() -> list[int]:
    found = []
    for script in SERVICE_SCRIPTS:
        text = (ROOT / script).read_text(encoding="utf-8")
        found += [int(seconds) for seconds in re.findall(r"TimeoutStopSec=(\d+)", text)]
    return found


def awaited(function, inner: str | None = None) -> list[str]:
    """What ``function`` awaits, in the order of its source (``inner``: a function inside it)."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    if inner is not None:
        kinds = (ast.AsyncFunctionDef, ast.FunctionDef)
        (tree,) = (n for n in ast.walk(tree) if isinstance(n, kinds) and n.name == inner)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Await):
            call = node.value.func if isinstance(node.value, ast.Call) else node.value
            found.append((node.lineno, node.col_offset, ast.unparse(call)))
        elif isinstance(node, ast.AsyncWith | ast.AsyncFor):
            found.append((node.lineno, node.col_offset, type(node).__name__))
    return [text for _, _, text in sorted(found)]


def test_the_stop_awaits_only_the_steps_its_budget_counts():
    """A step added to the stop makes this fail: the budget has no room for one. Give a new step a
    place in ``test_the_stop_fits_in_the_services_stop_timeout`` and at
    ``runtime_auto.SHUTDOWN_HOOK_SECONDS`` before listing it here. What a listed step awaits
    itself, and work that blocks without an await, does not show here."""
    assert awaited(api.create_app, "lifespan") == ["bridge.start", "on_shutdown", "bridge.stop"]
    assert awaited(cli._serve_auto_research) == [
        "runtime.start",
        "_serve_listeners",  # both drains, then the lifespan above
        "asyncio.gather",  # the ticker and the agents, cancelled
        "stopping",  # the hook, when a second signal skipped the lifespan
        "runtime.stop",
    ]
    assert awaited(runtime_auto.before_bridge_closes, "hook") == ["asyncio.wait_for"]
    assert awaited(runtime.Runtime.stop) == [
        "self.background.close",
        "self.backups.close",
        "self.bridge.stop",
    ]
    assert awaited(service.Bridge.stop) == [
        "asyncio.gather",  # the jobs of the bridge-only mode
        "self.end_link",
    ]
    assert awaited(service.Bridge.end_link) == [
        "asyncio.gather",  # a link without a limit
        "asyncio.wait",  # until the deadline
        "asyncio.gather",  # cut off: waits for nothing any more
    ]


def test_the_stop_fits_in_the_services_stop_timeout():
    """The limits of the steps the test above lists add up to less than the service gets."""
    timeouts = stop_timeouts()
    # one after the other: the on-site listener drains, then the loopback one, the hook runs, the
    # link to the edge closes, the background jobs and the backup end, the last readings are saved
    worst = (
        2 * cli.GRACEFUL_SHUTDOWN_SECONDS
        + runtime_auto.SHUTDOWN_HOOK_SECONDS
        + service.LINK_CLOSE_SECONDS
        + runtime_background.CLOSE_SECONDS
        + runtime_backup.CLOSE_SECONDS
        + store.CLOSE_SECONDS
    )

    assert len(timeouts) == len(SERVICE_SCRIPTS)
    assert worst < min(timeouts)
