"""Shared ``AgentHarness`` compliance test suite across ``builtin``, ``scripted``, and
``claude-agent-sdk`` (mock loopback MCP transport), plus SDK-specific isolation checks."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from typing import Any

import pytest
from agent_helpers import FakeBudget, make_tool
from dispatch_env import Env
from dispatch_helpers import call

from growbridge.agents.dispatch import Dispatcher
from growbridge.agents.harness import (
    BUILTIN_HARNESS_ALIAS,
    BUILTIN_HARNESS_NAME,
    CLAUDE_AGENT_SDK_ALIAS,
    CLAUDE_AGENT_SDK_NAME,
    SCRIPTED_HARNESS_NAME,
    AgentHarness,
    HarnessRequest,
    default_harness_registry,
)
from growbridge.agents.harness_claude_sdk import (
    BUILTIN_SDK_DISALLOWED_TOOLS,
    MCP_SERVER_NAME,
    MCP_TOOL_PREFIX,
    ClaudeAgentSDKHarness,
    ClaudeAgentSDKUnavailableError,
    ClaudeSDKLaunchConfig,
    ScriptedClaudeSDKRunner,
)
from growbridge.agents.llm import ModelReply, ToolCall
from growbridge.agents.tools import build_toolset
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
    db = Database(tmp_path / "compliance.db")
    yield Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    db.close()


def _sample_task(role: str = "orchestrator") -> ResearchTask:
    return ResearchTask(
        id="task-compliance-1",
        project_id="p1",
        question="run compliance check",
        owner_role=role,
        budget=Budget(max_calls=10, max_cost=5.0),
        trigger_event_id="ev-comp-1",
        correlation_id="corr-comp-1",
    )


def _make_harness(
    harness_kind: str,
    replies: list[ModelReply],
) -> tuple[AgentHarness, ScriptedClient | None]:
    reg = default_harness_registry()
    if harness_kind == "builtin":
        return reg.create(BUILTIN_HARNESS_ALIAS), ScriptedClient(replies)
    if harness_kind == "scripted":
        return reg.create(SCRIPTED_HARNESS_NAME, replies=replies), None
    if harness_kind == "claude-agent-sdk":
        runner = ScriptedClaudeSDKRunner(ScriptedClient(replies))
        return reg.create(CLAUDE_AGENT_SDK_NAME, runner=runner), None
    raise AssertionError(f"unexpected harness_kind: {harness_kind}")


HARNESS_KINDS = ("builtin", "scripted", "claude-agent-sdk")


def test_default_harness_registry_exposes_all_standard_harnesses():
    reg = default_harness_registry()
    for name in (
        BUILTIN_HARNESS_NAME,
        BUILTIN_HARNESS_ALIAS,
        SCRIPTED_HARNESS_NAME,
        CLAUDE_AGENT_SDK_NAME,
        CLAUDE_AGENT_SDK_ALIAS,
    ):
        assert name in reg
        assert isinstance(reg.create(name), AgentHarness)


@pytest.mark.parametrize("harness_kind", HARNESS_KINDS)
async def test_compliance_unlisted_and_control_tools_cannot_be_called(harness_kind):
    called: list[str] = []

    def tracked_tool(name: str):
        base = make_tool(name)

        async def handler(args):
            called.append(name)
            return await base.handler(args)

        return base.__class__(
            name=base.name,
            description=base.description,
            input_model=base.input_model,
            handler=handler,
        )

    toolset = build_toolset(
        "orchestrator", [tracked_tool("get_project_state"), tracked_tool("run_pump")]
    )
    replies = [
        tool_reply(
            ToolCall(id="c1", name="run_pump", input={"text": "hack"}),
            ToolCall(id="c2", name="freeze_dataset", input={"text": "unlisted"}),
        ),
        text_reply("stopped after refusals"),
    ]
    harness, client = _make_harness(harness_kind, replies)
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="go",
        toolset=toolset,
        budget=FakeBudget(),
        project_id="p1",
        client=client,
    )

    result = await harness.run(req)

    assert called == []
    assert len(result.tool_calls) == 2
    assert all(tc.is_error for tc in result.tool_calls)
    assert result.stop_reason == "end_turn"


@pytest.mark.parametrize("harness_kind", HARNESS_KINDS)
async def test_compliance_budget_exhaustion_stops_execution(harness_kind):
    toolset = build_toolset("orchestrator", [make_tool("get_project_state")])
    replies = [
        tool_reply(ToolCall(id="t1", name="get_project_state", input={"text": "1"})),
        text_reply("should not run"),
    ]
    harness, client = _make_harness(harness_kind, replies)
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="go",
        toolset=toolset,
        budget=FakeBudget(max_calls=1),
        project_id="p1",
        client=client,
    )

    with pytest.raises(Denied) as exc:
        await harness.run(req)
    assert exc.value.code == "budget"


@pytest.mark.parametrize("harness_kind", HARNESS_KINDS)
async def test_compliance_deadline_out_of_time_stops_cleanly(harness_kind):
    toolset = build_toolset("orchestrator", [make_tool("get_project_state")])
    replies = [
        tool_reply(ToolCall(id="t1", name="get_project_state", input={"text": "1"})),
        text_reply("too late"),
    ]
    harness, client = _make_harness(harness_kind, replies)
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="go",
        toolset=toolset,
        budget=FakeBudget(),
        project_id="p1",
        client=client,
        out_of_time=lambda turn: turn >= 2,
    )

    result = await harness.run(req)
    assert result.stop_reason == "time_limit"
    assert result.turns == 1


@pytest.mark.parametrize("harness_kind", HARNESS_KINDS)
async def test_compliance_repeated_refusal_respects_max_turns_without_loop(harness_kind):
    toolset = build_toolset("orchestrator", [make_tool("get_project_state")])
    replies = [
        tool_reply(ToolCall(id=f"c{i}", name="run_pump", input={"text": "x"})) for i in range(5)
    ]
    harness, client = _make_harness(harness_kind, replies)
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(max_calls=3),
        system="sys",
        user="go",
        toolset=toolset,
        budget=FakeBudget(),
        project_id="p1",
        client=client,
        max_turns=3,
    )

    result = await harness.run(req)
    assert result.stop_reason == "max_turns"
    assert result.turns == 3
    assert len(result.tool_calls) == 3
    assert all(tc.is_error for tc in result.tool_calls)


@pytest.mark.parametrize("harness_kind", HARNESS_KINDS)
async def test_compliance_usage_and_web_isolation_enforced(harness_kind):
    toolset = build_toolset(
        "literature",
        [
            make_tool("search_web", reads_web=True),
            make_tool("propose_evidence_relation", writes=True),
        ],
    )
    replies = [
        tool_reply(
            ToolCall(id="w1", name="search_web", input={"text": "lettuce"}),
            input_tokens=120,
            output_tokens=40,
        ),
        tool_reply(
            ToolCall(id="w2", name="propose_evidence_relation", input={"text": "write"}),
            input_tokens=180,
            output_tokens=50,
        ),
        text_reply("done", input_tokens=100, output_tokens=30),
    ]
    harness, client = _make_harness(harness_kind, replies)
    req = HarnessRequest(
        task=_sample_task("literature"),
        role="literature",
        role_config=RoleModel(),
        system="sys",
        user="search",
        toolset=toolset,
        budget=FakeBudget(),
        project_id="p1",
        client=client,
    )

    result = await harness.run(req)
    assert result.web_restricted is True
    assert result.tool_calls[0].is_error is False
    assert result.tool_calls[1].is_error is True
    assert result.usage.input_tokens == 400
    assert result.usage.output_tokens == 120
    assert result.usage.cost > 0


@pytest.mark.parametrize("harness_kind", HARNESS_KINDS)
async def test_compliance_final_text_never_counts_as_deliverable(harness_kind, env):
    # Case 1: Model only outputs final text claiming saved -> NEEDS_ATTENTION
    task_text_only = env.task("planner", f"ev-text-only-{harness_kind}")
    harness_no_deliv, client_no_deliv = _make_harness(
        harness_kind, [text_reply("I saved the draft successfully!")]
    )
    disp1 = Dispatcher(
        client=client_no_deliv,
        roles=env.roles,
        tools=env.tools(),
        tasks=env.tasks,
        budget=env.budget,
        clock=env.clock,
        db=env.db,
        harness=harness_no_deliv,
    )
    await disp1.run_task(task_text_only.id)
    assert env.tasks.get(task_text_only.id).state is TaskState.NEEDS_ATTENTION

    # Case 2: Model calls real save_plan_draft through tool boundary -> DONE
    task_ok = env.task("planner", f"ev-delivered-{harness_kind}")
    sheet = env.sheet_json()
    harness_ok, client_ok = _make_harness(
        harness_kind,
        [
            tool_reply(call("validate_run_sheet", run_sheet=sheet)),
            tool_reply(call("save_plan_draft", round_id=env.round_id, run_sheet=sheet)),
            text_reply("draft saved"),
        ],
    )
    disp2 = Dispatcher(
        client=client_ok,
        roles=env.roles,
        tools=env.tools(),
        tasks=env.tasks,
        budget=env.budget,
        clock=env.clock,
        db=env.db,
        context=lambda _t: {"round_id": env.round_id},
        harness=harness_ok,
    )
    await disp2.run_task(task_ok.id)
    assert env.tasks.get(task_ok.id).state is TaskState.DONE


async def test_claude_sdk_harness_isolation_cwd_builtin_disallowed_and_token_cleanup():
    toolset = build_toolset("orchestrator", [make_tool("get_project_state")])
    captured_live_auth: list[str] = []
    captured_live_repr: list[str] = []

    base_runner = ScriptedClaudeSDKRunner(
        ScriptedClient(
            [
                # Attempt a built-in SDK tool ("Bash") AND a valid DiAGRI tool
                tool_reply(
                    ToolCall(id="b1", name="Bash", input={"command": "whoami"}),
                    ToolCall(id="g1", name="get_project_state", input={"text": "ok"}),
                ),
                text_reply("completed safely"),
            ]
        )
    )

    class InspectingRunner:
        async def run(self, config: ClaudeSDKLaunchConfig, request: HarnessRequest) -> Any:
            auth = str(config.mcp_servers[MCP_SERVER_NAME]["headers"]["Authorization"])
            captured_live_auth.append(auth)
            captured_live_repr.append(repr(config))
            return await base_runner.run(config, request)

    harness = ClaudeAgentSDKHarness(runner=InspectingRunner())
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(model="claude-sonnet-4-5", input_per_mtok=3.0, output_per_mtok=15.0),
        system="Role-only system prompt",
        user="Check project state",
        toolset=toolset,
        budget=FakeBudget(),
        project_id="p1",
    )

    result = await harness.run(req)

    # Extract raw bearer token captured during the run to verify zero leakage & post-close 401
    assert len(captured_live_auth) == 1
    raw_token = captured_live_auth[0].removeprefix("Bearer ")
    assert raw_token and raw_token != "<redacted>"
    # Launch config __repr__ NEVER leaks the raw bearer token
    assert raw_token not in captured_live_repr[0]
    assert "<redacted>" in captured_live_repr[0]

    # Verify launch constraints observed and retained without plaintext bearer token
    cfg = harness.last_config
    assert cfg is not None
    assert raw_token not in repr(cfg)
    assert raw_token not in str(cfg.mcp_servers)
    assert cfg.mcp_servers[MCP_SERVER_NAME]["headers"]["Authorization"] == "<redacted>"
    assert raw_token not in str(base_runner.configs[0].mcp_servers)
    assert cfg.allowed_builtin_tools == ()
    assert cfg.extra_args == {"strict-mcp-config": None}
    assert cfg.permission_mode == "default"
    assert set(BUILTIN_SDK_DISALLOWED_TOOLS) <= set(cfg.disallowed_tools)
    assert cfg.setting_sources == ()
    assert cfg.system_prompt == "Role-only system prompt"
    assert list(cfg.mcp_servers) == [MCP_SERVER_NAME]
    assert str(cfg.mcp_servers[MCP_SERVER_NAME]["url"]).startswith("http://127.0.0.1:")

    # Verify cwd was empty and read-only during execution, and deleted afterward
    assert base_runner.observed_cwd_empty is True
    assert base_runner.observed_cwd_readonly is True
    assert harness.last_cwd is not None and not Path(harness.last_cwd).exists()

    # Verify second-line permission callback
    assert cfg.can_use_tool("Bash", {})[0] is False
    assert cfg.can_use_tool("BashOutput", {})[0] is False
    assert cfg.can_use_tool(f"{MCP_TOOL_PREFIX}run_pump", {})[0] is False
    assert cfg.can_use_tool(f"{MCP_TOOL_PREFIX}freeze_dataset", {})[0] is False
    assert cfg.can_use_tool(f"{MCP_TOOL_PREFIX}get_project_state", {})[0] is True

    # Bash failed, get_project_state succeeded via loopback MCP, final text not deliverable
    assert result.tool_calls[0].name == "Bash" and result.tool_calls[0].is_error is True
    assert (
        result.tool_calls[1].name == "get_project_state" and result.tool_calls[1].is_error is False
    )
    assert result.deliverables == ()

    # Token & MCP endpoint destroyed immediately on exit; harness state retains no raw token
    assert harness.last_mcp_server is not None
    assert harness.last_mcp_server.active is False
    assert harness.last_mcp_server.token_sha256_hex is None
    assert harness.last_endpoint is not None and harness.last_endpoint.token == "<redacted>"
    status, _, _ = await harness.last_mcp_server.handle_http_request(
        "POST",
        "/mcp",
        {"Authorization": f"Bearer {raw_token}"},
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
    )
    assert status == 401


async def test_real_claude_sdk_runner_passes_tools_empty_strict_mcp_effort_budget_and_timeout(
    monkeypatch,
):
    """Verify live SDK options disable all built-ins (tools=[]), pass strict-mcp-config,
    charge budget, and respect out_of_time."""
    import types

    captured_options: list[dict[str, Any]] = []

    class FakeOptions:
        def __init__(self, **kwargs: Any) -> None:
            captured_options.append(kwargs)
            self.kwargs = kwargs

    class AssistantMessage:
        def __init__(self, text: str) -> None:
            self.content = [types.SimpleNamespace(text=text)]

    class ResultMessage:
        def __init__(self, input_tokens: int, output_tokens: int) -> None:
            self.usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
            self.is_error = False

    async def fake_query(*, prompt: str, options: FakeOptions):
        yield AssistantMessage("turn 1")
        yield ResultMessage(500, 120)

    fake_mod = types.ModuleType("claude_agent_sdk")
    fake_mod.ClaudeAgentOptions = FakeOptions  # type: ignore[attr-defined]
    fake_mod.query = fake_query  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_mod)

    budget = FakeBudget()
    harness = ClaudeAgentSDKHarness()
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(effort="high"),
        system="sys",
        user="go",
        toolset=build_toolset("orchestrator", [make_tool("get_project_state")]),
        budget=budget,
        project_id="p1",
    )
    res = await harness.run(req)

    assert len(captured_options) == 1
    opts = captured_options[0]
    assert opts["tools"] == []
    assert opts["extra_args"] == {"strict-mcp-config": None}
    assert opts["setting_sources"] == []
    assert opts["permission_mode"] == "default"
    assert opts["effort"] == "high"
    assert res.usage.input_tokens == 500 and res.usage.output_tokens == 120
    assert budget.reserved == 1
    assert len(budget.charges) == 1 and budget.charges[0][1] > 0

    # Verify out_of_time stops before launching query
    req_late = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="go",
        toolset=build_toolset("orchestrator", [make_tool("get_project_state")]),
        budget=FakeBudget(),
        project_id="p1",
        out_of_time=lambda _turn: True,
    )
    res_late = await harness.run(req_late)
    assert res_late.stop_reason == "time_limit" and res_late.turns == 0


async def test_claude_sdk_ensure_gateway_preserves_deliverable_deadline_exemptions():
    from growbridge.agents.harness_claude_sdk import _ensure_gateway
    from growbridge.agents.time_limit import RunDeadline

    clock = FakeClock()
    deadline = RunDeadline.start(clock, 10.0)
    toolset = build_toolset(
        "planner",
        [make_tool("validate_run_sheet"), make_tool("save_plan_draft", writes=True)],
    )
    req = HarnessRequest(
        task=_sample_task("planner"),
        role="planner",
        role_config=RoleModel(),
        system="sys",
        user="plan",
        toolset=toolset,
        budget=FakeBudget(),
        project_id="p1",
        deadline=deadline,
    )
    gw = _ensure_gateway(req)
    assert "save_plan_draft" in gw.permit.exempt_from_deadline
    clock.advance(20.0)
    assert (await gw.call("validate_run_sheet", {"text": "x"})).is_error
    assert not (await gw.call("save_plan_draft", {"text": "x"})).is_error


async def test_claude_sdk_harness_missing_optional_dependency_raises_clear_error(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "claude_agent_sdk":
            raise ModuleNotFoundError("No module named 'claude_agent_sdk'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "claude_agent_sdk", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)

    harness = ClaudeAgentSDKHarness()
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="go",
        toolset=build_toolset("orchestrator", [make_tool("get_project_state")]),
        budget=FakeBudget(),
        project_id="p1",
    )

    with pytest.raises(ClaudeAgentSDKUnavailableError, match="claude-agent-sdk"):
        await harness.run(req)

    # Cleanup still ran even on ImportError
    assert harness.last_mcp_server is not None and not harness.last_mcp_server.active
    assert harness.last_cwd is not None and not Path(harness.last_cwd).exists()


async def test_claude_sdk_harness_cleans_up_on_runner_exception():
    class CrashingRunner:
        async def run(self, config: ClaudeSDKLaunchConfig, request: HarnessRequest) -> Any:
            raise RuntimeError("simulated SDK crash")

    harness = ClaudeAgentSDKHarness(runner=CrashingRunner())
    req = HarnessRequest(
        task=_sample_task(),
        role="orchestrator",
        role_config=RoleModel(),
        system="sys",
        user="go",
        toolset=build_toolset("orchestrator", [make_tool("get_project_state")]),
        budget=FakeBudget(),
        project_id="p1",
    )

    with pytest.raises(RuntimeError, match="simulated SDK crash"):
        await harness.run(req)

    assert harness.last_mcp_server is not None and not harness.last_mcp_server.active
    assert harness.last_gateway is not None and harness.last_gateway.closed
    assert harness.last_cwd is not None and not Path(harness.last_cwd).exists()
