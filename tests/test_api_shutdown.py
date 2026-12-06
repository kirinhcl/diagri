"""The app's lifespan runs its shutdown hook before it stops the bridge.

``serve`` passes a hook that cancels the ticker and ends an automatic irrigation in flight: its
pump-off must reach the device while the bridge is still open. uvicorn runs the lifespan shutdown
on SIGTERM and SIGINT before it raises the signal again, so the hook runs on a real stop too.
"""

import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from lifespan_support import run_lifespan

from growbridge.api import create_app
from growbridge.config import Settings

LIMIT = 20.0  # real seconds for the subprocess to start or stop


class Bridge:
    """The lifespan's view of the bridge: started, then stopped."""

    def __init__(self, order: list[str]):
        self.order = order

    async def start(self) -> None:
        self.order.append("bridge started")

    async def stop(self) -> None:
        self.order.append("bridge stopped")


def settings(tmp_path) -> Settings:
    return Settings(device="SIMULATED", token="x" * 32, data_dir=tmp_path)


async def test_the_shutdown_hook_runs_before_the_bridge_stops(tmp_path):
    order: list[str] = []

    async def hook():
        order.append("hook ran")

    app = create_app(settings(tmp_path), bridge=Bridge(order), on_shutdown=hook)

    async def serving():
        order.append("serving")

    sent = await run_lifespan(app, serving)

    assert order == ["bridge started", "serving", "hook ran", "bridge stopped"]
    assert sent[-1] == "lifespan.shutdown.complete"


async def test_the_bridge_stops_even_when_the_shutdown_hook_fails(tmp_path):
    order: list[str] = []

    async def hook():
        order.append("hook ran")
        raise RuntimeError("the automatic run could not be ended")

    app = create_app(settings(tmp_path), bridge=Bridge(order), on_shutdown=hook)

    async def serving():
        return None

    sent = await run_lifespan(app, serving)

    assert order == ["bridge started", "hook ran", "bridge stopped"]
    assert sent[-1] == "lifespan.shutdown.failed"  # uvicorn logs it; the process still stops


SERVED = r"""
import asyncio
import sys
from pathlib import Path

import uvicorn

from growbridge.api import create_app
from growbridge.config import Settings

log = Path(sys.argv[1])


def note(text):
    with log.open("a", encoding="utf-8") as handle:
        handle.write(text + "\n")


class Bridge:
    async def start(self):
        note("bridge started")

    async def stop(self):
        note("bridge stopped")


async def hook():
    await asyncio.sleep(0.05)  # an await, as ending a run in flight has
    note("hook ran")


settings = Settings(device="SIMULATED", token="x" * 32, data_dir=Path(sys.argv[2]))
app = create_app(settings, bridge=Bridge(), on_shutdown=hook)
uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[3]), log_level="warning")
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


def test_sigterm_runs_the_shutdown_hook_before_the_process_exits(tmp_path):
    log, port = tmp_path / "order.log", free_port()
    args = [sys.executable, "-c", SERVED, str(log), str(tmp_path), str(port)]
    served = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + LIMIT
        while not listening(port):  # the signal handlers are in place once it listens
            assert served.poll() is None, served.stderr.read().decode()
            assert time.monotonic() < deadline, "the server did not start"
            time.sleep(0.05)

        served.send_signal(signal.SIGTERM)  # what systemd sends on stop and restart
        served.wait(timeout=LIMIT)
    finally:
        if served.poll() is None:
            served.kill()
            served.wait()

    lines = Path(log).read_text(encoding="utf-8").splitlines()
    assert lines == ["bridge started", "hook ran", "bridge stopped"]
    assert served.returncode == -signal.SIGTERM  # uvicorn raises the signal again at the end
