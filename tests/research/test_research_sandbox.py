import json
import os
import signal
import socket
import sys
import textwrap
import time
from pathlib import Path

import pytest

from growbridge.ports import Denied
from growbridge.research import sandbox_limits
from growbridge.research.sandbox import (
    SANDBOX_EXEC,
    BubblewrapSandbox,
    RefusingSandbox,
    SeatbeltSandbox,
    bubblewrap_unavailable,
    build_profile,
    make_sandbox,
)
from growbridge.research.sandbox_limits import (
    Limits,
    SandboxResult,
    execute_captured,
    footprint,
    named_stop,
)

needs_seatbelt = pytest.mark.skipif(
    sys.platform != "darwin" or not os.path.exists(SANDBOX_EXEC),
    reason="sandbox-exec is only available on macOS",
)
FAKE_CREDENTIAL = "fake-secret-for-test-0000"
TIMEOUT = 5.0


@pytest.fixture
def dirs(tmp_path):
    snapshot = tmp_path / "snapshot"
    out = tmp_path / "out"
    snapshot.mkdir()
    out.mkdir()
    (snapshot / "samples.jsonl").write_text('{"v": 1}\n')
    return snapshot, out


def write_script(tmp_path, body: str):
    path = tmp_path / "job.py"
    path.write_text(textwrap.dedent(body))
    return path


def test_refusing_sandbox_denies_every_run(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(tmp_path, "print('x')")

    with pytest.raises(Denied) as caught:
        RefusingSandbox().run(script, snapshot, out, TIMEOUT)

    assert caught.value.code == "sandbox_unavailable"


def test_make_sandbox_picks_a_backend_for_this_platform():
    backend = make_sandbox()

    if sys.platform == "darwin" and os.path.exists(SANDBOX_EXEC):
        assert isinstance(backend, SeatbeltSandbox)
    elif sys.platform.startswith("linux") and bubblewrap_unavailable() is None:
        assert isinstance(backend, BubblewrapSandbox)
    else:
        assert isinstance(backend, RefusingSandbox)


@needs_seatbelt
def test_sandbox_runs_a_script_that_reads_the_snapshot_and_writes_the_output(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import pathlib, sys
        text = pathlib.Path(sys.argv[1], "samples.jsonl").read_text()
        pathlib.Path(sys.argv[2], "result.txt").write_text(text.upper())
        print("finished")
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "finished" in result.stdout
    assert (out / "result.txt").read_text() == '{"V": 1}\n'


@needs_seatbelt
def test_network_access_from_the_sandbox_fails(tmp_path, dirs):
    snapshot, out = dirs
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    script = write_script(
        tmp_path,
        f"""
        import json, pathlib, socket, sys
        try:
            socket.create_connection(("127.0.0.1", {port}), timeout=2).close()
            outcome = "connected"
        except OSError as error:
            outcome = "blocked: " + type(error).__name__
        pathlib.Path(sys.argv[2], "net.json").write_text(json.dumps(outcome))
        """,
    )
    try:
        result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)
    finally:
        listener.close()

    assert result.exit_code == 0, result.stderr
    assert json.loads((out / "net.json").read_text()).startswith("blocked")


@needs_seatbelt
def test_writing_into_the_snapshot_directory_fails(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import pathlib, sys
        pathlib.Path(sys.argv[1], "samples.jsonl").write_text("tampered")
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code != 0
    assert (snapshot / "samples.jsonl").read_text() == '{"v": 1}\n'


@needs_seatbelt
def test_writing_next_to_the_output_directory_fails(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import pathlib, sys
        pathlib.Path(sys.argv[2]).parent.joinpath("escape.txt").write_text("x")
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code != 0
    assert not (tmp_path / "escape.txt").exists()


@needs_seatbelt
def test_the_child_cannot_see_credentials_from_the_parent_environment(tmp_path, dirs, monkeypatch):
    monkeypatch.setenv("FAKE_CREDENTIAL", FAKE_CREDENTIAL)
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import json, os, pathlib, sys
        pathlib.Path(sys.argv[2], "env.json").write_text(json.dumps(dict(os.environ)))
        print(os.environ.get("FAKE_CREDENTIAL"))
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert FAKE_CREDENTIAL not in result.stdout
    assert "None" in result.stdout
    assert FAKE_CREDENTIAL not in (out / "env.json").read_text()


@needs_seatbelt
def test_links_the_script_leaves_in_the_output_are_removed_and_reported(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import os, pathlib, sys
        os.symlink("/etc/hosts", os.path.join(sys.argv[2], "leak.txt"))
        pathlib.Path(sys.argv[2], "kept.txt").write_text("kept")
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert sorted(path.name for path in out.iterdir()) == ["kept.txt"]
    assert "leak.txt" in result.stderr


@needs_seatbelt
def test_a_script_that_runs_too_long_is_stopped(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(tmp_path, "import time\ntime.sleep(30)\n")

    result = SeatbeltSandbox().run(script, snapshot, out, 1.0)

    assert result.timed_out is True
    assert result.exit_code != 0


@needs_seatbelt
def test_the_script_cannot_start_another_process(tmp_path, dirs):
    """A child could outlive the script and change the output after the host has checked it;
    macOS has no PID namespace to end it, so the script must be the only process."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import json, os, subprocess, sys
        child = [sys.executable, "-c", "pass"]
        attempts = {
            "fork": lambda: os.fork() or os._exit(0),
            "posix_spawn": lambda: os.posix_spawn(sys.executable, child, {}),
            "subprocess": lambda: subprocess.run(child),
        }
        outcomes = {}
        for name, attempt in attempts.items():
            try:
                attempt()
                outcomes[name] = "started"
            except PermissionError:
                outcomes[name] = "denied"
        print(json.dumps(outcomes))
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    attempts = ["fork", "posix_spawn", "subprocess"]
    assert json.loads(result.stdout) == dict.fromkeys(attempts, "denied")


FAKE_TOKEN = "fake-bridge-token-0000"


@pytest.fixture
def secret_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("secret_root")  # not under the script's directory
    (root / "token").write_text(FAKE_TOKEN)
    return root


def test_default_deny_list_contains_the_home_directory():
    assert Path.home().resolve() in SeatbeltSandbox().deny_read


@needs_seatbelt
def test_a_file_under_a_denied_root_cannot_be_read(tmp_path, dirs, secret_root):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        f"""
        import pathlib, sys
        text = pathlib.Path({str(secret_root / "token")!r}).read_text()
        pathlib.Path(sys.argv[2], "stolen.txt").write_text(text)
        print(text)
        """,
    )

    result = SeatbeltSandbox(deny_read=[secret_root]).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code != 0
    assert FAKE_TOKEN not in result.stdout
    assert not (out / "stolen.txt").exists()


@needs_seatbelt
def test_denied_roots_cannot_be_listed_or_copied_either(tmp_path, dirs, secret_root):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        f"""
        import os, pathlib, shutil, sys
        for step in (
            lambda: os.listdir({str(secret_root)!r}),
            lambda: shutil.copy({str(secret_root / "token")!r}, sys.argv[2]),
        ):
            try:
                step()
                print("LEAK")
            except OSError:
                print("blocked")
        """,
    )

    result = SeatbeltSandbox(deny_read=[secret_root]).run(script, snapshot, out, TIMEOUT)

    assert "LEAK" not in result.stdout
    assert result.stdout.count("blocked") == 2
    assert list(out.iterdir()) == []


@needs_seatbelt
def test_snapshot_and_output_stay_usable_inside_a_denied_root(tmp_path, secret_root):
    snapshot = secret_root / "snapshot"
    out = secret_root / "out"
    snapshot.mkdir()
    out.mkdir()
    (snapshot / "samples.jsonl").write_text("rows")
    script = write_script(
        tmp_path,
        """
        import pathlib, sys
        text = pathlib.Path(sys.argv[1], "samples.jsonl").read_text()
        pathlib.Path(sys.argv[2], "copy.txt").write_text(text)
        """,
    )

    result = SeatbeltSandbox(deny_read=[secret_root]).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert (out / "copy.txt").read_text() == "rows"


@needs_seatbelt
def test_the_default_profile_denies_home_but_python_still_starts(tmp_path, dirs):
    snapshot, out = dirs
    probe = Path.home() / ".zshrc"
    script = write_script(
        tmp_path,
        f"""
        import pathlib
        try:
            pathlib.Path({str(probe)!r}).read_bytes()
            print("LEAK")
        except OSError:
            print("blocked")
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "blocked" in result.stdout


@needs_seatbelt
def test_the_script_cannot_signal_other_processes(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import os
        try:
            os.kill(os.getppid(), 0)
            print("LEAK")
        except OSError:
            print("blocked")
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "blocked" in result.stdout
    assert "LEAK" not in result.stdout


@needs_seatbelt
def test_a_file_in_an_unrelated_directory_cannot_be_read(tmp_path, dirs, tmp_path_factory):
    snapshot, out = dirs
    elsewhere = tmp_path_factory.mktemp("growbridge-helper")
    pid_file = elsewhere / "helper.pid"
    pid_file.write_text("12345")
    script = write_script(
        tmp_path,
        f"""
        import pathlib
        try:
            print(pathlib.Path({str(pid_file)!r}).read_text())
        except OSError:
            print("blocked")
        """,
    )

    result = SeatbeltSandbox(deny_read=[]).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "12345" not in result.stdout
    assert "blocked" in result.stdout


@needs_seatbelt
def test_standard_library_imports_still_work_under_deny_by_default(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import json, statistics, csv, datetime, math, sqlite3
        print(statistics.fmean([1, 2, 3]))
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "2.0" in result.stdout


@needs_seatbelt
def test_a_data_directory_outside_home_is_unreadable_except_the_mounted_snapshot(
    tmp_path, tmp_path_factory
):
    """The runtime denies ``data_dir`` wherever it lives; only the snapshot mounted for the run
    and the run's own folder are allowed back (seatbelt applies the last matching rule)."""
    data_dir = tmp_path_factory.mktemp("data_dir")  # not under $HOME
    assert Path.home().resolve() not in data_dir.resolve().parents
    own = data_dir / "archive" / "snapshots" / "own"
    other = data_dir / "archive" / "snapshots" / "other"
    own.mkdir(parents=True)
    other.mkdir(parents=True)
    (own / "measurements.jsonl").write_text("own rows")
    (other / "measurements.jsonl").write_text("HELD-OUT-ROWS")
    (data_dir / "agents.db").write_text("DATABASE-CONTENT")
    out = data_dir / "analysis" / "run-1" / "out"
    out.mkdir(parents=True)
    script = write_script(
        tmp_path,
        f"""
        import pathlib, sys
        def attempt(path):
            try:
                return pathlib.Path(path).read_text()
            except OSError:
                return "blocked"
        print("own:", attempt(sys.argv[1] + "/measurements.jsonl"))
        print("sibling:", attempt({str(other / "measurements.jsonl")!r}))
        print("database:", attempt({str(data_dir / "agents.db")!r}))
        print("parent listing:", attempt({str(data_dir / "archive")!r}))
        pathlib.Path(sys.argv[2], "result.txt").write_text("written")
        """,
    )

    result = SeatbeltSandbox(deny_read=[data_dir]).run(script, own, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "own: own rows" in result.stdout
    assert "sibling: blocked" in result.stdout
    assert "database: blocked" in result.stdout
    assert "HELD-OUT-ROWS" not in result.stdout and "DATABASE-CONTENT" not in result.stdout
    assert (out / "result.txt").read_text() == "written"


# --- deny by default ---------------------------------------------------------------------------


def test_the_profile_denies_by_default_and_runs_only_the_given_programs():
    programs = [Path("/opt/py/bin/python3"), Path("/opt/py/Python.app/Contents/MacOS/Python")]

    profile, definitions = build_profile([], [], programs)

    assert "(deny default)" in profile and "(allow default)" not in profile
    exec_rules = [line for line in profile.splitlines() if "process-exec" in line]
    assert exec_rules == [
        '(allow process-exec (literal (param "EXEC0")))',
        '(allow process-exec (literal (param "EXEC1")))',
    ]
    assert {f"EXEC0={programs[0]}", f"EXEC1={programs[1]}"} <= set(definitions)
    assert not any("fork" in line or "network" in line for line in profile.splitlines())


@needs_seatbelt
def test_the_script_cannot_replace_itself_with_another_program(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import os
        try:
            os.execv("/usr/bin/true", ["true"])
        except PermissionError:
            print("blocked")
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.stdout.strip() == "blocked", (result.exit_code, result.stderr)


@needs_seatbelt
def test_the_script_cannot_reach_system_services(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import ctypes
        libc = ctypes.CDLL(None)
        libc.bootstrap_look_up.argtypes = [
            ctypes.c_uint, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint)
        ]
        port = ctypes.c_uint.in_dll(libc, "bootstrap_port")
        service = ctypes.c_uint(0)
        name = b"com.apple.system.notification_center"
        print("lookup", libc.bootstrap_look_up(port, name, ctypes.byref(service)))
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert int(result.stdout.split()[-1]) != 0  # 0 is KERN_SUCCESS: the service was reached


@needs_seatbelt
def test_the_script_cannot_open_the_terminal(tmp_path, dirs):
    """It stays in the server's session; only the device nodes Python needs are readable."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import os
        try:
            os.close(os.open("/dev/tty", os.O_RDONLY))
            print("opened")
        except PermissionError:
            print("blocked")
        except OSError as error:
            print("other", error.errno)
        with open("/dev/urandom", "rb") as source, open("/dev/null", "wb") as sink:
            sink.write(source.read(16))
        """,
    )

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "blocked", (result.stdout, result.stderr)


# --- limits ------------------------------------------------------------------------------------


@needs_seatbelt
def test_limits_are_set_inside_the_sandbox_before_the_script_runs(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import resource
        for name in ("RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE"):
            print(name, *resource.getrlimit(getattr(resource, name)))
        """,
    )
    limits = Limits(file_bytes=1 << 20, open_files=64, cpu_seconds=7)

    result = SeatbeltSandbox(limits=limits).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines() == [
        "RLIMIT_CPU 7 8",  # the hard limit a second above the soft one
        "RLIMIT_FSIZE 1048576 1048576",
        "RLIMIT_NOFILE 64 64",
    ]


def test_by_default_a_run_may_use_its_timeout_of_cpu_time_on_every_cpu():
    """A numeric library's thread pool spends CPU time on every core at once: the wall-clock
    timeout, not the CPU limit, is what bounds a run that is not stuck."""
    cpus = os.cpu_count() or 1

    pairs = Limits().rlimits(4.2)

    assert pairs == {
        "cpu": f"{5 * cpus}:{5 * cpus + 1}",
        "fsize": f"{64 * 1024**2}:{64 * 1024**2}",
        "nofile": "256:256",
    }


@pytest.mark.parametrize("field", ["file_bytes", "open_files", "cpu_seconds"])
def test_limits_must_be_positive(field):
    with pytest.raises(ValueError):
        Limits(**{field: 0})


@needs_seatbelt
def test_a_file_larger_than_the_cap_cannot_be_written(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import pathlib, sys
        try:
            pathlib.Path(sys.argv[2], "big.bin").write_bytes(b"x" * (2 << 20))
            print("written")
        except OSError:
            print("too large")
        """,
    )

    result = SeatbeltSandbox(limits=Limits(file_bytes=1 << 20)).run(script, snapshot, out, TIMEOUT)

    assert result.stdout.strip() == "too large", result.stderr
    assert (out / "big.bin").stat().st_size <= 1 << 20


@needs_seatbelt
def test_a_script_past_its_cpu_limit_is_stopped_and_the_limit_named(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(tmp_path, "print('started', flush=True)\nwhile True:\n    pass\n")

    result = SeatbeltSandbox(limits=Limits(cpu_seconds=1)).run(script, snapshot, out, 20.0)

    assert (result.stopped_by, result.timed_out) == ("cpu", False)
    assert result.exit_code == -signal.SIGXCPU  # the exit status is kept
    assert result.stdout.strip() == "started"
    assert "CPU" in result.stderr


@needs_seatbelt
def test_a_script_over_the_memory_cap_is_stopped_and_the_limit_named(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import time
        print("filling", flush=True)
        block = bytearray(1 << 30)
        for index in range(0, len(block), 4096):  # touch every page so it is resident
            block[index] = 1
        time.sleep(60)
        """,
    )

    started = time.monotonic()
    result = SeatbeltSandbox(memory_limit=256 * 1024**2).run(script, snapshot, out, 30.0)

    assert (result.stopped_by, result.timed_out) == ("memory", False)
    assert time.monotonic() - started < 20
    assert result.stdout.strip() == "filling"
    assert "memory" in result.stderr


@needs_seatbelt
def test_a_timed_out_run_names_the_timeout_and_keeps_its_output(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(tmp_path, "import time\nprint('started', flush=True)\ntime.sleep(60)\n")

    result = SeatbeltSandbox().run(script, snapshot, out, 1.0)

    assert (result.timed_out, result.stopped_by) == (True, "timeout")
    assert result.stdout.strip() == "started"


def test_a_run_that_ends_by_itself_names_no_limit(tmp_path):
    result = execute_captured([sys.executable, "-I", "-c", "raise SystemExit(3)"], tmp_path, 20.0)

    assert (result.exit_code, result.timed_out, result.stopped_by) == (3, False, None)


@pytest.mark.parametrize(
    "exit_code, timed_out, expected",
    [
        (-signal.SIGXCPU, False, "cpu"),
        (1, False, None),
        (-signal.SIGXCPU, True, "timeout"),  # a timeout already named stays named
    ],
)
def test_the_exit_status_names_the_limit_only_when_nothing_else_did(exit_code, timed_out, expected):
    stopped = "timeout" if timed_out else None
    result = SandboxResult(exit_code, "", "", timed_out, stopped)

    named = named_stop(result, {-signal.SIGXCPU: "cpu"})

    assert named.stopped_by == expected and named.exit_code == exit_code


# --- the server's process group ----------------------------------------------------------------


def test_a_run_stays_in_the_callers_process_group(tmp_path):
    """Ctrl-C on the server, and a service manager stopping it, reach the run as well."""
    code = "import os; print(os.getpgrp())"

    result = execute_captured([sys.executable, "-I", "-c", code], tmp_path, 20.0)

    assert result.exit_code == 0, result.stderr
    assert int(result.stdout) == os.getpgrp()


@needs_seatbelt
def test_the_script_stays_in_the_servers_process_group(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(tmp_path, "import os\nprint(os.getpgrp())\n")

    result = SeatbeltSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert int(result.stdout) == os.getpgrp()


# --- memory footprint --------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS only")
def test_the_footprint_of_this_process_is_its_physical_memory():
    assert footprint(os.getpid()) > 1 << 20


@pytest.mark.skipif(sys.platform == "darwin", reason="off macOS the footprint is not read")
def test_the_footprint_is_unknown_off_macos():
    assert footprint(os.getpid()) is None


def test_a_watched_run_whose_memory_cannot_be_read_is_stopped(tmp_path, monkeypatch):
    """A cap that cannot be checked stops the run rather than letting it go unwatched."""
    monkeypatch.setattr(sandbox_limits, "footprint", lambda pid: None)
    code = "import time; print('started', flush=True); time.sleep(30)"

    started = time.monotonic()
    result = execute_captured(
        [sys.executable, "-I", "-c", code], tmp_path, 20.0, memory_limit=1 << 30
    )

    assert (result.stopped_by, result.timed_out, result.exit_code) == ("memory", False, -1)
    assert time.monotonic() - started < 10
    assert "could not be read" in result.stderr


class _FinishedChild:
    pid = 0
    returncode = None

    def poll(self):
        return 0  # reaped: its footprint is gone with it


class _RunningChild:
    pid = 0
    returncode = None

    def poll(self):
        return None


class _ReapedChild(_RunningChild):
    returncode = 0  # reaped earlier: its process id may already be another process's


def test_an_unreadable_footprint_stops_only_a_child_still_running(monkeypatch):
    monkeypatch.setattr(sandbox_limits, "footprint", lambda pid: None)

    assert sandbox_limits._memory_watch(_FinishedChild(), 1 << 30)() is None
    assert sandbox_limits._memory_watch(_RunningChild(), 1 << 30)() is not None


def test_the_footprint_of_a_reaped_child_is_never_read(monkeypatch):
    monkeypatch.setattr(sandbox_limits, "footprint", lambda pid: 1 << 40)

    assert sandbox_limits._memory_watch(_ReapedChild(), 1 << 30)() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS only")
def test_a_watched_run_that_ends_by_itself_names_no_limit(tmp_path):
    command = [sys.executable, "-I", "-c", "raise SystemExit(3)"]

    result = execute_captured(command, tmp_path, 20.0, memory_limit=1 << 30)

    assert (result.exit_code, result.timed_out, result.stopped_by) == (3, False, None)
