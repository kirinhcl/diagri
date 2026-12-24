"""The one confirmatory run of a snapshot while another program holds its database: it does not
start then, and once it ran its result waits for the lock."""

import asyncio
import sqlite3

import pytest
from test_research_frozen import SCRIPT, ScriptedSandbox, snapshot_of

from growbridge.archive.db import Database, is_busy
from growbridge.ports import Denied
from growbridge.research.analysis import ConfirmatoryRunner
from growbridge.sim.clock import FakeClock
from growbridge.sim.fixtures import make_protocol

TEST_SECONDS = 30.0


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


@pytest.fixture
def sandbox():
    return ScriptedSandbox()


@pytest.fixture
def runner(db, sandbox, tmp_path):
    made = ConfirmatoryRunner(db, FakeClock(), sandbox, tmp_path / "work")
    made.freeze_analysis(make_protocol(), SCRIPT, "alice")
    db.never_wait()
    return made


class Lock:
    """The write lock as another program takes it: in the sandbox's thread, freed on the loop's."""

    def __init__(self, path):
        self.connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)

    def take(self):
        self.connection.execute("BEGIN IMMEDIATE")

    def free(self):
        self.connection.close()  # rolls back


@pytest.fixture
def lock(db):
    made = Lock(db.path)
    yield made
    made.free()


async def asleep(db) -> None:
    async with asyncio.timeout(TEST_SECONDS):
        while db.locked_since is None:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.6)  # more than two tries
    assert db.depth == 0


async def test_a_claim_during_a_lock_leaves_nothing_and_can_be_repeated(
    runner, sandbox, snapshot_dir, lock
):
    protocol, snapshot = make_protocol(), snapshot_of(snapshot_dir)
    lock.take()

    with pytest.raises(sqlite3.OperationalError) as caught:
        await runner.run_frozen(protocol, snapshot, snapshot_dir, "bob")

    assert is_busy(caught.value)
    assert sandbox.calls == [] and list(runner.work_root.iterdir()) == []
    assert runner.status("snap-1", protocol) == "none"
    lock.free()
    run = await runner.run_frozen(protocol, snapshot, snapshot_dir, "bob")
    assert run.status == "succeeded"


async def test_a_result_during_a_lock_is_stored_after_it(runner, sandbox, snapshot_dir, lock, db):
    protocol, snapshot = make_protocol(), snapshot_of(snapshot_dir)
    sandbox.during = lock.take
    running = asyncio.create_task(runner.run_frozen(protocol, snapshot, snapshot_dir, "bob"))
    await asleep(db)
    assert not running.done() and runner.status("snap-1", protocol) == "running"
    lock.free()

    async with asyncio.timeout(TEST_SECONDS):
        run = await running

    assert run.status == "succeeded" and runner.status("snap-1", protocol) == "succeeded"
    assert runner.completed("snap-1", protocol) and len(sandbox.calls) == 1


async def test_a_refusal_of_the_sandbox_during_a_lock_releases_the_attempt(
    runner, sandbox, snapshot_dir, lock, db
):
    protocol, snapshot = make_protocol(), snapshot_of(snapshot_dir)
    sandbox.during, sandbox.error = lock.take, Denied("unavailable", "no sandbox here")
    running = asyncio.create_task(runner.run_frozen(protocol, snapshot, snapshot_dir, "bob"))
    await asleep(db)
    lock.free()

    async with asyncio.timeout(TEST_SECONDS):
        with pytest.raises(Denied, match="no sandbox here"):
            await running

    assert runner.status("snap-1", protocol) == "none"


async def test_a_result_that_meets_a_closed_database_is_named_in_the_log(
    runner, sandbox, snapshot_dir, lock, db, caplog
):
    """The service stops while the result waits: the next start settles the run as interrupted."""
    protocol, snapshot = make_protocol(), snapshot_of(snapshot_dir)
    sandbox.during = lock.take
    running = asyncio.create_task(runner.run_frozen(protocol, snapshot, snapshot_dir, "bob"))
    await asleep(db)
    db.close()

    async with asyncio.timeout(TEST_SECONDS):
        with pytest.raises(sqlite3.ProgrammingError):
            await running

    assert "the result of analysis run" in caplog.text
