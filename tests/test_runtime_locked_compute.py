"""The real runtime with a compute job under way while another program holds the compute records:
the pump goes off on time, protection acts, no step fails, and the job is recorded once after the
lock. The compute backend is the in-memory one."""

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge.archive.db import is_busy
from growbridge.archive.models import ActionState, Channel
from growbridge.compute.backend import JobTemplate
from growbridge.config import Settings
from growbridge.ports import ActionRequest
from growbridge.runtime_locks import COMPUTE, LockedRecords
from growbridge.sim.clock import FakeClock
from growbridge.sim.compute import FakeBackend

TEST_SECONDS = 60.0
PUMP_SECONDS = 1.5
KIND = "database_locked"
STOP_SECONDS = 3.0  # far below a wait of 5 s for a lock
ROLE = "researcher"
TEMPLATE = JobTemplate(
    id="segment",
    version=1,
    script="segment.sh",
    parameters={},
    max_cpu_hours=10.0,
    max_storage_gb=5.0,
)


class Connection:
    """The database's connection, noting how long each statement that met a lock was to wait."""

    def __init__(self, real, waits):
        self._real, self.waits = real, waits

    def execute(self, sql, params=()):
        try:
            return self._real.execute(sql, params)
        except sqlite3.OperationalError as error:
            if is_busy(error):
                self.waits.append(self._real.execute("PRAGMA busy_timeout").fetchone()[0])
            raise

    def __getattr__(self, name):
        return getattr(self._real, name)


class LocksAfterTheAnswer(FakeBackend):
    """``then[operation]`` runs once, when the backend has just answered."""

    def __init__(self):
        super().__init__()
        self.then = {}
        self.status_calls = 0

    async def submit(self, *args, **kwargs):
        job_id = await super().submit(*args, **kwargs)
        self.then.pop("submit", lambda: None)()
        return job_id

    async def status(self, job_id):
        self.status_calls += 1
        job = await super().status(job_id)
        self.then.pop("status", lambda: None)()
        return job


@pytest.fixture
def backend():
    return LocksAfterTheAnswer()


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        auto_research=True,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


async def boot(world, backend):
    return await world.boot(
        channels={"email": RecordingChannel()},
        compute_backend=backend,
        compute_templates=[TEMPLATE],
        compute_members={ROLE: "csc_robot"},
    )


@pytest_asyncio.fixture
async def runtime(world, backend):
    instance = await boot(world, backend)
    instance.compute.set_task_budget("task-1", 100.0, 100.0)
    instance.compute.record_balance(500.0, "alice")
    await world.approved_stage(instance)
    await world.beat(instance)
    await instance.backups.task  # it reads the compute database from a thread
    await world.beat(instance)
    return instance


@pytest.fixture
def waits(runtime):
    """How long the statements that met a lock on the compute database were to wait."""
    found = []
    runtime.compute.db.never_wait(runtime.clock.monotonic)  # as the end of a start does
    runtime.compute.db.connection = Connection(runtime.compute.db.connection, found)
    return found


@pytest.fixture
def lock(runtime):
    """``lock()`` takes the write lock as another program would; ``lock.free()`` releases it."""
    held = []

    def take():
        held.append(sqlite3.connect(runtime.compute.db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")

    def free():
        for connection in held:
            connection.close()  # rolls back
        held.clear()

    take.free = free
    yield take
    free()


def submitting(runtime):
    return runtime.compute.submit_compute_job("task-1", ROLE, TEMPLATE.id, {}, {})


def attempts(runtime) -> list[dict]:
    return [dict(row) for row in runtime.compute.db.query("SELECT * FROM compute_attempts")]


def told(runtime) -> list:
    return [alert for alert in runtime.book.open() if alert.kind == KIND]


async def met(runtime) -> None:
    async with asyncio.timeout(TEST_SECONDS):
        while runtime.compute.db.locked_since is None:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("moment", ["submitting", "polling", "a poll that is due"])
async def test_the_pump_goes_off_and_protection_acts_while_a_job_waits(
    world, runtime, backend, lock, waits, moment
):
    stage = runtime.workflow.stage(STAGE)
    request = ActionRequest(
        request_id="planned-0001",
        right_number=stage.right_number,
        channel=Channel.PUMP,
        level=1,
        trigger="planned irrigation water",
        experiment_id=stage.experiment_id,
        stage_id=STAGE,
        operator="op-1",
    )
    working = None
    if moment != "submitting":
        await submitting(runtime)
        backend.finish("job-1")
        world.clock.advance(61.0)  # due for a poll at the first beat below
        await runtime.bridge.request("getDevSta")
    if moment == "a poll that is due":
        lock()
    else:
        backend.then["submit" if moment == "submitting" else "status"] = lock

    async with asyncio.timeout(TEST_SECONDS):
        watering = asyncio.create_task(
            runtime.control.irrigate(request, PUMP_SECONDS, planned=True)
        )
        if moment == "submitting":
            working = asyncio.create_task(submitting(runtime))
        await met_while_beating(world, runtime)
        while not watering.done():
            await world.beat(runtime)
            await asyncio.sleep(0.05)
        record = await watering
        world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off
        for _ in range(10):
            await world.beat(runtime, 5.0)

    assert record.state is ActionState.CONFIRMED
    writes = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    assert [params["O4"]["mOnOff"] for params in writes if "O4" in params] == [1, 0]
    light = world.sim.status()["light"]
    assert light["on"] == 0 or light["level"] == 0
    assert waits and set(waits) == {0}
    assert runtime.failing == set()
    assert backend.status_calls == (1 if moment == "polling" else 0)
    [row] = attempts(runtime)
    assert row["phase"] == ("prepared" if moment == "submitting" else "queued")
    lock.free()
    if working is not None:
        assert (await asyncio.wait_for(working, TEST_SECONDS)).phase == "queued"
    else:
        await world.beat(runtime)
        assert attempts(runtime)[0]["phase"] == "fetching"
    assert len(attempts(runtime)) == len(backend.submit_calls) == len(backend.jobs) == 1


async def met_while_beating(world, runtime) -> None:
    """The lock is met while the pump is still on."""
    for _ in range(3):
        await world.beat(runtime)
        await asyncio.sleep(0.05)
    assert runtime.compute.db.locked_since is not None
    assert world.sim.config["outlet"]["O4"]["mOnOff"] == 1


async def test_a_lock_of_a_minute_is_one_warning_that_closes_by_itself(world, runtime, lock, waits):
    lock()
    with pytest.raises(sqlite3.OperationalError):
        await submitting(runtime)  # the lock is met here

    await world.beat(runtime, 59.0)
    assert told(runtime) == []
    await world.beat(runtime, 1.0)  # 60 seconds exactly
    assert len(told(runtime)) == 1
    for _ in range(2):
        await world.beat(runtime, 1.0)

    [alert] = told(runtime)
    assert (alert.key, alert.severity, alert.count) == ("compute", "warning", 1)
    assert (alert.code, alert.params) == ("database_locked_compute", {"database": "compute"})
    assert "Device control still works" in alert.message
    assert runtime.failing == set()
    lock.free()
    await world.beat(runtime)
    assert told(runtime) == []


async def test_the_step_tells_of_the_lock_and_that_it_is_over(world, runtime, lock, waits):
    """The step by itself; the test above goes through the runtime's tick."""
    records = LockedRecords(COMPUTE)
    lock()
    with pytest.raises(sqlite3.OperationalError):
        await submitting(runtime)

    world.clock.advance(59.0)
    records.step(runtime)
    assert told(runtime) == []
    world.clock.advance(1.0)
    records.step(runtime)

    [alert] = told(runtime)
    assert (alert.key, alert.severity) == ("compute", "warning")
    lock.free()
    records.step(runtime)
    assert told(runtime) == []


async def test_without_a_compute_service_a_warning_left_open_closes(world):
    runtime = await world.boot(channels={})
    runtime.alert(KIND, COMPUTE, "left open", "warning")

    LockedRecords(COMPUTE).step(runtime)

    assert told(runtime) == []


async def test_after_the_start_no_write_waits_for_the_compute_database(runtime):
    assert runtime.compute.db.one("PRAGMA busy_timeout")[0] == 0


async def test_a_stop_while_a_submit_waits_is_short_and_the_job_is_found_again(
    world, runtime, backend, lock, waits, caplog
):
    backend.then["submit"] = lock
    working = asyncio.create_task(submitting(runtime))
    await met(runtime)
    loop = asyncio.get_running_loop()
    began = loop.time()

    working.cancel()  # as ``serve`` stops: the roles first, then the runtime
    await asyncio.gather(working, return_exceptions=True)
    await runtime.stop()

    assert loop.time() - began < STOP_SECONDS and working.cancelled()
    assert "the job id of compute attempt" in caplog.text
    lock.free()
    again = await boot(world, backend)
    assert attempts(again)[0]["phase"] == "prepared"
    await world.beat(again, 600.0)
    [row] = attempts(again)
    assert (row["phase"], row["remote_job_id"]) == ("queued", "job-1")
    assert len(backend.submit_calls) == 1
