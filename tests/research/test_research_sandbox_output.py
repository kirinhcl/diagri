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


def test_an_output_that_cannot_be_checked_without_following_links_is_moved_aside(
    tmp_path, monkeypatch
):
    """Where the system cannot unlock a folder without following a link, the output is not
    trusted: it is moved aside and the run fails, so nothing reads it as the run's result."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "locked").mkdir(mode=0o000)

    def no_unlock(*_args, **_kwargs):
        raise NotImplementedError("chmod: follow_symlinks unavailable on this platform")

    monkeypatch.setattr(sandbox_module.os, "chmod", no_unlock)
    with pytest.raises(UnsafeOutput):
        sandbox_module._finish(out, SandboxResult(0, "", "", False))
    monkeypatch.undo()

    assert not out.exists()
    unsafe = tmp_path / "out.unsafe"
    assert (unsafe / "locked").exists()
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
