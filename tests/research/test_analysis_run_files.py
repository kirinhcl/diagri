"""A run keeps its full stdout and stderr next to its outputs, and runs can be read back."""

from pathlib import Path

import pytest

from growbridge.archive.db import Database
from growbridge.archive.ids import file_digest
from growbridge.archive.models import Snapshot
from growbridge.research.analysis import ConfirmatoryRunner
from growbridge.research.sandbox import SandboxResult
from growbridge.sim.clock import FakeClock
from growbridge.sim.fixtures import make_protocol

SCRIPT = b"print('frozen analysis')\n"


class FixedSandbox:
    def __init__(self, stdout: str = "out", stderr: str = ""):
        self.result = SandboxResult(0, stdout, stderr, False)

    def run(self, script, snapshot_dir, out_dir, timeout):
        return self.result


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "research.db")
    yield database
    database.close()


@pytest.fixture
def snapshot_dir(tmp_path):
    directory = tmp_path / "snapshot"
    directory.mkdir()
    (directory / "samples.jsonl").write_text('{"v": 1}\n')
    (directory / "manifest.json").write_text('{"files": "samples.jsonl"}')
    return directory


def snapshot_of(directory) -> Snapshot:
    return Snapshot(
        id="snap-1",
        experiment_id="experiment-1",
        version=1,
        created_at=1_800_000_000.0,
        manifest_sha256=file_digest(directory / "manifest.json"),
        complete=True,
        coverage=0.99,
        files={"samples.jsonl": file_digest(directory / "samples.jsonl")},
    )


def _run(db, tmp_path, snapshot_dir, sandbox):
    runner = ConfirmatoryRunner(db, FakeClock(), sandbox, tmp_path / "work")
    protocol = make_protocol()
    runner.freeze_analysis(protocol, SCRIPT, "alice")
    script = tmp_path / "analysis.py"
    script.write_bytes(SCRIPT)
    return runner, runner.run(protocol, snapshot_of(snapshot_dir), snapshot_dir, script)


def test_finish_writes_stdout_and_stderr(db, tmp_path, snapshot_dir):
    runner, run = _run(db, tmp_path, snapshot_dir, FixedSandbox("x" * 10_000, "warn"))
    folder = tmp_path / "work" / run.id
    assert (folder / "stdout.txt").read_text(encoding="utf-8") == "x" * 10_000
    assert (folder / "stderr.txt").read_text(encoding="utf-8") == "warn"


def test_run_records_lists_runs_of_a_snapshot(db, tmp_path, snapshot_dir):
    runner, run = _run(db, tmp_path, snapshot_dir, FixedSandbox())
    (record,) = runner.run_records("snap-1")
    assert record.id == run.id
    assert record.exit_code == 0
    assert record.folder.name == record.id
    assert runner.script_bytes(record.script_sha256) == SCRIPT
    assert runner.run_records("snap-other") == ()


def test_unwritable_folder_keeps_the_run(db, tmp_path, snapshot_dir, monkeypatch):
    def refuse(self, *args, **kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(Path, "write_text", refuse)
    runner, run = _run(db, tmp_path, snapshot_dir, FixedSandbox())
    assert run.status == "succeeded"
    (record,) = runner.run_records("snap-1")
    assert record.finished_at is not None
