"""The data gaps of a history, a round and a daily report are read once, in a thread. A second read
gives the same answer but stops the event loop, so only counting the reads shows it."""

import asyncio
import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from e2e_support import DAY, STAGE, World, local

from growbridge.agents.llm import ToolCall
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import Settings
from growbridge.observer import episodes
from growbridge.sim.clock import FakeClock
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

TEST_SECONDS = 20.0
HOUR = 3600.0
DAY_SECONDS = 86400.0
ONCE_IN_A_THREAD = ["thread"]


class Reads:
    """``episodes.gaps_in``, noting for every call whether it ran on the event loop's thread."""

    def __init__(self, real: Callable, loop_thread: int):
        self.real = real
        self.loop_thread = loop_thread
        self.where: list[str] = []

    def __call__(self, *args, **kwargs):
        on_loop = threading.get_ident() == self.loop_thread
        self.where.append("event loop" if on_loop else "thread")
        return self.real(*args, **kwargs)


class CountingClient(ScriptedClient):
    """Notes how many reads there were each time the model is asked."""

    def __init__(self, replies: list, reads: Reads):
        super().__init__(replies)
        self.reads = reads
        self.before: list[int] = []

    async def create(self, **request):
        self.before.append(len(self.reads.where))
        return await super().create(**request)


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
    """A running stage with an hour without samples, and a model task of its project."""
    instance = await world.boot()
    project, _ = await world.approved_stage(instance, duration_seconds=int(10 * DAY_SECONDS))
    await world.beat(instance)
    await world.beat(instance, HOUR)
    instance.budget.set(project, Budget(max_calls=20, max_cost=50.0))
    instance.tasks.create(
        ResearchTask(
            id="task-gaps",
            project_id=project,
            question="what happened so far?",
            owner_role="researcher",
            budget=Budget(max_calls=10, max_cost=5.0),
            trigger_event_id="ev-gaps",
            correlation_id="corr-1",
        )
    )
    return instance


@pytest_asyncio.fixture
async def reads(runtime, monkeypatch) -> Reads:
    """Every read of the gaps from here on; a coroutine, so it is made on the loop's thread."""
    noted = Reads(episodes.gaps_in, threading.get_ident())
    monkeypatch.setattr(episodes, "gaps_in", noted)
    return noted


async def test_the_history_of_a_task_reads_the_gaps_once_in_a_thread(runtime, reads):
    client = CountingClient([text_reply("done")], reads)

    assert await asyncio.wait_for(runtime.run_agents(client), TEST_SECONDS) == 1

    assert reads.where == ONCE_IN_A_THREAD
    assert "no countable samples" in client.requests[0]["messages"][0]["content"]


async def test_reading_a_round_reads_the_gaps_once_in_a_thread(runtime, reads):
    round_id = runtime.workflow.store.stage(STAGE).round_id
    request = ToolCall(id="c1", name="read_round_history", input={"round_id": round_id})
    client = CountingClient([tool_reply(request), text_reply("done")], reads)

    assert await asyncio.wait_for(runtime.run_agents(client), TEST_SECONDS) == 1

    asked, answered = client.before  # the reads before the first are of the task's own history
    assert reads.where[asked:answered] == ONCE_IN_A_THREAD
    result = client.requests[-1]["messages"][-1]["content"][0]
    assert not result.get("is_error") and '"data_gap"' in result["content"]


async def test_the_daily_report_reads_the_gaps_once_in_a_thread(world, runtime, reads):
    project = runtime.workflow.stage(STAGE).project_id
    assert runtime.reports.get(project, DAY) is None

    await asyncio.wait_for(world.beat(runtime, DAY_SECONDS), TEST_SECONDS)

    assert runtime.reports.get(project, DAY) is not None
    assert reads.where == ONCE_IN_A_THREAD
