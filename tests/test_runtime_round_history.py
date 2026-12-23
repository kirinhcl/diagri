"""The tick keeps running, and a watering ends on time, while a model reads a round in full."""

import asyncio
import json

import pytest
import pytest_asyncio
from test_runtime_recent_samples import (
    PUMP_SECONDS,
    STAGE,
    TEST_SECONDS,
    Held,
    World,
    _pump_writes,
    _ticks,
    _until_entered,
    local,
)

from growbridge.agents.llm import ToolCall
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import Settings
from growbridge.observer import episodes
from growbridge.sim.clock import FakeClock
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

TASK = "task-round"
HOUR = 3600.0


class ReadingClient(ScriptedClient):
    """Asks for the round's history. The reads of the gaps are held from that moment on: the one
    for the history the task starts with is over by then."""

    def __init__(self, round_id: str, monkeypatch):
        request = ToolCall(id="c1", name="read_round_history", input={"round_id": round_id})
        super().__init__([tool_reply(request), text_reply("done")])
        self.held = Held(episodes.gaps_in)
        self._monkeypatch = monkeypatch

    async def create(self, **request):
        self._monkeypatch.setattr(episodes, "gaps_in", self.held)
        return await super().create(**request)

    def answer(self) -> dict:
        result = self.requests[-1]["messages"][-1]["content"][0]
        assert not result.get("is_error"), result["content"]
        body = next(line for line in result["content"].splitlines() if line.startswith("{"))
        return json.loads(body)  # the other lines mark it as data from a tool


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        auto_research=True,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    """A running stage with an hour without samples, and a task to read its round."""
    instance = await world.boot()
    project, _ = await world.approved_stage(instance, duration_seconds=86400)
    await world.beat(instance)
    await world.beat(instance, HOUR)
    instance.budget.set(project, Budget(max_calls=20, max_cost=50.0))
    instance.tasks.create(
        ResearchTask(
            id=TASK,
            project_id=project,
            question="what happened in this round?",
            owner_role="researcher",
            budget=Budget(max_calls=10, max_cost=5.0),
            trigger_event_id="ev-round",
            correlation_id="corr-1",
        )
    )
    return instance


async def _while_reading(runtime, client: ReadingClient, during) -> dict:
    """Run the task; ``during`` happens while the tool's read waits. Returns its answer."""
    running = asyncio.create_task(runtime.run_agents(client))
    try:
        await _until_entered(client.held, lambda: not running.done())
        await asyncio.wait_for(during(), TEST_SECONDS)
        assert len(client.requests) == 1 and not client.held.release.is_set()
    finally:
        client.held.release.set()
    assert await asyncio.wait_for(running, TEST_SECONDS) == 1
    assert client.held.released_in_time, "the event loop waited for the held step"
    return client.answer()


@pytest.fixture
def client(runtime, monkeypatch):
    reading = ReadingClient(runtime.workflow.store.stage(STAGE).round_id, monkeypatch)
    yield reading
    reading.held.release.set()


async def test_ticks_run_while_a_round_is_read(world, runtime, client):
    answer = await _while_reading(runtime, client, lambda: _ticks(world, runtime))

    assert answer["round_id"] == runtime.workflow.store.stage(STAGE).round_id
    assert "data_gap" in [episode["kind"] for episode in answer["episodes"]]


async def test_a_watering_ends_on_time_while_a_round_is_read(world, runtime, client):
    world.sim.commands.clear()

    await _while_reading(runtime, client, lambda: runtime.bridge.pump(PUMP_SECONDS))

    assert _pump_writes(world) == [1, 0]
