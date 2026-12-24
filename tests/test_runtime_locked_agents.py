"""The real runtime with a model role at work while another program holds the AI roles' records: the
pump goes off on time, protection acts, no step fails, and the work goes on after the lock."""

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge.archive.db import is_busy
from growbridge.archive.models import ActionState, Budget, Channel, ResearchTask
from growbridge.config import Settings
from growbridge.ports import ActionRequest
from growbridge.sim.clock import FakeClock
from growbridge.sim.llm import ScriptedClient, text_reply
from growbridge.workflow.states import TaskState

TEST_SECONDS = 60.0
PUMP_SECONDS = 1.5
KIND = "database_locked"
STOP_SECONDS = 3.0  # far below a wait of 5 s for a lock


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


class LocksDuringTheCall(ScriptedClient):
    def __init__(self, replies, lock):
        super().__init__(replies)
        self.lock = lock

    async def create(self, **request):
        self.lock()
        return await super().create(**request)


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


@pytest_asyncio.fixture
async def runtime(world):
    instance = await world.boot(channels={"email": RecordingChannel()})
    project, _ = await world.approved_stage(instance)
    instance.budget.set(project, Budget(max_calls=20, max_cost=50.0))
    instance.tasks.create(
        ResearchTask(
            id="task-1",
            project_id=project,
            question="how is the stage going?",
            owner_role="orchestrator",
            budget=Budget(max_calls=10, max_cost=5.0),
            trigger_event_id="ev-1",
            correlation_id="corr-1",
        )
    )
    await world.beat(instance)
    await world.beat(instance)
    return instance


@pytest.fixture
def waits(runtime):
    """How long the statements that met a lock on the agents or workflow database were to wait."""
    found = []
    for db in (runtime.agents_db, runtime.workflow.store.db):
        db.connection = Connection(db.connection, found)
    return found


@pytest.fixture
def lock(runtime):
    """``lock()`` takes the write lock as another program would; ``lock.free()`` releases it."""
    held = []

    def take(db=None):
        held.append(sqlite3.connect((db or runtime.agents_db).path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")

    def free():
        for connection in held:
            connection.close()  # rolls back
        held.clear()

    take.free = free
    yield take
    free()


def told(runtime) -> list:
    return [alert for alert in runtime.book.open() if alert.kind == KIND]


def device_writes(world) -> list:
    return [c for c in world.sim.commands if c["method"] == "setConfigField"]


@pytest.mark.parametrize("moment", ["at the start", "during the answer"])
async def test_the_pump_goes_off_and_protection_acts_while_a_model_run_waits(
    world, runtime, lock, waits, moment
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
    client = ScriptedClient([text_reply("all is well")])
    if moment == "at the start":
        lock()
    else:
        client = LocksDuringTheCall([text_reply("all is well")], lock)

    async with asyncio.timeout(TEST_SECONDS):
        watering = asyncio.create_task(
            runtime.control.irrigate(request, PUMP_SECONDS, planned=True)
        )
        thinking = asyncio.create_task(runtime.run_agents(client))
        while not watering.done():
            await world.beat(runtime)
            await asyncio.sleep(0.05)
        record = await watering
        world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off
        for _ in range(10):
            await world.beat(runtime, 5.0)

    assert record.state is ActionState.CONFIRMED
    writes = [c["params"] for c in device_writes(world)]
    assert [params["O4"]["mOnOff"] for params in writes if "O4" in params] == [1, 0]
    light = world.sim.status()["light"]
    assert light["on"] == 0 or light["level"] == 0
    assert waits and set(waits) == {0}
    assert runtime.failing == set()
    if moment == "at the start":
        assert await thinking == 0 and client.requests == []
    else:
        assert not thinking.done()
    lock.free()
    async with asyncio.timeout(TEST_SECONDS):
        finished = await (thinking if not thinking.done() else runtime.run_agents(client))
    assert finished == 1 and len(client.requests) == 1
    assert runtime.tasks.get("task-1").state is TaskState.DONE
    project = runtime.tasks.get("task-1").project_id
    assert runtime.budget.usage(project).used_calls == 1
    said = [(e.kind, e.text) for e in runtime.conversation.entries(project)]
    assert said == [("reply", "all is well"), ("status", "done")]


@pytest.mark.parametrize("name", ["agents", "workflow"])
async def test_no_model_run_starts_during_a_lock_and_nothing_is_reported(runtime, lock, name):
    before = {(alert.kind, alert.key) for alert in runtime.book.open()}
    client = ScriptedClient([text_reply("all is well")])
    lock(runtime.agents_db if name == "agents" else runtime.workflow.store.db)

    assert await runtime.run_agents(client) == 0

    assert client.requests == []
    assert {(alert.kind, alert.key) for alert in runtime.book.open()} == before
    assert runtime.tasks.get("task-1").state is TaskState.IN_PROGRESS
    lock.free()
    assert await runtime.run_agents(client) == 1


async def test_a_lock_that_begins_after_the_first_look_is_no_failure(runtime, lock, monkeypatch):
    before = {(alert.kind, alert.key) for alert in runtime.book.open()}
    from growbridge import runtime_agents

    schedule = runtime_agents.schedule_audits

    def locked_then(given):
        lock()
        lock(runtime.workflow.store.db)
        return schedule(given)

    monkeypatch.setattr(runtime_agents, "schedule_audits", locked_then)
    client = ScriptedClient([text_reply("all is well")])

    assert await runtime.run_agents(client) == 0

    assert client.requests == []
    assert {(alert.kind, alert.key) for alert in runtime.book.open()} == before


async def test_a_lock_of_a_minute_is_one_warning_that_closes_by_itself(world, runtime, lock):
    lock()
    assert await runtime.run_agents(ScriptedClient([])) == 0  # the lock is met here

    await world.beat(runtime, 59.0)
    assert told(runtime) == []
    await world.beat(runtime, 1.0)  # 60 seconds exactly
    assert len(told(runtime)) == 1
    for _ in range(2):
        await world.beat(runtime, 1.0)

    [alert] = told(runtime)
    assert (alert.key, alert.severity, alert.count) == ("agents", "warning", 1)
    assert (alert.code, alert.params) == ("database_locked_agents", {"database": "agents"})
    assert "Device control still works" in alert.message
    assert runtime.failing == set()
    lock.free()
    await world.beat(runtime)
    assert told(runtime) == []


async def test_a_warning_left_open_by_the_last_process_closes(world, runtime):
    runtime.alert(KIND, "agents", "left open", "warning")
    await runtime.stop()

    again = await world.boot(channels={})
    await world.beat(again)

    assert told(again) == []


async def test_a_deadline_check_in_the_tick_needs_no_table_during_a_lock(runtime):
    tables = runtime.agents_db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
    assert "dispatch_claims" in {row["name"] for row in tables}


async def test_a_stop_during_the_lock_is_not_prolonged(runtime, lock, caplog):
    client = LocksDuringTheCall([text_reply("a private answer")], lock)
    thinking = asyncio.create_task(runtime.run_agents(client))
    async with asyncio.timeout(TEST_SECONDS):
        while runtime.agents_db.locked_since is None:
            await asyncio.sleep(0.01)
    loop = asyncio.get_running_loop()
    began = loop.time()

    thinking.cancel()  # as ``serve`` stops: the roles first, then the runtime
    await asyncio.gather(thinking, return_exceptions=True)
    await runtime.stop()

    assert loop.time() - began < STOP_SECONDS and thinking.cancelled()
    assert "the cost" in caplog.text and "task-1" in caplog.text
    assert "a private answer" not in caplog.text
