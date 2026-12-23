"""The runtime's tick keeps running, and a watering ends on time, while a model role freezes a
stage, looks at its data or has a report read its samples: none of them holds the event loop, or
the archive's connection, for as long as a long stage takes to read."""

import asyncio
import json
import threading

import pytest
import pytest_asyncio

from growbridge.agents import handlers_report
from growbridge.agents.llm import ToolCall
from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import Budget, ResearchTask
from growbridge.ports import Actor
from growbridge.runtime import build_runtime
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol, make_safety, treated_run_sheet
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

TICKS_REQUIRED = 3
STUCK_SECONDS = 5.0  # a step that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0
PUMP_SECONDS = 0.1
TASK = "task-freeze"
STAGE = "stage-1"
EXPERIMENT = "experiment-1"


class Held:
    """A function that waits, on whatever thread calls it, until the loop releases it."""

    def __init__(self, real):
        self.real = real
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = True

    def __call__(self, *args, **kwargs):
        self.entered.set()
        self.released_in_time &= self.release.wait(STUCK_SECONDS)
        return self.real(*args, **kwargs)


@pytest.fixture
def hold(monkeypatch):
    """``hold(module, name)`` makes that function wait until the test releases it."""
    made = []

    def install(module, name):
        held = Held(getattr(module, name))
        monkeypatch.setattr(module, name, held)
        made.append(held)
        return held

    yield install
    for held in made:
        held.release.set()


@pytest.fixture
def device():
    return SimulatedTransport()


@pytest_asyncio.fixture
async def runtime(settings, device):
    instance = build_runtime(
        settings.model_copy(update={"auto_research": True}), lambda _: device, FakeClock()
    )
    instance.bridge.request_timeout = 0.2
    instance.bridge.readback_interval = 0.01
    instance.control.register_host()
    await instance.start()
    yield instance
    await instance.stop()


async def _reading(runtime) -> None:
    """A second passes and the device reports its state."""
    runtime.clock.advance(1)
    await runtime.bridge.request("getDevSta")


async def _running_stage(runtime) -> str:
    """A started stage with a few archived samples and a researcher task; the protocol's id."""
    flow = runtime.workflow
    operator = Actor(kind="operator", id="op-1", reauth_at=runtime.clock.now())
    runtime.control.approve_safety(make_safety(), "op-1")
    project = flow.create_project("light series", operator)
    protocol = make_protocol(project_id=project)
    flow.save_protocol(protocol, operator)
    round_id = flow.create_round(project, protocol.id, operator)
    runtime.budget.set(project, Budget(max_calls=20, max_cost=50.0))
    sheet = treated_run_sheet(project_id=project, protocol_id=protocol.id)
    flow.submit_run_sheet(round_id, sheet, operator)
    flow.approve(STAGE, operator)
    await flow.start_stage(STAGE, operator)
    for _ in range(3):
        await _reading(runtime)
        await runtime.tick()
    runtime.tasks.create(
        ResearchTask(
            id=TASK,
            project_id=project,
            question="report the canopy data",
            owner_role="researcher",
            budget=Budget(max_calls=10, max_cost=5.0),
            trigger_event_id="ev-freeze",
            correlation_id="corr-1",
        )
    )
    return protocol.id


def _client(name: str, **fields) -> ScriptedClient:
    request = ToolCall(id="c1", name=name, input={"task_id": TASK, **fields})
    return ScriptedClient([tool_reply(request), text_reply("done")])


def _answer(client: ScriptedClient) -> dict:
    result = client.requests[-1]["messages"][-1]["content"][0]
    assert not result.get("is_error"), result["content"]
    body = next(line for line in result["content"].splitlines() if line.startswith("{"))
    return json.loads(body)  # the other lines mark it as data from a tool


async def _while_held(runtime, held, client, during) -> dict:
    """Run the model role; ``during`` happens on the loop before the held step is released."""
    running = asyncio.create_task(runtime.run_agents(client))
    try:
        while not held.entered.is_set() and not running.done():
            await asyncio.sleep(0.001)
        await asyncio.wait_for(during(), TEST_SECONDS)
    finally:
        held.release.set()
    assert await asyncio.wait_for(running, TEST_SECONDS) == 1
    assert held.entered.is_set(), "the held step never ran"
    assert held.released_in_time, "the event loop waited for the held step"
    return _answer(client)


def _ticks(runtime):
    async def during() -> None:
        """Whole ticks, each of which stores a new sample in the archive."""
        for _ in range(TICKS_REQUIRED):
            before = len(runtime.archive.samples(EXPERIMENT))
            await _reading(runtime)
            await runtime.tick()
            assert len(runtime.archive.samples(EXPERIMENT)) > before
        assert runtime.failing == set()

    return during


async def test_ticks_run_while_a_stage_is_frozen(runtime, hold):
    await _running_stage(runtime)
    held = hold(snapshots, "coverage_of")

    body = await _while_held(
        runtime, held, _client("freeze_dataset", stage_id=STAGE), _ticks(runtime)
    )

    assert body["verified"] is True
    assert [s.id for s in runtime.archive.snapshots(EXPERIMENT)] == [body["snapshot_id"]]


async def test_ticks_run_while_the_stage_data_is_inspected(runtime, hold):
    await _running_stage(runtime)
    held = hold(snapshots, "coverage_of")

    body = await _while_held(
        runtime, held, _client("inspect_stage_data", stage_id=STAGE), _ticks(runtime)
    )

    assert body["samples"]["trusted"] > 0


async def test_ticks_run_while_a_report_reads_the_samples(runtime, hold):
    protocol_id = await _running_stage(runtime)
    now = runtime.clock.now()
    shot = snapshots.freeze(runtime.archive, EXPERIMENT, runtime.clock, now - 3, now, 1, 120)
    held = hold(handlers_report, "_samples")
    client = _client(
        "publish_research_report",
        protocol_id=protocol_id,
        treatment_id="high",
        snapshots=[{"snapshot_id": shot.id, "round": 1}],
    )

    body = await _while_held(runtime, held, client, _ticks(runtime))

    assert [a.id for a in runtime.archive.artifacts(TASK)] == [body["artifact_id"]]


async def test_a_watering_ends_on_time_while_a_stage_is_frozen(runtime, device, hold):
    await _running_stage(runtime)
    held = hold(snapshots, "coverage_of")

    async def water() -> None:
        device.commands.clear()
        await runtime.bridge.pump(PUMP_SECONDS)
        written = [
            command["params"]["O4"]["mOnOff"]
            for command in device.commands
            if command["method"] == "setConfigField" and "O4" in command["params"]
        ]
        assert written == [1, 0]
        assert not held.release.is_set()

    await _while_held(runtime, held, _client("freeze_dataset", stage_id=STAGE), water)
