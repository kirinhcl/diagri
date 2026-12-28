"""Tests for ``AgentHarness``, ``BuiltinToolLoopHarness``, ``HarnessRegistry``, and injection."""

from __future__ import annotations

import pytest
from agent_helpers import FakeBudget, make_tool
from dispatch_env import Env
from dispatch_helpers import call

from growbridge.agents.dispatch import Dispatcher, TraceSettings
from growbridge.agents.harness import (
    BUILTIN_HARNESS_NAME,
    AgentHarness,
    BuiltinToolLoopHarness,
    HarnessRegistry,
    HarnessRequest,
    HarnessResult,
    HarnessTraceEvent,
    create_default_harness_registry,
    default_harness,
    default_harness_registry,
)
from growbridge.agents.llm import ToolCall
from growbridge.agents.loop import RunUsage, ToolRecord
from growbridge.agents.replay import EXIT_SAME, ReplayClock, replay_trace
from growbridge.agents.tools import build_toolset
from growbridge.agents.trace import read_trace
from growbridge.archive.db import Database
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import RoleModel
from growbridge.ports import Denied
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.workflow.states import TaskState


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "harness.db")
    yield Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    db.close()


def _sample_task(role: str = "orchestrator") -> ResearchTask:
    return ResearchTask(
        id="task_1",
        project_id="p1",
        question="check status",
        owner_role=role,
        budget=Budget(max_calls=10, max_cost=5.0),
        trigger_event_id="ev-1",
        correlation_id="corr-1",
    )


def test_harness_registry_defaults_and_extensibility():
    reg = default_harness_registry()
    assert BUILTIN_HARNESS_NAME in reg
    builtin = default_harness()
    assert isinstance(builtin, BuiltinToolLoopHarness)
    assert isinstance(builtin, AgentHarness)

    class StubExternalHarness:
        name = "claude_agent_sdk"

        async def run(self, request: HarnessRequest) -> HarnessResult:
            return HarnessResult(stop_reason="end_turn", text=f"handled:{request.role}")

    custom: HarnessRegistry = create_default_harness_registry()
    custom.register("claude_agent_sdk", StubExternalHarness)
    assert "claude_agent_sdk" in custom
    assert set(custom.names()) == {BUILTIN_HARNESS_NAME, "claude_agent_sdk"}
    created = custom.create("claude_agent_sdk")
    assert isinstance(created, AgentHarness)
    assert created.name == "claude_agent_sdk"

    with pytest.raises(ValueError, match="already registered"):
        custom.register("claude_agent_sdk", StubExternalHarness)
    with pytest.raises(KeyError, match="unknown agent harness"):
        custom.create("does_not_exist")


async def test_builtin_tool_loop_harness_runs_loop_and_records_trace_and_usage():
    client = ScriptedClient(
        [
            tool_reply(
                ToolCall(id="t1", name="get_project_state", input={"text": "ok"}),
                input_tokens=100,
                output_tokens=25,
            ),
            text_reply("finished", input_tokens=150, output_tokens=30),
        ]
    )
    toolset = build_toolset("orchestrator", [make_tool("get_project_state")])
    budget = FakeBudget()
    request = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="user prompt",
        toolset=toolset,
        budget=budget,
        project_id="p1",
        client=client,
        context={"round": 1},
    )

    result = await BuiltinToolLoopHarness().run(request)

    assert result.stop_reason == "end_turn"
    assert result.text == "finished"
    assert result.turns == 2
    assert (result.usage.input_tokens, result.usage.output_tokens) == (250, 55)
    assert result.usage.cost > 0
    assert result.metadata == {"harness": BUILTIN_HARNESS_NAME}
    assert [e.kind for e in result.trace] == ["model", "tool", "model"]
    assert result.trace[1].detail == {"name": "get_project_state", "is_error": False}
    assert result.to_agent_run().text == "finished"
    assert budget.reserved == 2


async def test_builtin_harness_enforces_budget_and_web_isolation():
    # Budget exhaustion propagates Denied("budget")
    toolset = build_toolset("orchestrator", [make_tool("get_project_state")])
    req_budget = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="go",
        toolset=toolset,
        budget=FakeBudget(max_calls=1),
        project_id="p1",
        client=ScriptedClient(
            [
                tool_reply(ToolCall(id="t1", name="get_project_state", input={"text": "x"})),
                text_reply("no"),
            ]
        ),
    )
    with pytest.raises(Denied) as exc:
        await BuiltinToolLoopHarness().run(req_budget)
    assert exc.value.code == "budget"

    # Web read removes write tools for subsequent turns
    lit_tools = build_toolset(
        "literature",
        [make_tool("search_web", reads_web=True), make_tool("query_evidence", writes=True)],
    )
    lit_client = ScriptedClient(
        [
            tool_reply(ToolCall(id="w1", name="search_web", input={"text": "q"})),
            tool_reply(ToolCall(id="w2", name="query_evidence", input={"text": "q"})),
            text_reply("done"),
        ]
    )
    req_web = HarnessRequest(
        task=_sample_task("literature"),
        role="literature",
        role_config=RoleModel(),
        system="sys",
        user="search",
        toolset=lit_tools,
        budget=FakeBudget(),
        project_id="p1",
        client=lit_client,
    )
    result = await BuiltinToolLoopHarness().run(req_web)
    assert result.web_restricted is True
    assert result.tool_calls[1].is_error is True


async def test_dispatcher_accepts_injected_mock_harness_without_model_client(env, tmp_path):
    captured: list[HarnessRequest] = []

    class MockHarness:
        name = "mock_external"

        async def run(self, request: HarnessRequest) -> HarnessResult:
            captured.append(request)
            # Mock harness can directly invoke tools through the dispatcher's bound toolset
            outcome = await request.toolset.call(
                "validate_run_sheet", {"run_sheet": env.sheet_json()}
            )
            assert not outcome.is_error, outcome.content
            return HarnessResult(
                stop_reason="end_turn",
                text="saved by external harness",
                turns=1,
                usage=RunUsage(input_tokens=42, output_tokens=18, cost=0.01),
                tool_calls=(ToolRecord(name="validate_run_sheet", is_error=False),),
                deliverables=("save_plan_draft",),
                artifacts=("draft-1",),
                trace=(HarnessTraceEvent(kind="status", turn=1, detail={"ok": True}),),
                metadata={"harness": self.name},
            )

    parent = env.task("orchestrator", "ev-parent")
    task = env.task("planner", "ev-mock-plan", parent_task_id=parent.id)
    trace_settings = TraceSettings(root=tmp_path / "traces", data_dir=tmp_path / "data")
    dispatcher = Dispatcher(
        client=None,  # type: ignore[arg-type]
        roles=env.roles,
        tools=env.tools(),
        tasks=env.tasks,
        budget=env.budget,
        clock=env.clock,
        db=env.db,
        context=lambda _task: {"round_id": env.round_id},
        trace=trace_settings,
        archive=env.archive,
        harness=MockHarness(),
    )

    run = await dispatcher.run_task(task.id)

    assert len(captured) == 1
    req = captured[0]
    assert req.task.id == task.id
    assert req.role == "planner"
    assert req.context == {"round_id": env.round_id}
    assert req.project_id == env.project_id
    assert "save_plan_draft" in req.toolset.names

    assert run is not None
    assert run.text == "saved by external harness"
    assert (run.input_tokens, run.output_tokens, run.cost) == (42, 18, 0.01)
    assert env.tasks.get(task.id).state is TaskState.DONE

    # Follow-up task created for orchestrator
    followups = [
        t for t in env.tasks.list(env.project_id) if t.trigger_event_id == f"followup:{task.id}"
    ]
    assert len(followups) == 1 and followups[0].owner_role == "orchestrator"

    # Trace recorded the end line cleanly
    (trace_path,) = sorted((tmp_path / "traces").rglob("*.jsonl"))
    trace = read_trace(trace_path)
    assert trace.end is not None and trace.end["code"] == "run_finished"
    assert trace.end["input_tokens"] == 42


async def test_mock_harness_without_deliverable_marks_planner_undelivered(env):
    class SilentHarness:
        name = "silent_mock"

        async def run(self, request: HarnessRequest) -> HarnessResult:
            return HarnessResult(stop_reason="end_turn", text="I need more details", turns=1)

    task = env.task("planner", "ev-silent")
    dispatcher = Dispatcher(
        client=None,  # type: ignore[arg-type]
        roles=env.roles,
        tools=env.tools(),
        tasks=env.tasks,
        budget=env.budget,
        clock=env.clock,
        db=env.db,
        harness=SilentHarness(),
    )

    await dispatcher.run_task(task.id)

    assert env.tasks.get(task.id).state is TaskState.NEEDS_ATTENTION


async def test_trace_and_replay_regression_through_builtin_harness(env, tmp_path):
    """End-to-end trace + replay stays identical through ``BuiltinToolLoopHarness``."""
    task = env.task("planner", "ev-replay-1")
    sheet = env.sheet_json()
    client = ScriptedClient(
        [
            tool_reply(call("validate_run_sheet", run_sheet=sheet)),
            tool_reply(call("save_plan_draft", round_id=env.round_id, run_sheet=sheet)),
            text_reply("draft saved"),
        ]
    )
    trace_settings = TraceSettings(root=tmp_path / "traces", data_dir=tmp_path / "data")
    traced = Dispatcher(
        client,
        env.roles,
        env.tools(),
        env.tasks,
        env.budget,
        env.clock,
        env.db,
        context=lambda _task: {"round_id": env.round_id},
        trace=trace_settings,
        archive=env.archive,
    )
    await traced.run_task(task.id)
    (trace_path,) = sorted((tmp_path / "traces").rglob("*.jsonl"))
    trace = read_trace(trace_path)

    replay_db = Database(tmp_path / "replay.db")
    try:
        replay_clock = ReplayClock(env.clock.now())
        replay_env = Env(
            replay_db,
            replay_clock,
            FakeControl(replay_clock),
            tmp_path / "work_replay",
            tmp_path / "archive_replay",
        )
        replay_env.task("planner", "ev-replay-1")

        def make(replay_client, replay_budget, roles):
            return Dispatcher(
                replay_client,
                roles,
                replay_env.tools(),
                replay_env.tasks,
                replay_budget,
                replay_clock,
                replay_db,
                context=lambda _task: {"round_id": replay_env.round_id},
                archive=replay_env.archive,
            )

        report = await replay_trace(trace, make, replay_clock)
        assert report.exit_code == EXIT_SAME
        assert [s.name for s in report.steps] == ["validate_run_sheet", "save_plan_draft"]
        assert all(s.same for s in report.steps)
    finally:
        replay_db.close()
