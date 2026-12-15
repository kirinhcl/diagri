"""Stopping ``growbridge serve`` with SIGTERM (systemd) or SIGINT (Ctrl-C) stops the runtime, so
running backups finish and the databases are closed, not abandoned.

uvicorn raises the stop signal again once its own shutdown is done, which would end the process
before ``serve``'s ``finally`` could stop the runtime. ``serve`` therefore holds the signal back:
the shutdown hook runs first (it waits for a pump-off), then the bridge stops, then the runtime
stops once, and only then is the signal raised again, so the process still ends the way that
signal ends it.
"""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

CHILD = Path(__file__).with_name("serve_signal_child.py")
LIMIT = 20.0  # real seconds for the child to start or to stop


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


def stopped_by(tmp_path: Path, signum: int, on_site: bool) -> tuple[int, list[str], str]:
    """Run ``serve`` in a child, send ``signum`` once it listens: exit status, marks, stderr."""
    marks, port = tmp_path / "marks.txt", free_port()
    ports = [port, free_port()] if on_site else [port]
    env = {name: value for name, value in os.environ.items() if not name.startswith("GROWBRIDGE_")}
    command = [sys.executable, str(CHILD), str(marks), str(tmp_path / "data"), *map(str, ports)]
    child = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + LIMIT
        while not all(listening(each) for each in ports):
            assert child.poll() is None, child.stderr.read().decode()[-2000:]
            assert time.monotonic() < deadline, "serve did not start listening"
            time.sleep(0.05)
        child.send_signal(signum)
        _, stderr = child.communicate(timeout=LIMIT)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    lines = marks.read_text(encoding="utf-8").splitlines() if marks.exists() else []
    return child.returncode, lines, stderr.decode()


@pytest.mark.parametrize("on_site", [False, True], ids=["loopback", "loopback+on-site"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_stop_signal_stops_the_runtime_after_the_hook_and_the_bridge(tmp_path, signum, on_site):
    status, lines, stderr = stopped_by(tmp_path, signum, on_site)

    assert lines == ["started", "shutdown hook ran", "bridge stopped", "runtime stopped"], stderr
    assert status == -signum, stderr  # still ended by the signal, as without the fix
