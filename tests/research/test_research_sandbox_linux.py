"""The Linux backend (bubblewrap): the same contract as the macOS one.

The isolation tests run only where ``bwrap`` works; the factory and argument tests run everywhere.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import pytest

from growbridge.ports import Denied
from growbridge.research import sandbox as sandbox_module
from growbridge.research.sandbox import (
    BubblewrapSandbox,
    RefusingSandbox,
    bubblewrap_args,
    bubblewrap_unavailable,
    make_sandbox,
)
from growbridge.research.sandbox_limits import Limits, SandboxResult, named_stop

FAKE_CREDENTIAL = "fake-secret-for-test-0000"
FAKE_TOKEN = "fake-bridge-token-0000"
TIMEOUT = 10.0


def host_runs_bwrap() -> bool:
    """Whether this host can run bwrap with a user namespace at all, judged without the backend's
    own options or self-test: a regression in those must fail these tests, never skip them."""
    binaries = (sandbox_module.BWRAP, sandbox_module.PRLIMIT)
    if not sys.platform.startswith("linux") or not all(os.access(b, os.X_OK) for b in binaries):
        return False
    command = [sandbox_module.BWRAP, "--unshare-user", "--ro-bind", "/", "/", "--dev", "/dev"]
    try:
        done = subprocess.run(
            [*command, sys.executable, "-c", "pass"],
            env={},
            capture_output=True,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def runtime_dir() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def host_runs_user_scope() -> bool:
    """Whether this host can start a systemd user scope whose memory and task limits apply,
    judged without the backend: a user manager must run and delegate those controllers."""
    if not sys.platform.startswith("linux") or not os.access(sandbox_module.SYSTEMD_RUN, os.X_OK):
        return False
    limits = ["--property=MemoryMax=64M", "--property=TasksMax=8"]
    read = (
        "import pathlib; group = pathlib.Path('/sys/fs/cgroup' + pathlib.Path("
        "'/proc/self/cgroup').read_text().split(':', 2)[2].strip()); "
        "print(*((group / name).read_text().strip() for name in ('memory.max', 'pids.max')))"
    )
    scope = [sandbox_module.SYSTEMD_RUN, "--user", "--scope", "--quiet", "--collect", *limits]
    try:
        done = subprocess.run(
            [*scope, "--", sys.executable, "-c", read],
            env={"XDG_RUNTIME_DIR": runtime_dir()},
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.stdout.split() == [str(64 * 1024**2), "8"]


needs_bwrap = pytest.mark.skipif(
    not (host_runs_bwrap() and host_runs_user_scope()),
    reason="this host cannot run bwrap in a systemd user scope",
)


@pytest.fixture
def dirs(tmp_path):
    snapshot = tmp_path / "snapshot"
    out = tmp_path / "out"
    snapshot.mkdir()
    out.mkdir()
    (snapshot / "samples.jsonl").write_text('{"v": 1}\n')
    return snapshot, out


@pytest.fixture
def secret_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("secret_root")  # not under the script's directory
    (root / "token").write_text(FAKE_TOKEN)
    return root


def write_script(tmp_path, body: str):
    path = tmp_path / "job.py"
    path.write_text(textwrap.dedent(body))
    return path


# --- isolation, on a host where bwrap works ---------------------------------------------------


@needs_bwrap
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

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "finished" in result.stdout
    assert (out / "result.txt").read_text() == '{"V": 1}\n'


@needs_bwrap
def test_the_sandbox_has_no_network_interface_but_loopback(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import json, socket
        print(json.dumps([name for _index, name in socket.if_nameindex()]))
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == ["lo"]


@needs_bwrap
def test_a_listener_on_the_host_loopback_is_unreachable(tmp_path, dirs):
    snapshot, out = dirs
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    script = write_script(
        tmp_path,
        f"""
        import socket
        try:
            socket.create_connection(("127.0.0.1", {port}), timeout=2).close()
            print("LEAK")
        except OSError as error:
            print("blocked", type(error).__name__)
        """,
    )
    try:
        result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)
    finally:
        listener.close()

    assert result.exit_code == 0, result.stderr
    assert "blocked" in result.stdout
    assert "LEAK" not in result.stdout


@needs_bwrap
def test_an_abstract_unix_socket_on_the_host_is_unreachable(tmp_path, dirs):
    """Abstract sockets (D-Bus, X11) belong to the network namespace, not to the filesystem."""
    snapshot, out = dirs
    name = f"\0growbridge-test-{uuid.uuid4().hex}"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(name)
    listener.listen(1)
    script = write_script(
        tmp_path,
        f"""
        import socket
        client = socket.socket(socket.AF_UNIX)
        try:
            client.connect({name!r})
            print("LEAK")
        except OSError as error:
            print("blocked", type(error).__name__)
        """,
    )
    try:
        result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)
    finally:
        listener.close()

    assert result.exit_code == 0, result.stderr
    assert "blocked" in result.stdout
    assert "LEAK" not in result.stdout


@needs_bwrap
def test_writing_into_the_snapshot_directory_fails(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import pathlib, sys
        pathlib.Path(sys.argv[1], "samples.jsonl").write_text("tampered")
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code != 0
    assert (snapshot / "samples.jsonl").read_text() == '{"v": 1}\n'


@needs_bwrap
def test_writing_next_to_the_output_directory_fails(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import pathlib, sys
        pathlib.Path(sys.argv[2]).parent.joinpath("escape.txt").write_text("x")
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code != 0
    assert not (tmp_path / "escape.txt").exists()


@needs_bwrap
def test_the_sandbox_root_and_dev_are_read_only(tmp_path, dirs):
    """bwrap builds its root on a writable tmpfs; nothing but ``out_dir`` may stay writable."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        for path in ("/escape.txt", "/dev/escape", "/dev/shm/escape", "/tmp/escape"):
            try:
                open(path, "w").close()
                print("LEAK", path)
            except OSError:
                print("blocked", path)
        with open("/dev/null", "w") as sink:
            sink.write("discarded")
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "LEAK" not in result.stdout
    assert result.stdout.count("blocked") == 4


@needs_bwrap
def test_a_file_in_an_unrelated_directory_cannot_be_read(tmp_path, dirs, secret_root):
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

    result = BubblewrapSandbox(deny_read=[]).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code != 0
    assert FAKE_TOKEN not in result.stdout
    assert not (out / "stolen.txt").exists()


def first_file_in_home() -> Path | None:
    for entry in sorted(Path.home().iterdir()):
        if entry.is_file() and not entry.is_symlink():
            return entry
    return None


@needs_bwrap
def test_files_in_the_home_directory_cannot_be_read(tmp_path, dirs):
    probe = first_file_in_home()
    if probe is None:
        pytest.skip("the home directory holds no regular file to probe")
    snapshot, out = dirs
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

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "blocked" in result.stdout
    assert "LEAK" not in result.stdout


@needs_bwrap
def test_only_the_mounted_snapshot_of_the_data_directory_is_readable(tmp_path, tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("data_dir")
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
        pathlib.Path(sys.argv[2], "result.txt").write_text("written")
        """,
    )

    result = BubblewrapSandbox(deny_read=[data_dir]).run(script, own, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "own: own rows" in result.stdout
    assert "sibling: blocked" in result.stdout
    assert "database: blocked" in result.stdout
    assert "HELD-OUT-ROWS" not in result.stdout and "DATABASE-CONTENT" not in result.stdout
    assert (out / "result.txt").read_text() == "written"


@needs_bwrap
def test_a_denied_root_inside_the_interpreter_installation_stays_unreadable(
    tmp_path, dirs, tmp_path_factory, monkeypatch
):
    """The installation is mounted whole; a denied root inside it is masked, its rest is not."""
    snapshot, out = dirs
    install = tmp_path_factory.mktemp("install")
    (install / "lib").mkdir()
    (install / "lib" / "module.txt").write_text("visible")
    denied = install / "data"
    denied.mkdir()
    (denied / "token").write_text(FAKE_TOKEN)
    real_roots = sandbox_module._interpreter_roots
    monkeypatch.setattr(sandbox_module, "_interpreter_roots", lambda: [*real_roots(), install])
    script = write_script(
        tmp_path,
        f"""
        import pathlib
        def attempt(path):
            try:
                return pathlib.Path(path).read_text()
            except OSError:
                return "blocked"
        print("sibling:", attempt({str(install / "lib" / "module.txt")!r}))
        print("denied:", attempt({str(denied / "token")!r}))
        """,
    )

    result = BubblewrapSandbox(deny_read=[denied]).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "sibling: visible" in result.stdout
    assert "denied: blocked" in result.stdout
    assert FAKE_TOKEN not in result.stdout


@needs_bwrap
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

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert FAKE_CREDENTIAL not in result.stdout
    assert "None" in result.stdout
    assert FAKE_CREDENTIAL not in (out / "env.json").read_text()


@needs_bwrap
def test_host_processes_are_invisible_and_cannot_be_signalled(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        f"""
        import os
        try:
            os.kill({os.getpid()}, 0)
            print("LEAK")
        except OSError:
            print("blocked")
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "blocked" in result.stdout
    assert "LEAK" not in result.stdout


@needs_bwrap
def test_the_script_inherits_no_file_descriptor_but_its_standard_streams(tmp_path, dirs):
    """Neither the server's files nor bwrap's info pipe, which a script could otherwise forge."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import os
        def is_open(fd):
            try:
                os.fstat(fd)
            except OSError:
                return False
            return True
        print([fd for fd in range(3, 1024) if is_open(fd)])
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "[]"


@needs_bwrap
def test_the_script_holds_no_capabilities_and_cannot_gain_privileges(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import json
        wanted = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb", "NoNewPrivs")
        fields = dict(line.split(":", 1) for line in open("/proc/self/status"))
        print(json.dumps({key: fields[key].strip() for key in wanted}))
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    status = json.loads(result.stdout)
    assert status.pop("NoNewPrivs") == "1"
    assert set(status.values()) == {"0000000000000000"}


@needs_bwrap
def test_no_shell_or_system_binary_is_reachable(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import subprocess
        try:
            subprocess.run(["/bin/sh", "-c", "true"], check=True)
            print("LEAK")
        except OSError:
            print("blocked")
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "blocked" in result.stdout


@needs_bwrap
def test_a_script_that_runs_too_long_is_stopped_with_its_children(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import os, pathlib, sys, time
        if os.fork() == 0:
            time.sleep(2)
            pathlib.Path(sys.argv[2], "late.txt").write_text("the child outlived the run")
            os._exit(0)
        time.sleep(30)
        """,
    )

    started = time.monotonic()
    result = BubblewrapSandbox().run(script, snapshot, out, 1.0)
    time.sleep(3)  # longer than the child would have slept

    assert (result.timed_out, result.stopped_by) == (True, "timeout")
    assert result.exit_code != 0
    assert time.monotonic() - started < 10
    assert not (out / "late.txt").exists()


@needs_bwrap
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

    result = BubblewrapSandbox(limits=limits).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines() == [
        "RLIMIT_CPU 7 8",  # SIGXCPU at the soft limit names it; the kernel kills at the hard one
        "RLIMIT_FSIZE 1048576 1048576",
        "RLIMIT_NOFILE 64 64",
    ]


@needs_bwrap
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

    sandbox = BubblewrapSandbox(limits=Limits(file_bytes=1 << 20))
    result = sandbox.run(script, snapshot, out, TIMEOUT)

    assert result.stdout.strip() == "too large", result.stderr
    assert (out / "big.bin").stat().st_size <= 1 << 20


@needs_bwrap
def test_a_script_past_its_cpu_limit_is_stopped_and_the_limit_named(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(tmp_path, "print('started', flush=True)\nwhile True:\n    pass\n")

    sandbox = BubblewrapSandbox(limits=Limits(cpu_seconds=1))
    result = sandbox.run(script, snapshot, out, 20.0)

    assert (result.stopped_by, result.timed_out) == ("cpu", False), result
    assert result.exit_code == 128 + signal.SIGXCPU  # as bwrap reports it; the status is kept
    assert result.stdout.strip() == "started"


def test_the_launcher_sets_every_limit_soft_and_hard():
    limits = Limits(file_bytes=1 << 20, open_files=64, cpu_seconds=7)

    options = sandbox_module.prlimit_options(512 * MIB, limits, TIMEOUT)

    assert options == [
        "--as=536870912",
        "--core=0",
        "--cpu=7:8",
        "--fsize=1048576:1048576",
        "--nofile=64:64",
        "--",
    ]


@pytest.mark.parametrize(
    "exit_code, expected",
    [
        (128 + signal.SIGXCPU, "cpu"),
        (128 + signal.SIGKILL, "memory"),  # the kernel's memory cap ended the script
        (-signal.SIGKILL, "memory"),
        (-signal.SIGTERM, "memory"),  # systemd stopped the scope after the kill
        (1, None),
    ],
)
def test_the_exit_status_of_a_bwrap_run_names_the_limit(exit_code, expected):
    result = SandboxResult(exit_code, "", "", False)

    assert named_stop(result, sandbox_module.BWRAP_EXITS).stopped_by == expected


@needs_bwrap
def test_nothing_in_the_output_changes_after_a_timed_out_run_returns(tmp_path, dirs):
    """The run is recorded when ``run`` returns: no process of the script may still be writing."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import itertools, os, pathlib, sys
        out = pathlib.Path(sys.argv[2])
        for _ in range(4):
            if os.fork() == 0:
                break
        for count in itertools.count():
            (out / f"{os.getpid()}-{count % 50}").write_text(str(count))
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, 1.0)
    before = {path.name: path.read_text() for path in out.iterdir()}
    time.sleep(1)
    after = {path.name: path.read_text() for path in out.iterdir()}

    assert result.timed_out is True
    assert before and before == after


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_await_exit_returns_only_once_the_process_has_exited():
    """The kernel ends a PID namespace's init only after the rest of the namespace, so an init
    that is a zombie or gone means no process of the script is left."""
    sleeper = subprocess.Popen(["sleep", "0.5"])  # not reaped: it becomes a zombie
    try:
        started = time.monotonic()
        assert sandbox_module._await_exit(sleeper.pid) is True
        assert time.monotonic() - started >= 0.4
    finally:
        sleeper.wait()

    started = time.monotonic()
    assert sandbox_module._await_exit(sleeper.pid) is True  # reaped now, so gone
    assert time.monotonic() - started < 0.1


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_await_exit_reports_a_process_that_does_not_end_in_time(monkeypatch):
    monkeypatch.setattr(sandbox_module, "TEARDOWN_SECONDS", 0.2)
    sleeper = subprocess.Popen(["sleep", "5"])
    try:
        assert sandbox_module._await_exit(sleeper.pid) is False
    finally:
        sleeper.kill()
        sleeper.wait()


def make_out(tmp_path) -> Path:
    out = tmp_path / "out"
    out.mkdir()
    (out / "result.txt").write_text("42")
    return out


def test_a_run_whose_sandbox_has_ended_keeps_its_output(tmp_path, monkeypatch):
    out = make_out(tmp_path)
    monkeypatch.setattr(sandbox_module, "_await_exit", lambda pid: True)

    sandbox_module._confirm_teardown(4242, out)

    assert (out / "result.txt").read_text() == "42"


@pytest.mark.parametrize("init_pid, ended", [(4242, False), (None, True)])
def test_a_run_whose_processes_may_outlive_it_fails_and_its_output_is_deleted(
    tmp_path, monkeypatch, init_pid, ended
):
    """Fail closed: without proof that every process of the script has ended, one of them could
    still change ``out`` while the host reads it, so nothing may read it as the run's result."""
    out = make_out(tmp_path)
    monkeypatch.setattr(sandbox_module, "_await_exit", lambda pid: ended)

    with pytest.raises(sandbox_module.UnsafeOutput):
        sandbox_module._confirm_teardown(init_pid, out)

    assert not out.exists() and not (tmp_path / "out.unsafe").exists()


@needs_bwrap
def test_a_run_fails_when_its_sandbox_does_not_end_in_time(tmp_path, dirs, monkeypatch):
    snapshot, out = dirs
    monkeypatch.setattr(sandbox_module, "_await_exit", lambda pid: False)
    script = write_script(tmp_path, "print('done')")

    with pytest.raises(sandbox_module.UnsafeOutput):
        BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert not out.exists()


@needs_bwrap
def test_a_child_left_behind_by_a_finished_script_cannot_change_the_output(tmp_path, dirs):
    """The script exits normally while a child it detached keeps writing: the namespace ends
    with the script, so ``out`` is final when ``run`` returns."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import os, sys, time
        late = os.path.join(sys.argv[2], "late.txt")
        if os.fork() == 0:
            os.setsid()
            for count in range(1000):
                with open(late, "w") as handle:
                    handle.write(str(count))
                time.sleep(0.01)
            os._exit(0)
        time.sleep(0.3)
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)
    before = {path.name: path.read_text() for path in out.iterdir()}
    time.sleep(0.5)
    after = {path.name: path.read_text() for path in out.iterdir()}

    assert result.exit_code == 0, result.stderr
    assert "late.txt" in before and before == after


@needs_bwrap
def test_every_run_waits_for_the_init_that_bwrap_reports(tmp_path, dirs, monkeypatch):
    snapshot, out = dirs
    awaited: list[tuple[int, bool]] = []
    real_await = sandbox_module._await_exit

    def recording(pid: int) -> bool:
        ended = real_await(pid)
        awaited.append((pid, ended))
        return ended

    monkeypatch.setattr(sandbox_module, "_await_exit", recording)
    script = write_script(tmp_path, "print('done')")

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    [(pid, ended)] = awaited
    assert pid > 1 and ended is True
    assert process_state(pid) in (None, "Z", "X")


def process_state(pid: int) -> str | None:
    """The state letter in ``/proc/<pid>/stat``; None once the process is gone. A read races
    with the reaping: it can fail even after the file was seen, so any failure means gone."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return None


@needs_bwrap
def test_links_the_script_leaves_in_the_output_are_removed_and_reported(
    tmp_path, dirs, secret_root
):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        f"""
        import os, pathlib, sys
        os.symlink({str(secret_root / "token")!r}, os.path.join(sys.argv[2], "leak.txt"))
        pathlib.Path(sys.argv[2], "kept.txt").write_text("kept")
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert sorted(path.name for path in out.iterdir()) == ["kept.txt"]
    assert "leak.txt" in result.stderr


@needs_bwrap
def test_memory_beyond_the_limit_is_refused(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        try:
            block = bytearray(1024 ** 3)
            print("LEAK", len(block))
        except MemoryError:
            print("limited")
        """,
    )

    result = BubblewrapSandbox(memory_limit=512 * 1024**2).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "limited" in result.stdout


MIB = 1024**2
SMALL_CAP = 256 * MIB


KILLED = 128 + signal.SIGKILL  # how bwrap reports a script the OOM killer ended
# A newer systemd (as on CI's Ubuntu 26.04) also stops the scope after the OOM kill, so the
# launcher itself dies of SIGTERM; systemd 249 on the server leaves it to report KILLED.
STOPPED_SCOPE = -signal.SIGTERM


def assert_stopped_by_the_cap(result, out):
    """Positive evidence only: the fill started, then the kernel refused the memory or the run
    was killed, and the script had last reported holding between half the cap and the cap. A
    crash before or during the fill, or a stop far from the cap, must not pass for a cap."""
    assert "filling" in result.stdout, result.stderr
    assert result.exit_code in sandbox_module.KILLED_EXITS or "refused" in result.stdout, result
    assert not result.timed_out
    killed = result.exit_code in sandbox_module.KILLED_EXITS
    assert result.stopped_by == ("memory" if killed else None), result
    assert not (out / "survived").exists()
    held = sandbox_module._held_mib(result.stdout)
    assert SMALL_CAP // MIB // 2 <= held < SMALL_CAP // MIB, result


@needs_bwrap
def test_memory_held_in_an_anonymous_file_is_capped_too(tmp_path, dirs):
    """A memfd is not part of the address space, so only the cgroup can stop it. The call goes
    through libc: the standalone interpreter the server uses has no ``os.memfd_create``."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        f"""
        import ctypes, errno, os, sys
        libc = ctypes.CDLL(None, use_errno=True)
        held = libc.memfd_create(b"hold", 0)
        if held < 0:
            sys.exit("memfd_create failed: " + os.strerror(ctypes.get_errno()))
        print("filling", flush=True)
        block = b"x" * {MIB}
        try:
            for count in range(1, {2 * SMALL_CAP // MIB} + 1):
                os.write(held, block)
                print("held", count, flush=True)
        except OSError as error:
            if error.errno not in (errno.ENOMEM, errno.ENOSPC):
                raise
            print("refused", flush=True)
            sys.exit(0)
        open(os.path.join(sys.argv[2], "survived"), "w").close()
        """,
    )
    # one memfd is a file: its own size limit sits above the fill, so the cgroup is what stops it
    sandbox = BubblewrapSandbox(memory_limit=SMALL_CAP, limits=Limits(file_bytes=4 * SMALL_CAP))

    result = sandbox.run(script, snapshot, out, TIMEOUT)

    assert_stopped_by_the_cap(result, out)


@needs_bwrap
def test_memory_held_in_sysv_shared_memory_is_capped_too(tmp_path, dirs):
    """Segments attached, filled and detached one at a time never exceed the address space, but
    they stay allocated in the run's IPC namespace."""
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        f"""
        import ctypes, os, sys
        libc = ctypes.CDLL(None, use_errno=True)
        libc.shmat.restype = ctypes.c_void_p
        IPC_PRIVATE, IPC_CREAT, FAILED = 0, 0o1000, ctypes.c_void_p(-1).value
        segment = 64 * {MIB}
        for count in range({2 * SMALL_CAP // (64 * MIB)}):
            key = libc.shmget(IPC_PRIVATE, ctypes.c_size_t(segment), IPC_CREAT | 0o600)
            if key < 0:
                sys.exit("shmget failed: " + os.strerror(ctypes.get_errno()))
            address = libc.shmat(key, None, 0)
            if address in (None, FAILED):
                sys.exit("shmat failed: " + os.strerror(ctypes.get_errno()))
            if count == 0:
                print("filling", flush=True)
            ctypes.memset(address, 1, segment)
            libc.shmdt(ctypes.c_void_p(address))
            print("held", (count + 1) * 64, flush=True)
        open(os.path.join(sys.argv[2], "survived"), "w").close()
        """,
    )

    result = BubblewrapSandbox(memory_limit=SMALL_CAP).run(script, snapshot, out, TIMEOUT)

    assert_stopped_by_the_cap(result, out)


PROBE_CAP_MIB = sandbox_module.PROBE_MEMORY_BYTES // MIB


@pytest.mark.parametrize(
    "markers, held_mib, exit_code, proven",
    [
        ((), 0, 1, False),  # crashed before filling, as without os.memfd_create
        (("filling",), 10, 1, False),  # an exception while filling
        (("filling",), 10, 128 + signal.SIGSEGV, False),
        (("fill_failed",), 0, 3, False),
        (("filling", "uncapped"), 2 * PROBE_CAP_MIB, 0, False),
        (("filling",), PROBE_CAP_MIB - 16, KILLED, True),  # the OOM killer ended it at the cap
        (("filling",), PROBE_CAP_MIB - 16, STOPPED_SCOPE, True),  # and systemd stopped the scope
        (("filling", "refused"), PROBE_CAP_MIB - 16, 0, True),  # the kernel refused at the cap
        # stopped far below the cap, or past it: something else ended the fill, as the host's
        # own OOM killer or a full tmpfs would, so the cgroup limit is not proven
        (("filling",), 3, KILLED, False),
        (("filling", "refused"), 3, 0, False),
        (("filling",), PROBE_CAP_MIB + 44, KILLED, False),
        (("filling", "refused"), PROBE_CAP_MIB + 44, 0, False),
    ],
)
def test_the_memory_cap_counts_as_proven_only_on_positive_evidence(
    tmp_path, markers, held_mib, exit_code, proven
):
    for name in markers:
        (tmp_path / name).write_text("x")
    stdout = "".join(f"held {count}\n" for count in range(1, held_mib + 1))
    result = sandbox_module.SandboxResult(exit_code, stdout, "", False)

    verdict = sandbox_module._memory_cap_verdict(tmp_path, result)

    assert (verdict is None) is proven, verdict


@pytest.mark.parametrize(
    "evidence, proven",
    [
        (None, False),  # the probe never counted
        (f"{sandbox_module.PROBE_TASKS_LIMIT - 3} eagain", True),  # pids.max stopped the fork
        # stopped well below the cap: another limit, such as the address space, did it
        ("3 eagain", False),
        (f"{sandbox_module.PROBE_TASKS_LIMIT} eagain", False),  # more than the cap allows
        (f"{2 * sandbox_module.PROBE_TASKS_LIMIT} unlimited", False),
        ("5 error OSError(12, 'Cannot allocate memory')", False),
        ("garbled", False),
    ],
)
def test_the_task_cap_counts_as_proven_only_when_fork_is_refused_at_the_cap(
    tmp_path, evidence, proven
):
    if evidence is not None:
        (tmp_path / "tasks").write_text(evidence)

    verdict = sandbox_module._task_cap_verdict(tmp_path)

    assert (verdict is None) is proven, verdict


def test_a_proven_host_is_probed_again_for_another_user_manager(monkeypatch, tmp_path):
    proven = tmp_path / "proven-runtime"
    tools = (sandbox_module.BWRAP, sandbox_module.PRLIMIT, sandbox_module.SYSTEMD_RUN)
    monkeypatch.setattr(sandbox_module, "_PROVEN", {(*tools, str(proven))})

    def cannot_start(*_args, **_kwargs):
        raise OSError("stub: no sandbox here")

    monkeypatch.setattr(sandbox_module.BubblewrapSandbox, "run", cannot_start)

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(proven))
    assert sandbox_module._probe(*tools) is None
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "another-runtime"))
    assert sandbox_module._probe(*tools) is not None


@needs_bwrap
def test_threads_beyond_the_task_limit_cannot_start(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import threading, time
        threading.stack_size(256 * 1024)
        started = 0
        try:
            for _ in range(64):
                threading.Thread(target=time.sleep, args=(2,), daemon=True).start()
                started += 1
        except RuntimeError:
            pass
        print(started)
        """,
    )

    result = BubblewrapSandbox(tasks_limit=16).run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert 0 < int(result.stdout) < 16


@needs_bwrap
def test_the_script_does_not_see_the_address_of_the_user_manager(tmp_path, dirs):
    """The launcher needs ``XDG_RUNTIME_DIR``; the script still gets an empty environment."""
    snapshot, out = dirs
    script = write_script(tmp_path, "import json, os\nprint(json.dumps(sorted(os.environ)))")

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    # PWD comes from bwrap; LC_CTYPE is set by Python itself, coercing the C locale (PEP 538)
    assert set(json.loads(result.stdout)) <= {"PWD", "LC_CTYPE"}


@needs_bwrap
@pytest.mark.parametrize("dropped", ["MemoryMax", "TasksMax"])
def test_the_self_test_refuses_a_host_where_a_cgroup_limit_does_not_apply(monkeypatch, dropped):
    real_options = sandbox_module.scope_options

    def without_limit(memory_limit: int, tasks_limit: int) -> list[str]:
        return [o for o in real_options(memory_limit, tasks_limit) if dropped not in o]

    monkeypatch.setattr(sandbox_module, "scope_options", without_limit)
    monkeypatch.setattr(sandbox_module, "_PROVEN", set())

    problem = sandbox_module._probe(sandbox_module.BWRAP, sandbox_module.PRLIMIT)

    assert problem is not None


@needs_bwrap
def test_standard_library_imports_still_work(tmp_path, dirs):
    snapshot, out = dirs
    script = write_script(
        tmp_path,
        """
        import json, statistics, csv, datetime, math, sqlite3, zoneinfo
        zoneinfo.ZoneInfo("Europe/Helsinki")
        print(statistics.fmean([1, 2, 3]))
        """,
    )

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "2.0" in result.stdout


@needs_bwrap
def test_an_interpreter_reached_through_a_linked_folder_outside_every_mount_starts(
    tmp_path, dirs, monkeypatch
):
    # the production layout: a uv venv's python goes through .python/cpython-3.12-<platform>, a
    # link to the versioned folder; only the versioned folder is mounted
    snapshot, out = dirs
    real = Path(sys.executable).resolve()
    alias = tmp_path / "python-alias"
    alias.symlink_to(real.parents[1], target_is_directory=True)
    monkeypatch.setattr(sys, "executable", str(alias / "bin" / real.name))
    script = write_script(tmp_path, "print('started')")

    result = BubblewrapSandbox().run(script, snapshot, out, TIMEOUT)

    assert result.exit_code == 0, result.stderr
    assert "started" in result.stdout


# --- the factory: Linux refuses unless bwrap is present and proves it isolates ---------------


@pytest.fixture
def on_linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")


def assert_refuses(backend, tmp_path, dirs):
    snapshot, out = dirs
    assert isinstance(backend, RefusingSandbox)
    with pytest.raises(Denied) as caught:
        backend.run(write_script(tmp_path, "print('x')"), snapshot, out, TIMEOUT)
    assert caught.value.code == "sandbox_unavailable"
    assert caught.value.reason == "sandbox_unavailable"


def test_linux_without_bwrap_refuses(on_linux, monkeypatch, tmp_path, dirs):
    monkeypatch.setattr(sandbox_module, "BWRAP", str(tmp_path / "no-bwrap"))

    assert bubblewrap_unavailable() is not None
    assert_refuses(make_sandbox(), tmp_path, dirs)


def test_linux_without_systemd_run_refuses(on_linux, monkeypatch, tmp_path, dirs):
    monkeypatch.setattr(sandbox_module, "BWRAP", "/usr/bin/true")
    monkeypatch.setattr(sandbox_module, "PRLIMIT", "/usr/bin/true")
    monkeypatch.setattr(sandbox_module, "SYSTEMD_RUN", str(tmp_path / "no-systemd-run"))

    assert_refuses(make_sandbox(), tmp_path, dirs)


def test_the_sandbox_runs_in_a_user_scope_with_memory_swap_and_task_limits():
    options = sandbox_module.scope_options(512 * MIB, 32)

    assert options[:3] == ["--user", "--scope", "--quiet"]
    assert "--property=MemoryMax=536870912" in options
    assert "--property=MemorySwapMax=0" in options
    assert "--property=TasksMax=32" in options
    assert options[-1] == "--"


@pytest.mark.parametrize("limits", [{"memory_limit": 0}, {"tasks_limit": 0}])
def test_limits_must_be_positive(limits):
    with pytest.raises(ValueError):
        BubblewrapSandbox(**limits)


def test_the_launcher_gets_only_the_address_of_the_user_manager(monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/4242")
    monkeypatch.setenv("FAKE_CREDENTIAL", FAKE_CREDENTIAL)

    assert sandbox_module.manager_env() == {"XDG_RUNTIME_DIR": "/run/user/4242"}


def test_without_a_runtime_dir_the_launcher_uses_the_users_own(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    assert sandbox_module.manager_env() == {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}


def test_linux_without_prlimit_refuses(on_linux, monkeypatch, tmp_path, dirs):
    monkeypatch.setattr(sandbox_module, "BWRAP", "/usr/bin/true")
    monkeypatch.setattr(sandbox_module, "PRLIMIT", str(tmp_path / "no-prlimit"))

    assert_refuses(make_sandbox(), tmp_path, dirs)


@pytest.mark.skipif(not os.access("/usr/bin/true", os.X_OK), reason="needs /usr/bin/true")
def test_linux_refuses_when_the_self_test_does_not_prove_isolation(
    on_linux, monkeypatch, tmp_path, dirs
):
    """Every binary exists, but a probe run proves nothing (as when user namespaces are blocked
    or no user manager is reachable)."""
    for name in ("BWRAP", "PRLIMIT", "SYSTEMD_RUN"):
        monkeypatch.setattr(sandbox_module, name, "/usr/bin/true")

    assert bubblewrap_unavailable() is not None
    assert_refuses(make_sandbox(), tmp_path, dirs)


@needs_bwrap
def test_linux_with_bwrap_returns_the_bubblewrap_backend_with_its_deny_list(tmp_path):
    backend = make_sandbox([tmp_path])

    assert isinstance(backend, BubblewrapSandbox)
    assert tmp_path.resolve() in backend.deny_read
    assert Path.home().resolve() in BubblewrapSandbox().deny_read


# --- the bwrap options, checked without running them ------------------------------------------


@pytest.fixture
def layout(tmp_path):
    install = tmp_path / "home" / "venv"
    data = tmp_path / "home" / "data"
    snapshot = data / "snapshots" / "s1"
    out = data / "analysis" / "run-1" / "out"
    for folder in (install, snapshot, out):
        folder.mkdir(parents=True)
    script = out.parent / "analysis.py"
    script.write_text("print('x')\n")
    return {"install": install, "data": data, "snapshot": snapshot, "out": out, "script": script}


def options(layout: dict, **overrides) -> list[str]:
    return bubblewrap_args(
        read_only=overrides.get("read_only", [layout["install"]]),
        deny_read=overrides.get("deny_read", [layout["data"].parent, layout["data"]]),
        script=layout["script"],
        snapshot=layout["snapshot"],
        out=layout["out"],
        disable_userns=overrides.get("disable_userns", False),
    )


def position(args: list[str], *operation: str) -> int:
    for index in range(len(args) - len(operation) + 1):
        if tuple(args[index : index + len(operation)]) == operation:
            return index
    raise AssertionError(f"{operation} not in {args}")


def test_the_output_directory_is_the_only_writable_mount(layout):
    args = options(layout)

    writable = [
        args[index + 2]
        for index, flag in enumerate(args)
        if flag in ("--bind", "--bind-try", "--dev-bind", "--dev-bind-try")
    ]
    assert writable == [str(layout["out"])]
    assert "--tmpfs" not in args  # nothing denied lies inside a mounted root here


def test_the_root_and_dev_are_remounted_read_only_after_every_mount(layout):
    args = options(layout)

    last_mount = max(
        index
        for index, flag in enumerate(args)
        if flag in ("--bind", "--ro-bind", "--symlink", "--tmpfs", "--dev", "--proc")
    )
    assert position(args, "--remount-ro", "/dev") > last_mount
    assert position(args, "--remount-ro", "/") > last_mount


def test_every_namespace_is_unshared_and_the_environment_cleared(layout):
    args = options(layout)

    for flag in ("--unshare-all", "--unshare-user", "--die-with-parent", "--new-session"):
        assert flag in args
    assert "--clearenv" in args
    assert position(args, "--cap-drop", "ALL") >= 0
    assert position(args, "--chdir", str(layout["out"])) >= 0


def test_a_denied_root_inside_a_mounted_root_is_masked_before_the_run_mounts(layout):
    denied = layout["install"] / "secrets"
    denied.mkdir()

    args = options(layout, deny_read=[denied])

    masked = position(args, "--tmpfs", str(denied))
    assert position(args, "--ro-bind", str(layout["install"]), str(layout["install"])) < masked
    assert masked < position(args, "--bind", str(layout["out"]), str(layout["out"]))
    assert position(args, "--remount-ro", str(denied)) > masked


def test_a_denied_root_that_holds_the_interpreter_does_not_hide_it(layout):
    """Home is denied, but a virtualenv under home must still be mounted for Python to start."""
    args = options(layout, deny_read=[layout["install"].parent])

    assert "--tmpfs" not in args
    assert position(args, "--ro-bind", str(layout["install"]), str(layout["install"])) >= 0


def test_nested_user_namespaces_are_disabled_where_bwrap_supports_it(layout):
    assert "--disable-userns" in options(layout, disable_userns=True)
    assert "--disable-userns" not in options(layout, disable_userns=False)
