"""What every backend does around the run: bounded output, no stdin, no links left in ``out``."""

import contextlib
import os
import stat
import sys
from pathlib import Path

import pytest

from growbridge.ports import Denied
from growbridge.research import sandbox as sandbox_module
from growbridge.research.sandbox import (
    OUTPUT_LIMIT_BYTES,
    SandboxResult,
    UnsafeOutput,
    bubblewrap_args,
    execute_captured,
    remove_links,
)

TIMEOUT = 20.0


def python(code: str) -> list[str]:
    return [sys.executable, "-I", "-c", code]


def test_output_beyond_the_limit_keeps_its_start_and_its_end(tmp_path):
    """A script that prints without end must not fill the server's memory."""
    code = "import sys; sys.stdout.write('S' + 'x' * 8_000_000 + 'E'); sys.stderr.write('s' * 5)"

    result = execute_captured(python(code), tmp_path, TIMEOUT)

    assert result.exit_code == 0
    assert len(result.stdout) < OUTPUT_LIMIT_BYTES + 100
    assert result.stdout.startswith("S") and result.stdout.endswith("E")
    assert "bytes dropped" in result.stdout
    assert result.stderr == "sssss"


def test_a_traceback_at_the_end_of_long_output_survives(tmp_path):
    code = "import sys; sys.stderr.write('noise\\n' * 2_000_000); raise ValueError('the cause')"

    result = execute_captured(python(code), tmp_path, TIMEOUT)

    assert result.exit_code != 0
    assert "ValueError: the cause" in result.stderr


@pytest.fixture
def parent_stdin_with_data():
    """Put readable data on this process's fd 0, so an inherited stdin would show."""
    read_end, write_end = os.pipe()
    os.write(write_end, b"server terminal input")
    os.close(write_end)
    saved = os.dup(0)
    os.dup2(read_end, 0)
    try:
        yield
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(read_end)


def test_the_child_reads_nothing_from_the_parent_stdin(tmp_path, parent_stdin_with_data):
    result = execute_captured(
        python("import sys; print(repr(sys.stdin.read()))"), tmp_path, TIMEOUT
    )

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "''"


def test_a_run_past_its_timeout_is_killed_and_keeps_its_partial_output(tmp_path):
    code = "import sys, time; print('started', flush=True); time.sleep(30)"

    result = execute_captured(python(code), tmp_path, 1.0)

    assert result.timed_out is True
    assert result.exit_code == -1
    assert "started" in result.stdout


def test_undecodable_output_is_replaced_not_raised(tmp_path):
    result = execute_captured(
        python("import sys; sys.stdout.buffer.write(b'ok\\xff')"), tmp_path, TIMEOUT
    )

    assert result.stdout.startswith("ok")


def test_links_and_special_files_are_removed_from_the_output(tmp_path):
    out = tmp_path / "out"
    (out / "tables").mkdir(parents=True)
    (out / "result.csv").write_text("a,b\n")
    (out / "tables" / "t1.csv").write_text("1,2\n")
    secret = tmp_path / "secret.txt"
    secret.write_text("host secret")
    (out / "leak.txt").symlink_to(secret)
    (out / "tables" / "home").symlink_to(Path.home(), target_is_directory=True)
    (out / "dangling").symlink_to(tmp_path / "missing")
    os.mkfifo(out / "pipe")

    removed = remove_links(out)

    assert removed == ["dangling", "leak.txt", "pipe", "tables/home"]
    assert sorted(str(p.relative_to(out)) for p in out.rglob("*")) == [
        "result.csv",
        "tables",
        "tables/t1.csv",
    ]
    assert secret.read_text() == "host secret"  # the target itself is untouched


def test_an_output_without_links_is_left_as_it_is(tmp_path):
    (tmp_path / "result.json").write_text("{}")

    assert remove_links(tmp_path) == []
    assert (tmp_path / "result.json").read_text() == "{}"


def test_unlocking_a_folder_never_changes_what_a_link_points_to(tmp_path):
    """Should a folder become a link between the check and the unlock, the unlock changes the
    link itself (macOS) or nothing at all (Linux refuses), never a folder on the host."""
    host_folder = tmp_path / "host-folder"
    host_folder.mkdir(mode=0o500)
    entry = tmp_path / "entry"
    entry.symlink_to(host_folder)
    seen_by_lstat = stat.S_IFDIR | 0o500  # the entry was a locked folder when it was checked

    with contextlib.suppress(NotImplementedError):
        sandbox_module._owner_may_enter(entry, seen_by_lstat)

    assert stat.S_IMODE(host_folder.stat().st_mode) == 0o500


def make_output_with_a_link_to_the_host(tmp_path) -> tuple[Path, Path]:
    host_folder = tmp_path / "host"
    host_folder.mkdir()
    (host_folder / "secret.txt").write_text("host secret")
    out = tmp_path / "out"
    (out / "tables").mkdir(parents=True)
    (out / "tables" / "t1.csv").write_text("1,2")
    (out / "into-host").symlink_to(host_folder)
    return out, host_folder


def assert_locked_and_untouched(tmp_path, out, host_folder):
    unsafe = tmp_path / "out.unsafe"
    assert not out.exists()
    assert stat.S_IMODE(unsafe.lstat().st_mode) == 0
    assert (host_folder / "secret.txt").read_text() == "host secret"
    unsafe.chmod(0o700)


def test_a_rejected_output_is_deleted_without_following_its_links(tmp_path):
    """Nothing the script left may stay where a reader of the run folder could follow it."""
    out, host_folder = make_output_with_a_link_to_the_host(tmp_path)

    with pytest.raises(UnsafeOutput):
        sandbox_module._reject_output(out, "a test")

    assert not out.exists() and not (tmp_path / "out.unsafe").exists()
    assert (host_folder / "secret.txt").read_text() == "host secret"


def test_a_rejected_output_that_cannot_be_deleted_is_locked(tmp_path, monkeypatch):
    """A process of the script still writing can make the delete fail: the renamed folder is
    locked, so no reader can enter it and follow what is inside."""
    out, host_folder = make_output_with_a_link_to_the_host(tmp_path)

    def busy(_path, *_args, **_kwargs):
        raise OSError(39, "Directory not empty")

    busy.avoids_symlink_attacks = True  # as the real one here: the delete itself fails
    monkeypatch.setattr(sandbox_module.shutil, "rmtree", busy)
    with pytest.raises(UnsafeOutput):
        sandbox_module._reject_output(out, "a test")
    monkeypatch.undo()

    assert_locked_and_untouched(tmp_path, out, host_folder)


def test_a_rejected_output_with_a_folder_the_script_locked_is_locked(tmp_path):
    out, host_folder = make_output_with_a_link_to_the_host(tmp_path)
    (out / "tables").chmod(0o500)

    with pytest.raises(UnsafeOutput):
        sandbox_module._reject_output(out, "a test")

    assert_locked_and_untouched(tmp_path, out, host_folder)
    (tmp_path / "out.unsafe" / "tables").chmod(0o700)


def test_a_rejected_output_is_never_walked_by_path(tmp_path, monkeypatch):
    """Where ``rmtree`` cannot work through open folders, a link swapped in meanwhile could lead
    it onto the host: the output is locked instead of deleted."""
    out, host_folder = make_output_with_a_link_to_the_host(tmp_path)
    monkeypatch.setattr(sandbox_module.shutil.rmtree, "avoids_symlink_attacks", False)

    with pytest.raises(UnsafeOutput):
        sandbox_module._reject_output(out, "a test")
    monkeypatch.undo()

    assert_locked_and_untouched(tmp_path, out, host_folder)
    assert (tmp_path / "out.unsafe" / "tables" / "t1.csv").read_text() == "1,2"


def test_an_output_that_cannot_be_checked_safely_is_locked_away(tmp_path, monkeypatch):
    """A system that cannot unlock a folder without following links (glibc before 2.32): the
    output is rejected, and since it cannot be deleted safely either, it is locked."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "locked").mkdir(mode=0o000)
    real_chmod = os.chmod

    def no_unlock_without_following(path, mode, *, follow_symlinks=True, **kwargs):
        if not follow_symlinks:
            raise NotImplementedError("chmod: follow_symlinks unavailable on this platform")
        return real_chmod(path, mode, **kwargs)

    monkeypatch.setattr(sandbox_module.os, "chmod", no_unlock_without_following)
    with pytest.raises(UnsafeOutput):
        sandbox_module._finish(out, SandboxResult(0, "", "", False))
    monkeypatch.undo()

    unsafe = tmp_path / "out.unsafe"
    assert not out.exists()
    assert stat.S_IMODE(unsafe.lstat().st_mode) == 0
    unsafe.chmod(0o700)
    (unsafe / "locked").chmod(0o700)


@pytest.fixture
def run_paths(tmp_path):
    snapshot, out = tmp_path / "snapshot", tmp_path / "out"
    snapshot.mkdir()
    out.mkdir()
    script = tmp_path / "job.py"
    script.write_text("pass\n")
    return {"script": script, "snapshot": snapshot, "out": out}


@pytest.mark.parametrize("root", [Path("/"), Path.home()])
def test_a_mount_that_would_expose_everything_or_a_denied_root_is_refused(run_paths, root):
    with pytest.raises(Denied) as caught:
        bubblewrap_args(read_only=[root], deny_read=[Path.home()], **run_paths)

    assert caught.value.code == "sandbox_unavailable"


@pytest.mark.parametrize("holder", ["read_only", "snapshot", "out"])
def test_no_mount_may_hold_the_user_managers_sockets(run_paths, tmp_path, holder):
    """Inside ``XDG_RUNTIME_DIR`` lies the socket of the user's systemd manager, which would
    start any command for the script outside the sandbox."""
    install = tmp_path / "install"
    install.mkdir()
    folder = install if holder == "read_only" else run_paths[holder]
    runtime = folder / "run" / "user" / "1001"

    with pytest.raises(Denied) as caught:
        bubblewrap_args(read_only=[install], deny_read=[], hidden=[runtime], **run_paths)

    assert caught.value.code == "sandbox_unavailable"


def test_a_mount_beside_the_user_managers_sockets_is_allowed(run_paths, tmp_path):
    install = tmp_path / "install"
    install.mkdir()

    args = bubblewrap_args(
        read_only=[install], deny_read=[], hidden=[tmp_path / "run" / "user" / "1001"], **run_paths
    )

    assert str(install) in args
