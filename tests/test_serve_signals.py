"""Stopping ``growbridge serve`` with SIGTERM or Ctrl-C runs ``runtime.stop()``: the backups and
the databases are closed, not abandoned. uvicorn re-raises the signal after its own shutdown, so
the stop has to happen in that shutdown, not after ``serve`` returns."""

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

CHILD = Path(__file__).with_name("serve_signal_child.py")
START_SECONDS = 15.0
STOP_SECONDS = 20.0


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until_listening(port: int, child: subprocess.Popen) -> None:
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if child.poll() is not None:
            pytest.fail(f"serve exited early: {child.stderr.read().decode()[-2000:]}")
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.2):
            return
        time.sleep(0.05)
    pytest.fail("serve did not start listening")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_signal_stop_runs_runtime_stop(tmp_path, signum):
    port, marks = free_port(), tmp_path / "marks.txt"
    env = {name: value for name, value in os.environ.items() if not name.startswith("GROWBRIDGE_")}
    command = [sys.executable, "-I", str(CHILD), str(port), str(marks), str(tmp_path / "data")]
    child = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_until_listening(port, child)
        child.send_signal(signum)
        child.communicate(timeout=STOP_SECONDS)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()

    lines = marks.read_text(encoding="utf-8").split()
    assert lines[0] == "started"
    assert "stopped" in lines
