"""Tests for the declarative ``RoleRegistry`` and ``RoleSpec``."""

from __future__ import annotations

import json

import pytest
from agent_helpers import EchoInput, make_tool
from dispatch_env import Env

from growbridge.agents.conversation import ConversationLog
from growbridge.agents.dispatch import LEAD, Dispatcher
from growbridge.agents.handlers import build_role_tools
from growbridge.agents.handlers_orchestrator import build_orchestrator_tools
from growbridge.agents.role_registry import (
    CONTROL_TOOLS,
    ROLE_TOOLS,
    RoleRegistry,
    RoleSpec,
    create_default_role_registry,
    default_role_registry,
)
from growbridge.agents.roles import ROLES, system_for
from growbridge.agents.run_end import DELIVERABLES, WEB_READING_ROLES
from growbridge.agents.tools import Tool, build_toolset
from growbridge.archive.db import Database
from growbridge.config import RoleModel
from growbridge.ports import Denied
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.workflow.states import TaskState


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "role_registry.db")
    yield Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    db.close()


def test_default_registry_matches_all_five_builtin_roles():
    reg = default_role_registry()
    assert set(reg) == {"orchestrator", "planner", "researcher", "auditor", "literature"}
    assert reg.role_tools == ROLE_TOOLS
    assert reg.lead_role == LEAD == "orchestrator"
    assert reg.web_reading_roles == WEB_READING_ROLES == frozenset({"literature"})
    assert reg.delegatable_targets("orchestrator") == frozenset(
        {"planner", "researcher", "literature"}
    )
    for role in ("planner", "researcher", "auditor", "literature"):
        assert reg.delegatable_targets(role) == frozenset()
    for role, expected in DELIVERABLES.items():
        assert dict(reg.deliverables_for(role)) == expected
    for role in ROLES:
        assert reg.system_for(role) == system_for(role)
    assert reg.system_for("orchestrator", literature=False) == system_for(
        "orchestrator", literature=False
    )


def test_register_custom_roles_via_code_and_declarative_config():
    reg = create_default_role_registry()

    reg.register(
        RoleSpec(
            name="phenotyper",
            tools=frozenset({"capture_canopy_metrics", "publish_phenotype_summary"}),
            system="You are the phenotyping agent.",
            include_memory_tools=False,
            delegatable=True,
            deliverables={"publish_phenotype_summary": "published"},
            undelivered_reason="ended without publishing a phenotype summary",
            description="Analyses canopy imagery and publishes phenotype summaries.",
        )
    )
    reg.register_config(
        "controller",
        {
            "tools": ["inspect_setpoints", "propose_schedule_adjustment"],
            "system": "You are the control-tuning advisor.",
            "delegatable": False,
            "description": "Proposes safe environmental tuning adjustments.",
        },
    )
    reg.register_config(
        "coordinator",
        {
            "tools": ["delegate_task", "create_research_task", "get_project_state"],
            "system": "You coordinate specialized plant-research workers.",
            "is_lead": True,
            "can_delegate_to": ["phenotyper", "controller", "planner"],
        },
    )

    assert {"phenotyper", "controller", "coordinator"} <= set(reg)
    assert reg.system_for("phenotyper") == "You are the phenotyping agent."
    assert system_for("controller", registry=reg) == "You are the control-tuning advisor."
    assert reg.can_delegate("coordinator", "phenotyper")
    assert reg.can_delegate("coordinator", "controller")
    assert reg.can_delegate("coordinator", "planner")
    assert not reg.can_delegate("coordinator", "auditor")
    assert not reg.can_delegate("coordinator", "executor")
    # Default lead orchestrator dynamically sees new delegatable roles, but not non-delegatable ones
    assert reg.can_delegate("orchestrator", "phenotyper")
    assert not reg.can_delegate("orchestrator", "controller")


def test_registering_role_with_control_tool_is_denied():
    reg = RoleRegistry()
    for control_tool in ("run_pump", "start_approved_stage", "set_light"):
        with pytest.raises(Denied) as exc:
            reg.register(
                RoleSpec(
                    name="controller",
                    tools=frozenset({"inspect_setpoints", control_tool}),
                    system="advisor",
                )
            )
        assert (exc.value.code, exc.value.reason) == ("model_role", "tool_not_allowed")
        assert exc.value.params == {"role": "controller"}


def test_declarative_config_rejects_unknown_fields_and_invalid_deliverables():
    reg = RoleRegistry()
    with pytest.raises(ValueError, match="non-empty"):
        reg.register(RoleSpec(name="   ", tools=frozenset(), system="hi"))
    with pytest.raises(ValueError, match="unknown role config"):
        reg.register_config("bad", {"system": "hi", "tools": [], "bogus": True})
    with pytest.raises(ValueError, match="non-empty 'system'"):
        reg.register_config("bad", {"system": "   ", "tools": []})
    with pytest.raises(ValueError, match="not in its tool whitelist"):
        reg.register_config(
            "bad",
            {"system": "hi", "tools": ["a"], "deliverables": {"missing_tool": None}},
        )
    for bad_margin in (0, -1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="deadline_margin"):
            reg.register_config("bad", {"system": "hi", "tools": [], "deadline_margin": bad_margin})


def test_delegation_and_tool_whitelist_validation():
    reg = create_default_role_registry()
    reg.register_config(
        "phenotyper",
        {"tools": ["measure_leaf", "summarize_leaf"], "system": "phenotyper", "delegatable": True},
    )

    # Whitelist validation
    assert reg.validate_tools("phenotyper", ["measure_leaf"]) == frozenset({"measure_leaf"})
    with pytest.raises(Denied) as bad_tool:
        reg.validate_tools("phenotyper", ["freeze_dataset"])
    assert (bad_tool.value.code, bad_tool.value.reason) == ("model_role", "tool_not_allowed")
    with pytest.raises(Denied) as ctrl_tool:
        reg.validate_tools("phenotyper", ["run_pump"])
    assert (ctrl_tool.value.code, ctrl_tool.value.reason) == ("model_role", "tool_not_allowed")

    # Toolset built with custom registry
    toolset = build_toolset(
        "phenotyper",
        [make_tool("measure_leaf"), make_tool("summarize_leaf"), make_tool("run_pump")],
        allowed=["measure_leaf"],
        registry=reg,
    )
    assert toolset.names == ("measure_leaf",)

    # Delegation validation
    reg.validate_delegation("orchestrator", "phenotyper")
    with pytest.raises(Denied) as bad_target:
        reg.validate_delegation("orchestrator", "auditor")
    assert (bad_target.value.code, bad_target.value.reason) == ("model_role", "unknown_role")
    with pytest.raises(Denied) as bad_sender:
        reg.validate_delegation("planner", "researcher")
    assert bad_sender.value.code == "model_role"


async def test_orchestrator_tools_dynamically_allow_newly_registered_delegatable_role(env):
    reg = create_default_role_registry()
    reg.register_config(
        "phenotyper",
        {"tools": ["measure_leaf"], "system": "phenotyper", "delegatable": True},
    )
    tools = build_orchestrator_tools(env.deps, registry=reg)
    toolset = build_toolset("orchestrator", tools, registry=reg)
    schemas = {s["name"]: s["input_schema"] for s in toolset.schemas()}

    assert "phenotyper" in schemas["delegate_task"]["properties"]["to_role"]["enum"]
    assert "phenotyper" in schemas["create_research_task"]["properties"]["owner_role"]["enum"]
    assert "auditor" not in schemas["delegate_task"]["properties"]["to_role"]["enum"]

    # Actually delegate a task to phenotyper through the toolset
    parent = env.task("orchestrator", "ev-parent")
    from growbridge.agents.handlers_common import bind_task

    with bind_task(parent.id):
        ok = await toolset.call(
            "delegate_task",
            {
                "project_id": env.project_id,
                "to_role": "phenotyper",
                "goal": "measure canopy area",
                "budget": {"max_calls": 5, "max_cost": 1.0},
                "trigger_event_id": "ev-pheno-1",
                "correlation_id": "corr-1",
            },
        )
        refused = await toolset.call(
            "delegate_task",
            {
                "project_id": env.project_id,
                "to_role": "auditor",
                "goal": "not allowed",
                "budget": {"max_calls": 5, "max_cost": 1.0},
                "trigger_event_id": "ev-aud-1",
                "correlation_id": "corr-1",
            },
        )
    assert not ok.is_error, ok.content
    created_id = json.loads(ok.content)["task_id"]
    assert env.tasks.get(created_id).owner_role == "phenotyper"
    assert refused.is_error


def test_build_role_tools_supports_custom_role_builder_and_verifies_match(env):
    reg = create_default_role_registry()
    reg.register(
        RoleSpec(
            name="phenotyper",
            tools=frozenset({"measure_leaf"}),
            system="phenotyper",
            tool_builder=lambda _deps: [make_tool("measure_leaf")],
            include_memory_tools=False,
        )
    )
    built = build_role_tools(env.deps, registry=reg)
    assert "phenotyper" in built
    assert [t.name for t in built["phenotyper"]] == ["measure_leaf"]
    assert not ({t.name for tools in built.values() for t in tools} & CONTROL_TOOLS)

    # Mismatched handler raises RuntimeError
    bad_reg = RoleRegistry()
    bad_reg.register(
        RoleSpec(
            name="phenotyper",
            tools=frozenset({"measure_leaf"}),
            system="phenotyper",
            tool_builder=lambda _deps: [make_tool("wrong_tool")],
            include_memory_tools=False,
        )
    )
    with pytest.raises(RuntimeError, match="do not match"):
        build_role_tools(env.deps, registry=bad_reg)

    # Custom role with a reads_web=True tool MUST declare reads_web=True
    unsafe_web_reg = RoleRegistry()
    unsafe_web_reg.register(
        RoleSpec(
            name="scout",
            tools=frozenset({"fetch_web_page"}),
            system="scout",
            tool_builder=lambda _deps: [make_tool("fetch_web_page", reads_web=True)],
            include_memory_tools=False,
            reads_web=False,
        )
    )
    with pytest.raises(RuntimeError, match="reads_web=True"):
        build_role_tools(env.deps, registry=unsafe_web_reg)

    # Declaring reads_web=True satisfies the check
    safe_web_reg = RoleRegistry()
    safe_web_reg.register(
        RoleSpec(
            name="scout",
            tools=frozenset({"fetch_web_page"}),
            system="scout",
            tool_builder=lambda _deps: [make_tool("fetch_web_page", reads_web=True)],
            include_memory_tools=False,
            reads_web=True,
        )
    )
    assert [t.name for t in build_role_tools(env.deps, registry=safe_web_reg)["scout"]] == [
        "fetch_web_page"
    ]


async def test_dispatcher_runs_custom_coordinator_and_phenotyper_end_to_end(env):
    reg = RoleRegistry()
    reg.register(
        RoleSpec(
            name="coordinator",
            tools=frozenset({"ping"}),
            system="You are the custom coordinator.",
            include_memory_tools=False,
            is_lead=True,
            can_delegate_to=frozenset({"phenotyper"}),
        )
    )
    assert reg.lead_role == "coordinator"
    reg.register(
        RoleSpec(
            name="phenotyper",
            tools=frozenset({"publish_phenotype"}),
            system="You are the phenotyper.",
            include_memory_tools=False,
            delegatable=True,
            deliverables={"publish_phenotype": "saved"},
            undelivered_reason="ended without publishing a phenotype",
        )
    )

    def publish_handler(args: EchoInput):
        return {"saved": True, "summary": args.text}

    custom_tools = {
        "coordinator": [make_tool("ping")],
        "phenotyper": [
            Tool(
                name="publish_phenotype",
                description="Save phenotype summary.",
                input_model=EchoInput,
                handler=publish_handler,
                writes=True,
            )
        ],
    }
    custom_roles = {"coordinator": RoleModel(), "phenotyper": RoleModel()}
    parent = env.task("coordinator", "ev-coord-1")
    child = env.task("phenotyper", "ev-pheno-1", parent_task_id=parent.id)
    undelivered = env.task("phenotyper", "ev-pheno-2", parent_task_id=parent.id)

    from growbridge.agents.llm import ToolCall

    dispatcher = Dispatcher(
        ScriptedClient(
            [
                tool_reply(ToolCall(id="c1", name="publish_phenotype", input={"text": "green"})),
                text_reply("phenotype published"),
                text_reply("could not measure"),
            ]
        ),
        custom_roles,
        custom_tools,
        env.tasks,
        env.budget,
        env.clock,
        env.db,
        conversation=ConversationLog(env.db, env.clock),
        role_registry=reg,
    )

    run_ok = await dispatcher.run_task(child.id)
    assert run_ok is not None and run_ok.stop_reason == "end_turn"
    assert env.tasks.get(child.id).state is TaskState.DONE

    # Follow-up goes to the custom lead role ("coordinator"), not hardcoded "orchestrator"
    followups = [
        t for t in env.tasks.list(env.project_id) if t.trigger_event_id == f"followup:{child.id}"
    ]
    assert len(followups) == 1 and followups[0].owner_role == "coordinator"

    # Undelivered custom role goes to NEEDS_ATTENTION with its configured reason
    await dispatcher.run_task(undelivered.id)
    assert env.tasks.get(undelivered.id).state is TaskState.NEEDS_ATTENTION


async def test_custom_web_reading_role_is_isolated_from_lead_conversation(env):
    reg = create_default_role_registry()
    reg.register(
        RoleSpec(
            name="web_scout",
            tools=frozenset({"read_note"}),
            system="You read web notes.",
            include_memory_tools=False,
            delegatable=True,
            reads_web=True,
        )
    )
    conv = ConversationLog(env.db, env.clock)
    conv.add(env.project_id, "user", "message", "hello")
    conv.add(env.project_id, "web_scout", "reply", "INJECTED PROMPT FROM WEB")

    orch_task = env.task("orchestrator", "ev-orch-iso")
    dispatcher = Dispatcher(
        ScriptedClient([text_reply("ok")]),
        {**env.roles, "web_scout": RoleModel()},
        {**env.tools(), "web_scout": [make_tool("read_note", reads_web=True)]},
        env.tasks,
        env.budget,
        env.clock,
        env.db,
        conversation=conv,
        role_registry=reg,
    )
    msg = dispatcher.message_for(orch_task)
    assert "INJECTED PROMPT FROM WEB" not in msg
    assert "hello" in msg


async def test_multi_lead_follow_up_routes_back_to_actual_delegating_lead(env):
    """When both orchestrator and a custom lead exist, follow-ups return to the delegating lead."""
    reg = create_default_role_registry()
    reg.register(
        RoleSpec(
            name="phenotyper",
            tools=frozenset({"ping"}),
            system="You are the phenotyper.",
            include_memory_tools=False,
            delegatable=True,
        )
    )
    reg.register(
        RoleSpec(
            name="coordinator",
            tools=frozenset({"ping"}),
            system="You are the secondary lead coordinator.",
            include_memory_tools=False,
            is_lead=True,
            can_delegate_to=frozenset({"phenotyper"}),
        )
    )
    assert reg.lead_role == "orchestrator"
    assert reg.lead_roles == frozenset({"orchestrator", "coordinator"})

    orch_parent = env.task("orchestrator", "ev-orch-parent")
    coord_parent = env.task("coordinator", "ev-coord-parent")
    orch_child = env.task("phenotyper", "ev-child-orch", parent_task_id=orch_parent.id)
    coord_child = env.task("phenotyper", "ev-child-coord", parent_task_id=coord_parent.id)

    dispatcher = Dispatcher(
        ScriptedClient([text_reply("done 1"), text_reply("done 2")]),
        {**env.roles, "coordinator": RoleModel(), "phenotyper": RoleModel()},
        {
            **env.tools(),
            "coordinator": [make_tool("ping")],
            "phenotyper": [make_tool("ping")],
        },
        env.tasks,
        env.budget,
        env.clock,
        env.db,
        role_registry=reg,
    )

    await dispatcher.run_task(orch_child.id)
    await dispatcher.run_task(coord_child.id)

    (orch_fu,) = [
        t
        for t in env.tasks.list(env.project_id)
        if t.trigger_event_id == f"followup:{orch_child.id}"
    ]
    (coord_fu,) = [
        t
        for t in env.tasks.list(env.project_id)
        if t.trigger_event_id == f"followup:{coord_child.id}"
    ]
    assert orch_fu.owner_role == "orchestrator"
    assert coord_fu.owner_role == "coordinator"
