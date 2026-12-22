"""The runtime's tick keeps running while a snapshot is verified, whether a model role asked for
it or the compute service's input guard did: protection never waits for a hash."""

import asyncio
import threading

import pytest
import pytest_asyncio

from growbridge.agents.llm import ToolCall
from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import Budget, ResearchTask
from growbridge.compute.backend import JobTemplate
from growbridge.ports import Actor
from growbridge.runtime import build_runtime
from growbridge.runtime_compute import install_input_guard
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.compute import FakeBackend
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol, treated_run_sheet
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

TICKS_REQUIRED = 3
STUCK_SECONDS = 5.0  # a verification that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0
TASK = "task-hash"
TEMPLATE = JobTemplate(
    id="segment",
    version=1,
    script="segment.sh",
    parameters={},
    max_cpu_hours=1.0,
    max_storage_gb=1.0,
)


class SlowVerify:
    """``snapshots.verify`` that waits, on whatever thread calls it, until it is released."""

    def __init__(self, real):
        self.real = real
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = False

    def __call__(self, archive, snapshot_id):
        self.entered.set()
        self.released_in_time = self.release.wait(STUCK_SECONDS)
        return self.real(archive, snapshot_id)


@pytest.fixture
def slow(monkeypatch):
    verify = SlowVerify(snapshots.verify)
    monkeypatch.setattr(snapshots, "verify", verify)
    yield verify
    verify.release.set()


@pytest_asyncio.fixture
async def runtime(settings):
    instance = build_runtime(
        settings.model_copy(update={"auto_research": True}),
        lambda _: SimulatedTransport(),
        FakeClock(),
        compute_backend=FakeBackend(),
        compute_templates=[TEMPLATE],
        compute_members={"researcher": "csc_robot"},
    )
    await instance.start()
    yield instance
    await instance.stop()


def _snapshot_and_task(runtime) -> tuple[str, str]:
    """A frozen snapshot and a researcher task of the project that owns it; returns the
    snapshot's id and the protocol's."""
    flow = runtime.workflow
    operator = Actor(kind="operator", id="op-1", reauth_at=runtime.clock.now())
    project = flow.create_project("light series", operator)
    protocol = make_protocol(project_id=project)
    flow.save_protocol(protocol, operator)
    round_id = flow.create_round(project, protocol.id, operator)
    runtime.budget.set(project, Budget(max_calls=20, max_cost=50.0))
    sheet = treated_run_sheet(project_id=project, protocol_id=protocol.id)
    flow.submit_run_sheet(round_id, sheet, operator)  # gives the experiment its project
    shot = snapshots.freeze(
        runtime.archive, sheet.experiment_id, runtime.clock, START, START + 10, 1, 120
    )
    runtime.tasks.create(
        ResearchTask(
            id=TASK,
            project_id=project,
            question="report the canopy data",
            owner_role="researcher",
            budget=Budget(max_calls=10, max_cost=5.0),
            trigger_event_id="ev-hash",
            correlation_id="corr-1",
        )
    )
    return shot.id, protocol.id


async def _ticks_while_verifying(runtime, slow, operation):
    """Run ``operation``; the verification is released only after a few whole ticks."""
    running = asyncio.create_task(operation)
    try:
        while not slow.entered.is_set() and not running.done():
            await asyncio.sleep(0.001)
        for _ in range(TICKS_REQUIRED):
            await asyncio.wait_for(runtime.tick(), TEST_SECONDS)
    finally:
        slow.release.set()
    result = await asyncio.wait_for(running, TEST_SECONDS)
    assert slow.entered.is_set(), "nothing was verified"
    assert slow.released_in_time, "the tick waited for the verification"
    return result


async def test_ticks_run_while_a_report_verifies_its_snapshot(runtime, slow):
    snapshot_id, protocol_id = _snapshot_and_task(runtime)
    request = ToolCall(
        id="c1",
        name="publish_research_report",
        input={
            "task_id": TASK,
            "protocol_id": protocol_id,
            "treatment_id": "high",
            "snapshots": [{"snapshot_id": snapshot_id, "round": 1}],
        },
    )
    client = ScriptedClient([tool_reply(request), text_reply("done")])

    finished = await _ticks_while_verifying(runtime, slow, runtime.run_agents(client))

    assert finished == 1
    assert len(runtime.archive.artifacts(TASK)) == 1


async def test_ticks_run_while_the_compute_guard_verifies_an_input(runtime, slow):
    snapshot_id, _ = _snapshot_and_task(runtime)
    install_input_guard(runtime)
    runtime.compute.set_task_budget(TASK, 100.0, 100.0)
    runtime.compute.record_balance(500.0, "alice")
    inputs = {"data": f"{snapshot_id}/samples.jsonl"}

    attempt = await _ticks_while_verifying(
        runtime,
        slow,
        runtime.compute.submit_compute_job(TASK, "researcher", "segment", {}, inputs),
    )

    assert attempt.task_state.value == "remote_queued"
