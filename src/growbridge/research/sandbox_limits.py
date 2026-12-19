"""The limits of a sandboxed analysis run, and the capture that holds the parent's side of them.

Inside the child, before the script starts, its CPU time, the size of any file it writes and its
open files are limited (soft and hard, so the script cannot raise them again). The parent stops a
run at its wall-clock timeout and, where no kernel limit caps the run's memory (macOS), once its
memory footprint passes a cap. It keeps a bounded part of each output stream, keeps the exit
status, and names the limit that stopped a run (``SandboxResult.stopped_by``).
"""

import ctypes
import functools
import math
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

# The limit that stopped a run; the workbench names each one (tests/web/fixtures/known-codes.json).
StopLimit = Literal["timeout", "memory", "cpu"]
# The names the parent's watchers stop a running child with; each is a StopLimit or is mapped
# to one in STOPPED_BY (tests/research/test_sandbox_stop_names.py).
WatchStop = Literal["timeout", "memory", "memory_unread"]
MIB = 1024**2
# The server keeps at most this much of each stream, its start and its end; a script that prints
# without end must not fill the server's memory, which also runs the irrigation control.
OUTPUT_LIMIT_BYTES = 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
FILE_LIMIT_BYTES = 64 * MIB  # the largest file a script may write
OPEN_FILES_LIMIT = 256
# The hard CPU limit lies above the soft one: the kernel first sends SIGXCPU, which ends the
# script and names the limit, where at the hard limit Linux would only kill it.
CPU_GRACE_SECONDS = 1
WATCH_SECONDS = 0.25  # how often the parent checks a running script's memory
STOP_NOTES = {
    "memory": "\n[sandbox] stopped: the run's memory passed its limit\n",
    "memory_unread": "\n[sandbox] stopped: the run's memory could not be read to check its limit\n",
    "cpu": "\n[sandbox] stopped: the run used up its CPU time\n",
}
# The limit a stop is reported as, where it differs from the stop's own name.
STOPPED_BY: dict[WatchStop, StopLimit] = {"memory_unread": "memory"}
RUSAGE_INFO_V0 = 0  # <libproc.h> flavour; v0 already carries the physical footprint

# Runs as ``python -I -c BOOT <cpu> <fsize> <nofile> <script> <args...>``, each limit given as
# ``soft:hard``: lowers the limits (never above a hard limit already set), then replaces itself
# with ``python -I <script> <args...>``, so the script starts under them.
BOOT = """\
import os, resource, sys
kinds = (resource.RLIMIT_CPU, resource.RLIMIT_FSIZE, resource.RLIMIT_NOFILE)
for kind, pair in zip(kinds, sys.argv[1:4]):
    ceiling = resource.getrlimit(kind)[1]
    soft, hard = (int(number) for number in pair.split(":"))
    if ceiling != resource.RLIM_INFINITY:
        soft, hard = min(soft, ceiling), min(hard, ceiling)
    resource.setrlimit(kind, (soft, hard))
os.execv(sys.executable, [sys.executable, "-I", *sys.argv[4:]])
"""


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    stopped_by: StopLimit | None = None  # the limit that stopped the run, if one did


def default_cpu_seconds(timeout: float) -> int:
    """The CPU time a run may use: its timeout once for every CPU of the host. A numeric
    library's thread pool spends CPU time on every core at once, so the timeout alone would stop
    a parallel analysis long before its timeout; the wall clock stays what bounds a run."""
    return max(1, math.ceil(timeout)) * (os.cpu_count() or 1)


@dataclass(frozen=True)
class Limits:
    """What one run may use, set inside the child before the script starts."""

    file_bytes: int = FILE_LIMIT_BYTES
    open_files: int = OPEN_FILES_LIMIT
    cpu_seconds: int | None = None  # None: ``default_cpu_seconds`` of the run's timeout

    def __post_init__(self) -> None:
        for name in ("file_bytes", "open_files", "cpu_seconds"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be positive")

    def rlimits(self, timeout: float) -> dict[str, str]:
        """``soft:hard`` of each limit, named as ``prlimit`` names it."""
        cpu = self.cpu_seconds if self.cpu_seconds is not None else default_cpu_seconds(timeout)
        return {
            "cpu": f"{cpu}:{cpu + CPU_GRACE_SECONDS}",
            "fsize": f"{self.file_bytes}:{self.file_bytes}",
            "nofile": f"{self.open_files}:{self.open_files}",
        }


def bootstrap_args(limits: Limits, timeout: float, script_args: Sequence[str]) -> list[str]:
    """Interpreter arguments that set ``limits`` and then run ``script_args``."""
    pairs = limits.rlimits(timeout)
    return ["-I", "-c", BOOT, pairs["cpu"], pairs["fsize"], pairs["nofile"], *script_args]


class _RusageInfoV0(ctypes.Structure):
    """``struct rusage_info_v0`` from <sys/resource.h>."""

    _fields_ = [
        ("uuid", ctypes.c_uint8 * 16),
        ("user_time", ctypes.c_uint64),
        ("system_time", ctypes.c_uint64),
        ("pkg_idle_wkups", ctypes.c_uint64),
        ("interrupt_wkups", ctypes.c_uint64),
        ("pageins", ctypes.c_uint64),
        ("wired_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("phys_footprint", ctypes.c_uint64),
        ("proc_start_abstime", ctypes.c_uint64),
        ("proc_exit_abstime", ctypes.c_uint64),
    ]


@functools.cache
def _proc_pid_rusage() -> Callable[..., int]:
    call = ctypes.CDLL(None).proc_pid_rusage  # libSystem
    call.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(_RusageInfoV0)]
    call.restype = ctypes.c_int
    return call


def footprint(pid: int) -> int | None:
    """The physical memory footprint of ``pid`` in bytes (what Activity Monitor calls Memory),
    or None off macOS and once the process is gone. macOS enforces no address-space limit on
    Python, which reserves far more than it uses, so this is what the parent watches there."""
    if sys.platform != "darwin":
        return None
    info = _RusageInfoV0()
    if _proc_pid_rusage()(pid, RUSAGE_INFO_V0, ctypes.byref(info)) != 0:
        return None
    return int(info.phys_footprint)


class _Capped:
    """The start and the end of a stream, ``limit`` bytes at most; the middle is counted."""

    def __init__(self, limit: int):
        self.half = limit // 2
        self.head = bytearray()
        self.tail = bytearray()
        self.dropped = 0

    def add(self, chunk: bytes) -> None:
        room = self.half - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        self.tail += chunk
        excess = len(self.tail) - self.half
        if excess > 0:
            del self.tail[:excess]
            self.dropped += excess

    def text(self) -> str:
        gap = f"\n[... {self.dropped} bytes dropped ...]\n".encode() if self.dropped else b""
        return (bytes(self.head) + gap + bytes(self.tail)).decode(errors="replace")


Watch = Callable[[], WatchStop | None]  # the limit a running child has passed, if any


def _drain(streams: dict, deadline: float, watch: Watch) -> WatchStop | None:
    """Read every pipe until it closes; None then, otherwise the limit that came first."""
    with selectors.DefaultSelector() as selector:
        for stream in streams:
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            stop = watch()
            if stop is not None:
                return stop
            for key, _events in selector.select(min(remaining, WATCH_SECONDS)):
                chunk = os.read(key.fd, READ_CHUNK_BYTES)
                if chunk:
                    streams[key.fileobj].add(chunk)
                else:
                    selector.unregister(key.fileobj)
    return None


def _wait(process: subprocess.Popen, deadline: float, watch: Watch) -> WatchStop | None:
    """Wait for a child whose pipes have closed; None once it exited, else the limit passed."""
    while process.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        stop = watch()
        if stop is not None:
            return stop
        try:
            process.wait(min(remaining, WATCH_SECONDS))
        except subprocess.TimeoutExpired:
            pass
    return None


def _memory_watch(process: subprocess.Popen, limit: int | None) -> Watch:
    """``"memory"`` once the child's footprint passes ``limit``; never when there is none. A
    footprint that cannot be read stops a child still running (fails closed); one that has
    ended is reaped here and left to finish. A child once reaped is never read again: its process
    id may already belong to another process."""
    if limit is None:
        return lambda: None

    def watch() -> WatchStop | None:
        if process.returncode is not None:  # reaped: its id may already be another process's
            return None
        used = footprint(process.pid)
        if used is None:
            return "memory_unread" if process.poll() is None else None
        return "memory" if used > limit else None

    return watch


def execute_captured(
    command: list[str],
    cwd: Path,
    timeout: float,
    pass_fds: Sequence[int] = (),
    env: Mapping[str, str] | None = None,
    memory_limit: int | None = None,
) -> SandboxResult:
    """Run with no stdin and only ``env`` (default: an empty environment), keeping a bounded
    part of the output. The child stays in the caller's process group, so Ctrl-C on the server
    and a service manager stopping it reach the child too. At the timeout, or once its footprint
    passes ``memory_limit`` or cannot be read (None: not watched), the child itself is killed
    and the run marked so, with what it printed until then."""
    process = subprocess.Popen(
        command,
        env=dict(env or {}),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=tuple(pass_fds),
    )
    stdout, stderr = _Capped(OUTPUT_LIMIT_BYTES), _Capped(OUTPUT_LIMIT_BYTES)
    deadline = time.monotonic() + timeout
    watch = _memory_watch(process, memory_limit)
    try:
        stop = _drain({process.stdout: stdout, process.stderr: stderr}, deadline, watch)
        if stop is None:
            stop = _wait(process, deadline, watch)
    finally:
        if process.returncode is None:
            process.kill()  # checks the child is still unreaped first: never a reused id
            process.wait()
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    if stop is None:
        return SandboxResult(process.returncode, stdout.text(), stderr.text(), False)
    note = STOP_NOTES.get(stop, "")
    named = STOPPED_BY.get(stop, stop)
    return SandboxResult(-1, stdout.text(), stderr.text() + note, stop == "timeout", named)


def named_stop(result: SandboxResult, exits: Mapping[int, StopLimit]) -> SandboxResult:
    """``result`` naming the limit its exit status shows (``exits``), when nothing else named
    one; the exit status itself is kept, and stderr says why the run stopped."""
    stop = exits.get(result.exit_code) if result.stopped_by is None else None
    if stop is None:
        return result
    return replace(result, stopped_by=stop, stderr=result.stderr + STOP_NOTES.get(stop, ""))
