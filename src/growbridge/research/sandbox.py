"""Code sandbox for analysis scripts (architecture doc §9.1, §10).

A script runs as a child process with no network, a read-only view of the snapshot, write access
only to its output directory, and an empty environment so no credential of the parent leaks in.
macOS isolates with ``sandbox-exec``, Linux with ``bwrap`` (bubblewrap) under ``prlimit``. Where
neither is usable the sandbox refuses instead of running unprotected. Both set the limits of
``sandbox_limits`` inside the child and name the limit that stopped a run.
"""

import functools
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Collection, Sequence
from dataclasses import replace
from pathlib import Path
from typing import NoReturn, Protocol

from growbridge.ports import Denied
from growbridge.research.links import link_hops
from growbridge.research.sandbox_limits import OUTPUT_LIMIT_BYTES as OUTPUT_LIMIT_BYTES
from growbridge.research.sandbox_limits import (
    READ_CHUNK_BYTES,
    Limits,
    SandboxResult,
    bootstrap_args,
    execute_captured,
    named_stop,
)

LOG = logging.getLogger(__name__)

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# Fixed paths, never looked up on PATH: whoever controls PATH must not pick the isolation tool.
BWRAP = "/usr/bin/bwrap"
PRLIMIT = "/usr/bin/prlimit"
SYSTEMD_RUN = "/usr/bin/systemd-run"
# Linux: the run's address space, and all the memory its cgroup holds; macOS: the most physical
# memory the parent lets the script hold before it stops the run.
MEMORY_LIMIT_BYTES = 4 * 1024**3
TASKS_LIMIT = 256  # processes and threads of one run together (a BLAS pool counts per thread)
# The Linux counterpart of SYSTEM_READ: libraries and shared data, no binaries and no shell.
LINUX_SYSTEM_READ = (
    "/usr/lib",
    "/usr/lib64",
    "/usr/share",
    "/lib",
    "/lib64",
    "/etc/ld.so.cache",
    "/etc/localtime",
)
# Namespaces: user, pid, net, ipc, uts, cgroup. ``--unshare-user`` makes the user namespace
# mandatory (``--unshare-all`` alone only tries), so bwrap fails rather than run without one.
NAMESPACE_OPTIONS = (
    "--unshare-all",
    "--unshare-user",
    "--die-with-parent",
    "--new-session",
    "--clearenv",
    "--cap-drop",
    "ALL",
)
TEARDOWN_SECONDS = 5.0  # how long a killed sandbox may take to lose its last process
UNSAFE_SUFFIX = ".unsafe"  # an output the sandbox cannot vouch for, moved here to be deleted
LOGGED_STDERR_CHARS = 500  # of bwrap's stderr, logged when it reports no sandbox process
PROBE_TIMEOUT_SECONDS = 20.0
PROBE_OUTSIDE = "outside.txt"  # written beside the probe's snapshot; must stay invisible
MIB = 1024**2
PROBE_MEMORY_BYTES = 256 * MIB  # the probe's own cap: small, so it is quickly overrun
PROBE_TASKS_LIMIT = 16
# The probe proves isolation, then measures both cgroup limits and leaves the evidence for the
# host to judge. It forks until a fork fails and writes how many children it started and why it
# stopped. Then it holds twice its memory cap in a memfd, which the address-space limit does not
# see, printing how much it holds after each MiB. It goes through libc because standalone
# interpreters built on an old glibc have no ``os.memfd_create``.
PROBE_SCRIPT = textwrap.dedent(
    """
    import ctypes, errno, os, pathlib, resource, signal, socket, sys

    def refused(path):
        try:
            open(path, "w").close()
        except OSError:
            return True
        return False

    def count_tasks():
        children, outcome = [], "unlimited"
        try:
            for _ in range({forks}):
                pid = os.fork()
                if pid == 0:
                    try:
                        signal.pause()
                    finally:
                        os._exit(0)
                children.append(pid)
        except BlockingIOError:
            outcome = "eagain"
        except OSError as error:
            outcome = "error " + repr(error)
        for pid in children:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        return f"{len(children)} {outcome}"

    snapshot, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
    checks = (
        [name for _index, name in socket.if_nameindex()] == ["lo"],
        all(
            resource.getrlimit(kind)[1] != resource.RLIM_INFINITY
            for kind in (resource.RLIMIT_AS, resource.RLIMIT_CPU, resource.RLIMIT_FSIZE)
        ),
        refused("/probe") and refused("/dev/probe") and refused(snapshot / "probe"),
        not os.path.exists(snapshot.parent / "{outside}"),
    )
    if all(checks):
        (out / "isolated").write_text("yes")
        (out / "tasks").write_text(count_tasks())
        held = ctypes.CDLL(None, use_errno=True).memfd_create(b"probe", 0)
        if held < 0:
            (out / "fill_failed").write_text(os.strerror(ctypes.get_errno()))
            sys.exit(3)
        (out / "filling").write_text("yes")
        block = b"x" * 1048576
        try:
            for count in range(1, {overflow_mib} + 1):
                os.write(held, block)
                print("held", count, flush=True)
        except OSError as error:
            if error.errno not in (errno.ENOMEM, errno.ENOSPC):
                (out / "fill_failed").write_text(repr(error))
                sys.exit(3)
            (out / "refused").write_text("yes")
            sys.exit(0)
        (out / "uncapped").write_text("yes")
    """
)
for _name, _value in (
    ("outside", PROBE_OUTSIDE),
    ("forks", 2 * PROBE_TASKS_LIMIT),
    ("overflow_mib", 2 * PROBE_MEMORY_BYTES // MIB),
):
    PROBE_SCRIPT = PROBE_SCRIPT.replace("{" + _name + "}", str(_value))
# Reads are denied by default; only what the interpreter needs to start is allowed back.
SYSTEM_READ = (
    "/usr/lib",
    "/usr/share",
    "/System",
    "/Library/Preferences/Logging",
    "/private/var/db/dyld",
    "/private/var/db/timezone",
    "/private/etc/localtime",
    "/dev/null",
    "/dev/zero",
    "/dev/random",
    "/dev/urandom",
)
# Everything is denied unless allowed below: starting another program or process (there is no
# PID namespace here, so a child could outlive the run and change OUT), the network, signals to
# other processes, system services and shared memory, and every read or write not listed.
BASE_PROFILE = """
(version 1)
(deny default)
(allow sysctl-read)
(allow signal (target self))
(allow file-write* (subpath (param "OUT")) (literal "/dev/null"))
(allow file-read-metadata)
(allow file-read* (literal "/"))  ; the root listing is needed to start Python
"""


def build_profile(
    deny_read: Sequence[Path], allow_read: Sequence[Path], executables: Sequence[Path]
) -> tuple[str, list[str]]:
    """Profile text and ``-D`` definitions. Seatbelt applies the last matching rule: everything
    is denied first, then the system paths, then ``deny_read`` roots, then ``allow_read``. Only
    ``executables`` (the interpreter) may be started."""
    lines = [BASE_PROFILE]
    definitions = []
    for index, path in enumerate(executables):
        definitions.append(f"EXEC{index}={path}")
        lines.append(f'(allow process-exec (literal (param "EXEC{index}")))')
    groups = (
        ("SYS", "allow", [Path(item) for item in SYSTEM_READ]),
        ("DENY", "deny", deny_read),
        ("ALLOW", "allow", allow_read),
    )
    for kind, verb, paths in groups:
        for index, path in enumerate(paths):
            name = f"{kind}{index}"
            definitions.append(f"{name}={path}")
            lines.append(f'({verb} file-read* (subpath (param "{name}")))')
            if verb == "deny":  # path resolution needs stat(), never the contents
                lines.append(f'(allow file-read-metadata (subpath (param "{name}")))')
    return "\n".join(lines), definitions


class Sandbox(Protocol):
    def run(
        self, script: Path, snapshot_dir: Path, out_dir: Path, timeout: float
    ) -> SandboxResult: ...


class RefusingSandbox:
    """Used where no isolation backend exists: nothing runs."""

    def __init__(self, detail: str = "no isolation backend on this platform"):
        self.detail = detail

    def run(self, script: Path, snapshot_dir: Path, out_dir: Path, timeout: float) -> SandboxResult:
        raise Denied(
            "sandbox_unavailable",
            self.detail,
            reason="sandbox_unavailable",
            params={},
        )


def _package_manager_roots(binary: Path) -> list[Path]:
    """A Homebrew interpreter loads its dylibs from the Homebrew prefix (the dir above Cellar)."""
    return [parent.parent for parent in binary.parents if parent.name == "Cellar"]


def _interpreter_roots() -> list[Path]:
    """The installations Python needs to start: the (virtual) environment, the base install
    and the one that holds the real binary."""
    real_python = Path(sys.executable).resolve()
    roots = {
        Path(sys.prefix).resolve(),
        Path(sys.base_prefix).resolve(),
        real_python.parents[1],
        *_package_manager_roots(real_python),
    }
    return sorted(roots)


def interpreter_executables() -> list[Path]:
    """The programs started to run Python: the real binary of this interpreter (and of its base
    install, under a virtual environment) and, in a macOS framework build, the app bundle's
    binary that the framework launcher replaces itself with."""
    found: list[Path] = []
    for name in (sys.executable, getattr(sys, "_base_executable", sys.executable)):
        binary = Path(name).resolve()
        bundle = binary.parents[1] / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
        found += [path for path in (binary, bundle) if path.exists() and path not in found]
    return found


def _interpreter_links(read_only: Sequence[Path], skip: Collection[str] = ()) -> list[str]:
    """``--symlink`` options for the links on the way to ``sys.executable`` that no mount carries,
    such as a uv venv's ``.python/cpython-3.12-<platform>``, which points at the mounted versioned
    folder: without them the interpreter cannot even be started inside the sandbox. A link the
    system layout already makes (``skip``) or one inside a mount is left out."""
    options: list[str] = []
    for where, target in link_hops(Path(sys.executable)):
        name = str(where)
        if name in skip or any(where.is_relative_to(root) for root in read_only):
            continue
        options += ["--symlink", target, name]
        skip = {*skip, name}
    return options


def remove_links(out: Path) -> list[str]:
    """Delete from ``out`` whatever is neither a regular file nor a directory (symlinks, FIFOs,
    sockets), without following anything; the relative paths removed. A reader on the host,
    such as a data-directory copy, must never be led by the script out of ``out``."""
    removed: list[str] = []
    _owner_may_enter(out, out.lstat().st_mode)  # the script owns what it made and may lock it
    for folder, dirnames, filenames in os.walk(out, followlinks=False):
        kept_dirs = []
        for name in [*dirnames, *filenames]:
            path = Path(folder, name)
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                _owner_may_enter(path, mode)
                kept_dirs.append(name)
            elif not stat.S_ISREG(mode):
                path.unlink()
                removed.append(path.relative_to(out).as_posix())
        dirnames[:] = kept_dirs
    return sorted(removed)


def _owner_may_enter(folder: Path, mode: int) -> None:
    """Give the owner rwx on a folder ``lstat`` saw as ``mode``. Never through a link: should
    the entry have become one since, macOS changes the link itself and Linux raises
    ``NotImplementedError``."""
    if stat.S_IMODE(mode) & stat.S_IRWXU != stat.S_IRWXU:
        os.chmod(folder, stat.S_IMODE(mode) | stat.S_IRWXU, follow_symlinks=False)


REMOVED_SHOWN = 20  # names of removed entries quoted in stderr; the rest are counted


class UnsafeOutput(RuntimeError):
    """The sandbox cannot vouch for the run's output: it was deleted (or, failing that, locked),
    and the runner records the run as failed (any exception but ``Denied`` counts so)."""


def _reject_output(out: Path, why: str) -> NoReturn:
    """Take ``out`` from every reader, then fail the run. It is renamed first, so it is gone at
    once, then deleted by an ``rmtree`` that works through open folders and never follows a
    link, even one a process of the script swaps in meanwhile; nothing walks it by path. Where
    that cannot be done (an ``rmtree`` open to such races, a folder the script locked, a process
    still writing), the renamed folder itself is locked: the script cannot replace it, since it
    cannot write in the run folder, and no reader running as this user can enter it."""
    LOG.error("the output in %s is not trusted: %s", out, why)
    target = out.with_name(out.name + UNSAFE_SUFFIX)
    try:
        out.rename(target)
    except OSError as error:
        LOG.error("cannot move the untrusted output %s aside", out, exc_info=error)
        target = out
    try:
        if not getattr(shutil.rmtree, "avoids_symlink_attacks", False):
            raise OSError("rmtree on this system can be led along a link swapped in meanwhile")
        shutil.rmtree(target)
    except OSError as error:
        LOG.error("cannot delete the untrusted output %s; locking it", target, exc_info=error)
        try:
            target.chmod(0)  # the run folder, not the script, made it: it is no link
        except OSError as lock_error:
            LOG.error("cannot lock the untrusted output %s", target, exc_info=lock_error)
    raise UnsafeOutput(why)


def _finish(out: Path, result: SandboxResult) -> SandboxResult:
    """Clear links out of ``out`` and say so in stderr, which is kept with the run."""
    try:
        removed = remove_links(out)
    except NotImplementedError:  # this system cannot unlock a folder without following links
        _reject_output(out, "a locked folder in the output cannot be checked safely")
    if not removed:
        return result
    LOG.warning("removed %d links or special files the script left in %s", len(removed), out)
    shown = ", ".join(removed[:REMOVED_SHOWN])
    more = f" and {len(removed) - REMOVED_SHOWN} more" if len(removed) > REMOVED_SHOWN else ""
    note = f"\n[sandbox] removed links or special files from the output: {shown}{more}\n"
    return replace(result, stderr=result.stderr + note)


# How a run ends when the kernel stops the script at a limit set inside it.
SEATBELT_EXITS = {-signal.SIGXCPU: "cpu"}


class SeatbeltSandbox:
    """macOS ``sandbox-exec``. The script receives ``<snapshot_dir> <out_dir>`` as arguments.

    The profile denies by default: the script may start no other program or process, reach no
    network or system service, and read only the system paths Python needs, the snapshot, the
    output directory, the script's directory and the interpreter's installation; reads under
    ``deny_read`` (default: the home directory) stay refused. ``limits`` are set inside before
    the script starts, and the run is stopped once its memory footprint passes
    ``memory_limit``, which macOS enforces no kernel limit for.
    """

    def __init__(
        self,
        deny_read: Sequence[Path] | None = None,
        memory_limit: int = MEMORY_LIMIT_BYTES,
        *,
        limits: Limits | None = None,
    ):
        if memory_limit <= 0:
            raise ValueError("memory_limit must be a positive number of bytes")
        roots = [Path.home()] if deny_read is None else list(deny_read)
        self.deny_read = tuple(root.resolve() for root in roots)
        self.memory_limit = memory_limit
        self.limits = limits or Limits()

    def run(self, script: Path, snapshot_dir: Path, out_dir: Path, timeout: float) -> SandboxResult:
        snapshot = snapshot_dir.resolve()
        out = out_dir.resolve()
        script = script.resolve()
        allowed = [snapshot, out, script.parent, *_interpreter_roots()]
        profile, definitions = build_profile(self.deny_read, allowed, interpreter_executables())
        flags = [item for definition in definitions for item in ("-D", definition)]
        script_args = [str(script), str(snapshot), str(out)]
        command = [SANDBOX_EXEC, "-D", f"OUT={out}", *flags, "-p", profile, sys.executable]
        command += bootstrap_args(self.limits, timeout, script_args)
        result = execute_captured(command, out, timeout, memory_limit=self.memory_limit)
        return _finish(out, named_stop(result, SEATBELT_EXITS))


SEATBELT_PROBE = "import pathlib, sys\npathlib.Path(sys.argv[2], 'started').write_text('yes')\n"
# Only a success is remembered, per interpreter and denied roots; a failure is probed again.
_SEATBELT_PROVEN: set[tuple[str, ...]] = set()


def seatbelt_unavailable(backend: SeatbeltSandbox) -> str | None:
    """Why ``backend`` cannot start Python on this host, or None once a probe script started
    under its profile and bootstrap and wrote to its output. Where Python cannot start, every
    run would fail and use up its attempt; the host refuses analysis instead."""
    key = (sys.executable, *map(str, backend.deny_read))
    if key in _SEATBELT_PROVEN:
        return None
    with tempfile.TemporaryDirectory(prefix="growbridge-seatbelt-probe-") as folder:
        root = Path(folder)
        script, out = root / "probe.py", root / "out"
        out.mkdir()
        script.write_text(SEATBELT_PROBE)
        try:
            result = backend.run(script, root, out, PROBE_TIMEOUT_SECONDS)
        except (OSError, UnsafeOutput) as error:
            return f"the probe could not start: {error}"
        if result.exit_code != 0 or not (out / "started").is_file():
            tail = result.stderr.strip()[-300:]
            return f"Python did not start in the sandbox (exit {result.exit_code}): {tail}"
    _SEATBELT_PROVEN.add(key)
    return None


def _system_layout() -> tuple[list[Path], list[str]]:
    """The system paths that exist here: those to mount read-only, and ``--symlink`` options for
    those that are links (on a merged-/usr host ``/lib`` points into ``/usr`` and stays a link)."""
    mounts: list[Path] = []
    links: list[str] = []
    for name in LINUX_SYSTEM_READ:
        path = Path(name)
        if path.is_symlink():
            links += ["--symlink", os.readlink(path), name]
        elif path.exists():
            mounts.append(path)
    return mounts, links


def bubblewrap_args(
    *,
    read_only: Sequence[Path],
    deny_read: Sequence[Path],
    script: Path,
    snapshot: Path,
    out: Path,
    links: Sequence[str] = (),
    disable_userns: bool = False,
    hidden: Sequence[Path] = (),
) -> list[str]:
    """bwrap options for one run, in the order bwrap applies them.

    The sandbox root starts empty. System libraries and the interpreter are mounted read-only; a
    denied root that lies inside one of them is covered by an empty tmpfs. Then the run's own
    paths are mounted, ``out`` the only writable one, so they stay usable inside a denied root.
    Last the masks, ``/dev`` and the root are remounted read-only: bwrap leaves its tmpfs root
    and ``/dev`` writable, which would be storage outside ``out`` and outside the memory limit.
    No mount may hold a ``hidden`` path, such as the user manager's runtime directory, whose
    sockets would start any command for the script outside the sandbox.
    """
    roots = sorted(set(read_only))
    if any(root == Path("/") or root in deny_read for root in roots):
        # a masked subdirectory could not help: the mount itself would expose too much
        raise Denied(
            "sandbox_unavailable",
            "the interpreter's installation is the root or a denied directory",
            reason="sandbox_unavailable",
            params={},
        )
    sources = [*roots, snapshot, script, out]
    if any(secret.is_relative_to(source) for secret in hidden for source in sources):
        raise Denied(
            "sandbox_unavailable",
            "a sandbox mount would hold the user manager's runtime directory",
            reason="sandbox_unavailable",
            params={},
        )
    masks = sorted(
        denied
        for denied in set(deny_read)
        if denied.is_dir() and any(denied.is_relative_to(root) for root in roots)
    )
    args = [*NAMESPACE_OPTIONS, *(["--disable-userns"] if disable_userns else [])]
    for root in roots:
        args += ["--ro-bind", str(root), str(root)]
    args += links
    for mask in masks:
        args += ["--tmpfs", str(mask)]
    args += ["--dev", "/dev", "--proc", "/proc"]
    args += ["--ro-bind", str(snapshot), str(snapshot), "--ro-bind", str(script), str(script)]
    args += ["--bind", str(out), str(out)]
    for target in [*map(str, masks), "/dev", "/"]:
        args += ["--remount-ro", target]
    return [*args, "--chdir", str(out)]


@functools.cache
def _supports_disable_userns(bwrap: str) -> bool:
    """bwrap 0.8 and later can stop the script from creating nested user namespaces."""
    try:
        done = subprocess.run(
            [bwrap, "--help"],
            env={},
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "--disable-userns" in done.stdout + done.stderr


class BubblewrapSandbox:
    """Linux ``bwrap`` under ``prlimit``, in a ``systemd-run`` user scope. The script receives
    ``<snapshot_dir> <out_dir>``.

    Only what is mounted exists inside: system libraries, the interpreter's installation, the
    snapshot and the script (read-only) and ``out`` (writable). Reads under ``deny_read`` stay
    refused even where an interpreter mount covers them. Every namespace is new, so there is no
    network but an isolated loopback and no host process to see. The address space is capped at
    ``memory_limit`` bytes, and so is everything the run's cgroup holds (shared memory, memfd and
    tmpfs included), with no swap; processes and threads together stay under ``tasks_limit``.
    ``limits`` (CPU time, file size, open files) are set with the address space, before bwrap
    starts. At timeout the PID namespace dies with every process of the script.
    """

    def __init__(
        self,
        deny_read: Sequence[Path] | None = None,
        memory_limit: int = MEMORY_LIMIT_BYTES,
        tasks_limit: int = TASKS_LIMIT,
        *,
        limits: Limits | None = None,
        bwrap: str = BWRAP,
        prlimit: str = PRLIMIT,
        systemd_run: str = SYSTEMD_RUN,
    ):
        if memory_limit <= 0:
            raise ValueError("memory_limit must be a positive number of bytes")
        if tasks_limit <= 0:
            raise ValueError("tasks_limit must be a positive number of processes and threads")
        roots = [Path.home()] if deny_read is None else list(deny_read)
        self.deny_read = tuple(root.resolve() for root in roots)
        self.memory_limit = memory_limit
        self.tasks_limit = tasks_limit
        self.limits = limits or Limits()
        self.bwrap = bwrap
        self.prlimit = prlimit
        self.systemd_run = systemd_run

    def run(self, script: Path, snapshot_dir: Path, out_dir: Path, timeout: float) -> SandboxResult:
        snapshot = snapshot_dir.resolve()
        out = out_dir.resolve()
        script = script.resolve()
        system, links = _system_layout()
        mounts = [*system, *_interpreter_roots()]
        links = [*links, *_interpreter_links(mounts, skip=set(links[2::3]))]  # --symlink, to, name
        options = bubblewrap_args(
            read_only=mounts,
            deny_read=self.deny_read,
            script=script,
            snapshot=snapshot,
            out=out,
            links=links,
            disable_userns=_supports_disable_userns(self.bwrap),
            hidden=[Path(manager_env()["XDG_RUNTIME_DIR"]).resolve()],
        )
        scope = [self.systemd_run, *scope_options(self.memory_limit, self.tasks_limit)]
        limits = [self.prlimit, *prlimit_options(self.memory_limit, self.limits, timeout)]
        info_read, info_write = os.pipe()  # bwrap reports the host PID of the sandbox's init
        try:
            command = [*scope, *limits, self.bwrap, "--info-fd", str(info_write), *options]
            command += [sys.executable, "-I", str(script), str(snapshot), str(out)]
            fds = (info_write,)
            result = execute_captured(command, out, timeout, pass_fds=fds, env=manager_env())
        finally:
            os.close(info_write)
            init_pid = _read_init_pid(info_read)
        if init_pid is None:
            tail = result.stderr[-LOGGED_STDERR_CHARS:]
            LOG.error("bwrap reported no sandbox process; its stderr ends: %s", tail)
        _confirm_teardown(init_pid, out)
        return _finish(out, named_stop(result, BWRAP_EXITS))


def prlimit_options(memory_limit: int, limits: Limits, timeout: float) -> list[str]:
    """``prlimit`` options: the address space, no core dump into ``out``, and ``limits``. Soft
    and hard limit alike, except the CPU time's hard limit just above the soft one, so the
    script cannot raise any of them again."""
    pairs = limits.rlimits(timeout)
    return [
        f"--as={memory_limit}",
        "--core=0",
        f"--cpu={pairs['cpu']}",
        f"--fsize={pairs['fsize']}",
        f"--nofile={pairs['nofile']}",
        "--",
    ]


def _confirm_teardown(init_pid: int | None, out: Path) -> None:
    """Fail closed: unless the sandbox's init is known and has exited, a process of the script
    may still change ``out`` while the host reads it."""
    if init_pid is None:
        _reject_output(out, "the sandbox did not report its process")
    if not _await_exit(init_pid):
        _reject_output(out, f"the sandbox was still running {TEARDOWN_SECONDS}s after its run")


def scope_options(memory_limit: int, tasks_limit: int) -> list[str]:
    """``systemd-run`` options for a transient scope of the user manager that holds the run:
    every page the run's cgroup holds counts against ``memory_limit`` (shared memory, memfd and
    tmpfs too, which the address-space limit misses), none goes to swap, and processes and
    threads together stay under ``tasks_limit``. Needs the user's systemd manager (reached
    through ``XDG_RUNTIME_DIR``) to delegate the memory and pids controllers, as Ubuntu does."""
    return [
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--property=MemoryMax={memory_limit}",
        "--property=MemorySwapMax=0",
        f"--property=TasksMax={tasks_limit}",
        "--",
    ]


def manager_env() -> dict[str, str]:
    """What ``systemd-run --user`` needs to reach the user manager, and nothing else; bwrap's
    ``--clearenv`` keeps it from the script."""
    return {"XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}


def _read_init_pid(info_read: int) -> int | None:
    """The ``child-pid`` bwrap wrote to its info pipe; None when it wrote none. Closes the fd."""
    try:
        os.set_blocking(info_read, False)
        data = os.read(info_read, READ_CHUNK_BYTES)
        pid = json.loads(data)["child-pid"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    finally:
        os.close(info_read)
    return pid if isinstance(pid, int) and pid > 0 else None


def _await_exit(pid: int) -> bool:
    """Wait until the sandbox's init has exited; False when it is still running at the deadline.
    It is the PID namespace's init, and the kernel ends an init only after every other process
    in the namespace: once it is gone or a zombie, no process of the script can still write to
    ``out``. Killed at a timeout, the outer bwrap returns before that; a run that ended normally
    finds the init already gone."""
    deadline = time.monotonic() + TEARDOWN_SECONDS
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return True
        if state in ("Z", "X"):
            return True
        time.sleep(0.01)
    return False


# Only a success is remembered, per tools and user manager; a failure is probed again. A host
# whose cgroup delegation changes later is not noticed until the service restarts.
_PROVEN: set[tuple[str, ...]] = set()


def _probe(bwrap: str, prlimit: str, systemd_run: str = SYSTEMD_RUN) -> str | None:
    """Run a probe script under the full isolation. None when it saw only loopback, limits on
    address space, CPU time and file size, a read-only root, ``/dev`` and snapshot, no file
    beside its snapshot, and its cgroup stopped both its forks and its memory at their caps;
    otherwise why the backend cannot be trusted here."""
    tools = (bwrap, prlimit, systemd_run, manager_env()["XDG_RUNTIME_DIR"])
    if tools in _PROVEN:
        return None
    with tempfile.TemporaryDirectory(prefix="growbridge-sandbox-probe-") as folder:
        root = Path(folder)
        snapshot, out, script = root / "snapshot", root / "out", root / "probe.py"
        snapshot.mkdir()
        out.mkdir()
        (root / PROBE_OUTSIDE).write_text("must stay invisible")
        script.write_text(PROBE_SCRIPT)
        sandbox = BubblewrapSandbox(
            deny_read=[],
            memory_limit=PROBE_MEMORY_BYTES,
            tasks_limit=PROBE_TASKS_LIMIT,
            # its memfd is one file: the file size limit must not stop the fill before the cgroup
            limits=Limits(file_bytes=4 * PROBE_MEMORY_BYTES),
            bwrap=bwrap,
            prlimit=prlimit,
            systemd_run=systemd_run,
        )
        try:
            result = sandbox.run(script, snapshot, out, PROBE_TIMEOUT_SECONDS)
        except (OSError, Denied, UnsafeOutput) as error:
            return f"the probe could not start: {error}"
        if result.timed_out or not (out / "isolated").is_file():
            tail = result.stderr.strip()[-300:]
            return f"the probe run did not prove isolation (exit {result.exit_code}): {tail}"
        problem = _task_cap_verdict(out) or _memory_cap_verdict(out, result)
        if problem is not None:
            return problem
    _PROVEN.add(tools)
    return None


# How a run ends when the kernel kills the script: bwrap reports 128 + SIGKILL; should systemd
# stop the scope after the OOM kill, the outer bwrap itself may die of SIGKILL or SIGTERM.
KILLED_EXITS = frozenset({128 + signal.SIGKILL, -signal.SIGKILL, -signal.SIGTERM})
# The limit such an end names. The kernel kills a run in its scope only at the memory cap (the
# task cap refuses a fork instead); at the CPU time's soft limit bwrap reports 128 + SIGXCPU.
BWRAP_EXITS = {128 + signal.SIGXCPU: "cpu", **{code: "memory" for code in KILLED_EXITS}}


def _task_cap_verdict(out: Path) -> str | None:
    """None only when the probe's fork was refused with EAGAIN, as ``pids.max`` refuses it, after
    at least half of its task limit and before the limit itself. A stop far below the limit came
    from another limit, such as the address space, and proves nothing about the cgroup."""
    try:
        started, _, outcome = (out / "tasks").read_text(errors="replace").partition(" ")
        count = int(started)
    except (OSError, ValueError):
        return "the probe did not report how many processes it could start"
    if outcome == "eagain" and PROBE_TASKS_LIMIT // 2 <= count < PROBE_TASKS_LIMIT:
        return None
    return (
        f"the probe started {count} processes ({outcome[:200]}) under a task limit of "
        f"{PROBE_TASKS_LIMIT}: no cgroup task limit is proven"
    )


def _held_mib(stdout: str) -> int:
    """How many MiB the probe last reported holding in its memfd."""
    held = 0
    for line in stdout.splitlines():
        word, _, count = line.partition(" ")
        if word == "held" and count.isdigit():
            held = int(count)
    return held


def _memory_cap_verdict(out: Path, result: SandboxResult) -> str | None:
    """None only on positive evidence that the cgroup stopped the probe's fill: the kernel
    refused the memory, or killed the probe while it was filling, and it did so between half
    the cap and the cap. A probe that crashed, before or during the fill, proves nothing; nor
    does a stop elsewhere, which the host's own OOM killer or a full tmpfs would cause. Either
    way the backend is refused."""
    if (out / "uncapped").exists():
        return "the probe held more memory than its cap: no cgroup limit applies"
    if (out / "fill_failed").exists():
        reason = (out / "fill_failed").read_text(errors="replace")[:200]
        return f"the probe could not test the memory cap: {reason}"
    killed = (out / "filling").exists() and result.exit_code in KILLED_EXITS
    if not ((out / "refused").exists() or killed):
        return f"the probe's fill ended without proof of a memory cap (exit {result.exit_code})"
    held, cap = _held_mib(result.stdout), PROBE_MEMORY_BYTES // MIB
    if cap // 2 <= held < cap:
        return None
    return f"the probe's fill stopped at {held} MiB, not at its cgroup cap of {cap} MiB"


def bubblewrap_unavailable() -> str | None:
    """Why the Linux backend cannot be used on this host, or None when it can."""
    for binary in (BWRAP, PRLIMIT, SYSTEMD_RUN):
        if not os.access(binary, os.X_OK):
            return f"{binary} is not installed"
    return _probe(BWRAP, PRLIMIT, SYSTEMD_RUN)


def make_sandbox(deny_read: Sequence[Path] | None = None) -> Sandbox:
    """The isolation backend of this host (``deny_read`` defaults to the home directory); a
    refusing one where none is usable, never an unprotected run."""
    if sys.platform == "darwin" and os.path.exists(SANDBOX_EXEC):
        seatbelt = SeatbeltSandbox(deny_read)
        problem = seatbelt_unavailable(seatbelt)
        if problem is None:
            return seatbelt
        LOG.warning("analysis scripts cannot run: Python does not start in Seatbelt (%s)", problem)
        return RefusingSandbox("no usable isolation backend on this host")
    if sys.platform.startswith("linux"):
        problem = bubblewrap_unavailable()
        if problem is None:
            return BubblewrapSandbox(
                deny_read, bwrap=BWRAP, prlimit=PRLIMIT, systemd_run=SYSTEMD_RUN
            )
        LOG.warning("analysis scripts cannot run: bubblewrap is not usable (%s)", problem)
        return RefusingSandbox("no usable isolation backend on this host")
    return RefusingSandbox()
