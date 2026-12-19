"""Stopping ``growbridge serve`` with SIGTERM (systemd) or SIGINT (Ctrl-C) stops the runtime, so
running backups finish and the databases are closed, not abandoned.

uvicorn raises the stop signal again once its own shutdown is done, which would end the process
before ``serve``'s ``finally`` could stop the runtime. ``serve`` therefore holds the signal back:
the shutdown hook runs first (it waits for a pump-off), then the bridge stops, then the runtime
stops once, and only then is the signal raised again, so the process still ends the way that
signal ends it.

A second Ctrl-C while the listeners drain makes uvicorn skip its lifespan shutdown; ``serve``
then runs the same shutdown hook itself before the runtime stops (and the bridge with it). A
third Ctrl-C still ends the process without waiting out the hook.
"""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from growbridge import cli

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


def stopped_by(
    tmp_path: Path, signum: int, on_site: bool, hook_fails: bool = False
) -> tuple[int, list[str], str]:
    """Run ``serve`` in a child, send ``signum`` once it listens: exit status, marks, stderr."""
    marks, port = tmp_path / "marks.txt", free_port()
    ports = [port, free_port()] if on_site else [port]
    env = {name: value for name, value in os.environ.items() if not name.startswith("GROWBRIDGE_")}
    flags = ["--hook-fails"] if hook_fails else []
    command = [sys.executable, str(CHILD), *flags, str(marks), str(tmp_path / "data")]
    command += map(str, ports)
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


async def test_the_stopping_hook_runs_once_when_both_the_lifespan_and_serve_call_it():
    runs: list[str] = []

    async def hook() -> None:
        runs.append("hook")

    stopping = cli._once(hook)
    await stopping()  # the lifespan shutdown
    await stopping()  # serve's finally: quick and harmless

    assert runs == ["hook"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_failed_hook_is_logged_once_and_serve_still_stops_with_the_signal(tmp_path, signum):
    status, lines, stderr = stopped_by(tmp_path, signum, False, hook_fails=True)

    assert lines == ["started", "shutdown hook ran", "bridge stopped", "runtime stopped"], stderr
    assert status == -signum, stderr  # not 1 with a traceback
    assert stderr.count("shutdown hook failed") == 1, stderr  # logged once, not per caller
    assert stderr.count("its pump may still be on") == 1, stderr  # the only record of the risk
    assert stderr.count("RuntimeError: stand-in hook failure") == 1, stderr


async def test_a_failed_run_of_the_stopping_hook_is_logged_once_and_raised_to_no_caller(caplog):
    runs: list[str] = []

    async def hook() -> None:
        runs.append("hook")
        raise RuntimeError("hook broke")

    stopping = cli._once(hook)
    with caplog.at_level("ERROR", logger=cli.log.name):
        await stopping()  # the lifespan shutdown: the bridge stop after it still runs
        await stopping()  # serve's finally: the runtime stop after it still runs

    assert runs == ["hook"]
    failures = [record for record in caplog.records if record.exc_info]
    assert len(failures) == 1
    assert "hook broke" in str(failures[0].exc_info[1])
    # like the timeout log: the pump-off wait may not have ended
    assert "automatic irrigation in flight, its pump may still be on" in failures[0].getMessage()


async def test_a_cancelled_run_of_the_stopping_hook_runs_again_on_the_next_call():
    runs: list[str] = []
    gate = asyncio.Event()

    async def hook() -> None:
        runs.append("hook")
        await gate.wait()

    stopping = cli._once(hook)
    first = asyncio.ensure_future(stopping())
    while not runs:
        await asyncio.sleep(0)
    first.cancel()  # a further stop signal ends the wait, and the run with it
    with pytest.raises(asyncio.CancelledError):
        await first
    gate.set()
    await stopping()

    assert runs == ["hook", "hook"]


def marks_in(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def wait_until(condition, child: subprocess.Popen, what: str) -> None:
    deadline = time.monotonic() + LIMIT
    while not condition():
        assert child.poll() is None, f"serve ended before {what}"
        assert time.monotonic() < deadline, f"serve did not reach: {what}"
        time.sleep(0.05)


def forced_while_draining(
    tmp_path: Path, pump_stays_on: bool, third_signal: bool, path: str = "/hold"
) -> tuple[int, list[str], str, float]:
    """Run ``serve`` in a child with a request it cannot finish; SIGINT once it runs, SIGINT
    again while the listener drains it (uvicorn then skips its lifespan shutdown), and, with
    ``third_signal``, SIGINT a third time once the shutdown hook is waiting for the pump.
    ``path`` is the request held: ``/hold`` never answers, ``/irrigate`` is a long irrigation.
    Returns the exit status, the marks, stderr and the seconds from the last signal to the exit."""
    marks, port = tmp_path / "marks.txt", free_port()
    env = {name: value for name, value in os.environ.items() if not name.startswith("GROWBRIDGE_")}
    flags = ["--pump-stays-on"] if pump_stays_on else []
    command = [sys.executable, str(CHILD), *flags, str(marks), str(tmp_path / "data"), str(port)]
    child = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_until(lambda: listening(port), child, "listening")
        held = socket.create_connection(("127.0.0.1", port), timeout=LIMIT)
        with held:
            held.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
            running = {"/hold": "request running", "/irrigate": "irrigation running"}[path]
            wait_until(lambda: running in marks_in(marks), child, "the request")
            child.send_signal(signal.SIGINT)
            # the listening socket closes as the drain begins; the held request keeps it waiting
            wait_until(lambda: not listening(port), child, "the drain")
            child.send_signal(signal.SIGINT)
            if third_signal:
                wait_until(lambda: "shutdown hook ran" in marks_in(marks), child, "the hook")
                child.send_signal(signal.SIGINT)
            last_signal = time.monotonic()
            _, stderr = child.communicate(timeout=LIMIT)
            took = time.monotonic() - last_signal
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    return child.returncode, marks_in(marks), stderr.decode(), took


def test_a_second_sigint_while_draining_still_runs_the_hook_before_the_bridge_stops(tmp_path):
    status, lines, stderr, _ = forced_while_draining(tmp_path, False, third_signal=False)

    expected = ["started", "request running", "shutdown hook ran", "bridge stopped"]
    assert lines == [*expected, "runtime stopped"], stderr
    assert status == -signal.SIGINT, stderr


def test_a_third_sigint_ends_serve_while_the_hook_waits_for_the_pump(tmp_path):
    from growbridge.runtime_auto import SHUTDOWN_HOOK_SECONDS

    status, lines, stderr, took = forced_while_draining(tmp_path, True, third_signal=True)

    assert lines[:3] == ["started", "request running", "shutdown hook ran"], stderr
    assert lines[-1] == "runtime stopped", stderr  # the runtime still stops on the way out
    assert status == -signal.SIGINT, stderr
    assert took < SHUTDOWN_HOOK_SECONDS / 2, stderr  # it did not wait out the hook's time


def test_a_forced_exit_cancels_a_long_irrigation_so_its_pump_off_comes_before_the_bridge_stops(
    tmp_path,
):
    """A second SIGINT while draining forces the exit: uvicorn then stops waiting for requests
    (on Python 3.11 at once), and the person's irrigation still running must be cancelled there,
    so its own pump-off goes out over the open bridge instead of after the bridge stopped."""
    from growbridge.cli import GRACEFUL_SHUTDOWN_SECONDS

    status, lines, stderr, took = forced_while_draining(
        tmp_path, False, third_signal=False, path="/irrigate"
    )

    assert "pump off on a closed bridge" not in lines, stderr
    assert lines[:2] == ["started", "irrigation running"], stderr
    assert sorted(lines[2:4]) == ["pump off", "shutdown hook ran"], stderr
    assert lines[4:] == ["bridge stopped", "runtime stopped"], stderr
    assert status == -signal.SIGINT, stderr
    assert took < GRACEFUL_SHUTDOWN_SECONDS, stderr  # forced: nothing waited out
