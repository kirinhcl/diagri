"""The Linux backend's per-run limits: CPU time, file size and open files set before the script
starts, the limit a stopped run names, and the self-test that refuses a host where one is not set.

The runs need a host where bwrap works (``needs_bwrap``); the option and exit-status tests run
everywhere.
"""

import signal

import pytest
from test_research_sandbox_linux import (
    MIB,
    SMALL_CAP,
    TIMEOUT,
    assert_stopped_by_the_cap,
    needs_bwrap,
    write_script,
)

from growbridge.research import sandbox as sandbox_module
from growbridge.research.sandbox import BubblewrapSandbox
from growbridge.research.sandbox_limits import Limits, SandboxResult, named_stop


@pytest.fixture
def dirs(tmp_path):
    snapshot = tmp_path / "snapshot"
    out = tmp_path / "out"
    snapshot.mkdir()
    out.mkdir()
    (snapshot / "samples.jsonl").write_text('{"v": 1}\n')
    return snapshot, out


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
@pytest.mark.parametrize("dropped", [None, "--as=", "--cpu=", "--fsize="])
def test_the_self_test_refuses_a_host_where_a_process_limit_is_not_set(monkeypatch, dropped):
    """With every limit the self-test passes; without one of them it refuses the backend,
    because the probe sees that limit unset."""
    real_options = sandbox_module.prlimit_options

    def without_limit(memory_limit: int, limits: Limits, timeout: float) -> list[str]:
        options = real_options(memory_limit, limits, timeout)
        return [o for o in options if dropped is None or not o.startswith(dropped)]

    monkeypatch.setattr(sandbox_module, "prlimit_options", without_limit)
    monkeypatch.setattr(sandbox_module, "_PROVEN", set())

    problem = sandbox_module._probe(sandbox_module.BWRAP, sandbox_module.PRLIMIT)

    if dropped is None:
        assert problem is None
    else:
        assert problem is not None and "did not prove isolation" in problem, problem
