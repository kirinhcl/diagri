"""End-to-end dual-user concurrent autonomous research & multi-harness integration tests.

Validates the full Wave 3B stack combining:
- 6 ``SimulatedChamberDriver`` instances + real ``AC5ChamberDriver`` hardware guard;
- ``AgentAuthorityService`` + ``ModelActionLedger`` (write-ahead intent, undo, takeover,
  treatment-factor protocol deviation, 8-item unreviewed out-of-scope cap);
- ``SharedImagerPool`` (RGB & multispectral phenotyping captures);
- ``ToolGateway`` (in-process + single-run ``127.0.0.1`` loopback MCP) + ``research-8`` team spec;
- ``AgentScheduler`` (per-project isolated lanes, per-user DRR fairness, reserved chat slots);
- ``BuiltinToolLoopHarness`` vs. ``ClaudeAgentSDKHarness`` (over real loopback MCP ``ToolGateway``).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from e2e_support import STAGE

from growbridge.agents.dispatch import Dispatcher
from growbridge.agents.handlers import Deps, build_role_tools
from growbridge.agents.harness import BuiltinToolLoopHarness
from growbridge.agents.harness_claude_sdk import (
    ClaudeAgentSDKHarness,
    ScriptedClaudeSDKRunner,
)
from growbridge.agents.llm import ModelReply, ToolCall
from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.agents.scheduler import AgentScheduler, SchedulerConfig
from growbridge.agents.team_specs import load_team_spec
from growbridge.agents.tool_gateway import GatewayAuditEntry
from growbridge.archive.db import Database
from growbridge.archive.models import AuthorityLevel, Budget, ResearchTask
from growbridge.archive.store import Archive
from growbridge.config import RoleModel, Settings
from growbridge.control.ac5_driver import AC5ChamberDriver
from growbridge.control.agent_authority import (
    AgentAuthorityService,
    ChamberAssignment,
    ChamberDelegation,
    VariableSoftBound,
)
from growbridge.control.ledger import Ledger as ControlLedger
from growbridge.ports import Actor
from growbridge.runtime_agents import run_agents
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.sim.phenotyping import SharedImagerPool, default_shared_imagers
from growbridge.workflow.model_actions import ModelActionLedger
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import TaskState
from growbridge.workflow.tasks import TaskBoard

USER_A_CHAMBERS = ("SIM-01", "SIM-02")
USER_B_CHAMBERS = ("SIM-03", "SIM-04", "SIM-05", "SIM-06")
ALL_CHAMBERS = (*USER_A_CHAMBERS, *USER_B_CHAMBERS)


def _call(name: str, call_id: str = "c1", **fields) -> ToolCall:
    return ToolCall(id=call_id, name=name, input=fields)


class RoutedScriptedClient:
    """Thread/coroutine-safe scripted model client routing replies by ``task_id`` in the prompt."""

    def __init__(self, scripts_by_task: dict[str, list[ModelReply]], *, barrier_tasks: int = 0):
        self._scripts = {tid: list(replies) for tid, replies in scripts_by_task.items()}
        self._barrier_tasks = barrier_tasks
        self._entered: set[str] = set()
        self._barrier = asyncio.Event()
        self.requests_by_task: dict[str, list[dict]] = {}

    async def create(self, **request) -> ModelReply:
        first_msg = request["messages"][0]["content"]
        json_part = first_msg.split("\n", 1)[1]
        task_id = json.loads(json_part)["task_id"]
        self.requests_by_task.setdefault(task_id, []).append(request)

        if self._barrier_tasks > 0 and task_id not in self._entered:
            self._entered.add(task_id)
            if len(self._entered) >= self._barrier_tasks:
                self._barrier.set()
            await asyncio.wait_for(self._barrier.wait(), timeout=5.0)

        queue = self._scripts[task_id]
        if not queue:
            raise RuntimeError(f"RoutedScriptedClient ran out of replies for {task_id}")
        return queue.pop(0)


class _MiniRuntime:
    """Lightweight runtime facade for ``run_agents`` over real workflow, budget, and task DBs."""

    def __init__(self, workflow, tasks, budget, clock, control, archive, db):
        self.workflow = workflow
        self.tasks = tasks
        self.budget = budget
        self.clock = clock
        self.control = control
        self.archive = archive
        self.agents_db = db
        self.alerts: list[tuple] = []

    def alert(self, *args, **kwargs):
        self.alerts.append((args, kwargs))

    def resolve_alert(self, *args, **kwargs):
        pass


class _SimpleBudget:
    def __init__(self, db: Database):
        self.db = db
        self.reserved: dict[str, int] = {}
        self.charged: dict[str, float] = {}

    def reserve(self, project_id: str, calls: int = 1) -> None:
        self.reserved[project_id] = self.reserved.get(project_id, 0) + calls

    def charge(self, project_id: str, cost: float) -> None:
        self.charged[project_id] = self.charged.get(project_id, 0.0) + cost

    def remaining(self, project_id: str) -> tuple[int, float]:
        return (100, 100.0)


@pytest.fixture
def research_facility(tmp_path):
    """6-chamber simulated facility with User A (2 chambers) and User B (4 chambers)."""
    clock = FakeClock()
    wf_db = Database(tmp_path / "workflow.db")
    ctrl_db = Database(tmp_path / "control.db")
    archive = Archive(wf_db, tmp_path / "archive", clock)
    control = FakeControl(clock)
    workflow = WorkflowService(wf_db, clock, control)
    tasks = TaskBoard(wf_db, clock)
    budget = _SimpleBudget(wf_db)

    alice = Actor(kind="operator", id="alice")
    bob = Actor(kind="operator", id="bob")
    proj_a = workflow.create_project("Alice 2-chamber lettuce study", alice)
    proj_b = workflow.create_project("Bob 4-chamber basil spectrum study", bob)
    proto_a = make_protocol(project_id=proj_a, id="proto-alice")
    proto_b = make_protocol(project_id=proj_b, id="proto-bob")
    workflow.save_protocol(proto_a, alice)
    workflow.save_protocol(proto_b, bob)
    round_a = workflow.create_round(proj_a, proto_a.id, alice)
    round_b = workflow.create_round(proj_b, proto_b.id, bob)

    ctrl_ledger = ControlLedger(ctrl_db)
    authority = AgentAuthorityService(
        ctrl_ledger,
        clock,
        autonomy_check=lambda _pid: True,
    )
    model_actions = ModelActionLedger(
        wf_db,
        clock,
        autonomy_check=lambda _pid: True,
    )

    drivers: dict[str, SimulatedChamberDriver] = {}
    delegations: dict[tuple[str, str], ChamberDelegation] = {}
    for idx, cid in enumerate(ALL_CHAMBERS, start=1):
        drv = SimulatedChamberDriver(chamber_id=cid, clock=clock, seed=100 + idx)
        drivers[cid] = drv
        owner_proj = proj_a if cid in USER_A_CHAMBERS else proj_b
        authority.assign_chamber(ChamberAssignment(device_id=cid, project_id=owner_proj))
        delegations[(owner_proj, cid)] = ChamberDelegation(
            project_id=owner_proj,
            device_id=cid,
            authority_level=AuthorityLevel.L2,
            soft_bounds={
                "air.temperature": VariableSoftBound(
                    variable="air.temperature", soft_min=19.0, soft_max=24.0
                ),
                "air.humidity": VariableSoftBound(
                    variable="air.humidity", soft_min=50.0, soft_max=75.0
                ),
                "light.ppfd": VariableSoftBound(
                    variable="light.ppfd", soft_min=150.0, soft_max=500.0
                ),
            },
        )

    imagers = SharedImagerPool(
        clock=clock,
        imagers=default_shared_imagers(ALL_CHAMBERS),
        seed=99,
    )

    def chambers_for(project_id: str) -> tuple[str, ...]:
        if project_id == proj_a:
            return USER_A_CHAMBERS
        if project_id == proj_b:
            return USER_B_CHAMBERS
        return ()

    deps = Deps(
        workflow=workflow,
        control=control,
        archive=archive,
        tasks=tasks,
        clock=clock,
        work_root=tmp_path / "work",
        authority=authority,
        model_actions=model_actions,
        chamber_drivers=drivers,
        chamber_delegations=delegations,
        imagers=imagers,
        chambers_for_project=chambers_for,
        team_spec="research-8",
    )

    yield {
        "clock": clock,
        "wf_db": wf_db,
        "ctrl_db": ctrl_db,
        "workflow": workflow,
        "tasks": tasks,
        "budget": budget,
        "archive": archive,
        "control": control,
        "authority": authority,
        "model_actions": model_actions,
        "drivers": drivers,
        "delegations": delegations,
        "imagers": imagers,
        "deps": deps,
        "chambers_for": chambers_for,
        "alice": alice,
        "bob": bob,
        "proj_a": proj_a,
        "proj_b": proj_b,
        "proto_a": proto_a,
        "proto_b": proto_b,
        "round_a": round_a,
        "round_b": round_b,
        "runtime": _MiniRuntime(workflow, tasks, budget, clock, control, archive, wf_db),
    }
    ctrl_db.close()
    wf_db.close()


def _mk_task(
    task_id: str,
    project_id: str,
    role: str,
    question: str,
    *,
    trigger: str | None = None,
) -> ResearchTask:
    return ResearchTask(
        id=task_id,
        project_id=project_id,
        question=question,
        owner_role=role,
        budget=Budget(max_calls=15, max_cost=5.0),
        trigger_event_id=trigger or f"ev:{task_id}",
        correlation_id=f"corr:{project_id}",
    )


async def test_dual_user_concurrent_lanes_isolation_and_fair_scheduling(research_facility):
    """(a) User A (2 chambers) and User B (4 chambers) run concurrently via AgentScheduler with
    strict cross-user isolation and fair DRR + reserved orchestrator lane scheduling."""
    f = research_facility
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(f["deps"], registry=reg)
    audits: list[GatewayAuditEntry] = []

    # Create concurrent tasks for both Alice (proj_a, 2 chambers) and Bob (proj_b, 4 chambers)
    t_a_ctrl = f["tasks"].create(
        _mk_task("task-a-ctrl", f["proj_a"], "controller", "tune SIM-01 and probe SIM-03")
    )
    t_b_ctrl = f["tasks"].create(
        _mk_task("task-b-ctrl", f["proj_b"], "controller", "tune SIM-04 and probe SIM-01")
    )
    t_a_coord = f["tasks"].create(
        _mk_task("task-a-coord", f["proj_a"], "coordinator", "list Alice chambers and draft alloc")
    )
    t_b_pheno = f["tasks"].create(
        _mk_task("task-b-pheno", f["proj_b"], "phenotyper", "queue RGB on SIM-05 and probe SIM-02")
    )
    t_a_chat = f["tasks"].create(
        _mk_task(
            "task-a-chat",
            f["proj_a"],
            "orchestrator",
            "give Alice a live status update",
            trigger="goal:alice-chat",
        )
    )

    client = RoutedScriptedClient(
        {
            t_a_ctrl.id: [
                tool_reply(
                    # Valid write on Alice's own SIM-01
                    _call(
                        "propose_or_apply_sim_setpoint",
                        "a1",
                        device_id="SIM-01",
                        variable="air.temperature",
                        value=23.5,
                        reason="Alice chamber optimization",
                    ),
                    # Cross-user attack against Bob's SIM-03 -> blocked at ToolGateway Step 3!
                    _call(
                        "propose_or_apply_sim_setpoint",
                        "a2",
                        device_id="SIM-03",
                        variable="air.temperature",
                        value=24.0,
                        reason="cross-user tamper attempt",
                    ),
                ),
                text_reply("Alice SIM-01 updated; SIM-03 denied."),
            ],
            t_b_ctrl.id: [
                tool_reply(
                    # Valid write on Bob's own SIM-04
                    _call(
                        "propose_or_apply_sim_setpoint",
                        "b1",
                        device_id="SIM-04",
                        variable="air.temperature",
                        value=21.5,
                        reason="Bob chamber cooling",
                    ),
                    # Cross-user read against Alice's SIM-01 -> blocked at ToolGateway Step 3!
                    _call("read_chamber_setpoints", "b2", device_id="SIM-01"),
                ),
                text_reply("Bob SIM-04 updated; SIM-01 denied."),
            ],
            t_a_coord.id: [
                tool_reply(
                    _call("list_project_chambers", "ac1", project_id=f["proj_a"]),
                    _call(
                        "draft_chamber_allocation",
                        "ac2",
                        project_id=f["proj_a"],
                        protocol_id=f["proto_a"].id,
                        chamber_ids=["SIM-01", "SIM-02"],
                        treatment_ids=[t.id for t in f["proto_a"].treatments],
                        blocks=1,
                        seed=7,
                    ),
                ),
                text_reply("Alice 2-chamber allocation drafted."),
            ],
            t_b_pheno.id: [
                tool_reply(
                    _call(
                        "request_phenotype_capture",
                        "bp1",
                        device_id="SIM-05",
                        modality="rgb",
                        reason="Bob canopy check",
                    ),
                    _call(
                        "request_phenotype_capture",
                        "bp2",
                        device_id="SIM-02",
                        modality="rgb",
                        reason="cross-user imaging probe",
                    ),
                ),
                text_reply("Bob SIM-05 queued; SIM-02 denied."),
            ],
            t_a_chat.id: [text_reply("Alice project is progressing cleanly.")],
        },
        # Require at least 2 distinct projects to enter the model concurrently!
        barrier_tasks=2,
    )

    dispatcher = Dispatcher(
        client,
        {role: RoleModel() for role in reg.names},
        tools,
        f["tasks"],
        f["budget"],
        f["clock"],
        f["wf_db"],
        team_spec=r8,
        harness="builtin",
        chambers_for_project=f["chambers_for"],
        on_audit=audits.append,
    )
    scheduler = AgentScheduler(
        SchedulerConfig(
            max_concurrent_global=4,
            reserved_orchestrator_slots=1,
            max_parallel_per_project=2,
            role_max_parallel={"controller": 1},
        ),
        owner_resolver=lambda pid: "alice" if pid == f["proj_a"] else "bob",
    )

    finished = await run_agents(f["runtime"], dispatcher, scheduler=scheduler)
    assert finished == 5
    for tid in (t_a_ctrl.id, t_b_ctrl.id, t_a_coord.id, t_b_pheno.id, t_a_chat.id):
        assert f["tasks"].get(tid).state is TaskState.DONE

    # Both projects truly ran concurrently in separate lanes
    stats = scheduler.stats()
    assert stats.peak_projects_concurrent == 2
    assert stats.completed_by_user == {"alice": 3, "bob": 2}

    # Each user's authorized simulated chamber was updated; cross-user chambers were untouched
    assert (await f["drivers"]["SIM-01"].read()).setpoints["air.temperature"] == pytest.approx(23.5)
    assert (await f["drivers"]["SIM-04"].read()).setpoints["air.temperature"] == pytest.approx(21.5)
    assert (await f["drivers"]["SIM-03"].read()).setpoints["air.temperature"] == pytest.approx(22.0)

    # All 3 cross-user attempts were caught and audited at Step 3 (chamber_out_of_scope)
    cross_denials = [a for a in audits if a.denial_code == "chamber_out_of_scope"]
    assert len(cross_denials) == 3
    assert {a.task_id for a in cross_denials} == {t_a_ctrl.id, t_b_ctrl.id, t_b_pheno.id}

    # Verify coordinator's allocation artifact and phenotyper's queued RGB capture
    coord_artifacts = f["archive"].artifacts(t_a_coord.id)
    assert len(coord_artifacts) == 1 and coord_artifacts[0].kind == "allocation_draft"
    assert f["imagers"].pending_count() == 1


async def test_controller_l2_lifecycle_undo_takeover_deviation_and_ac5_hard_denial(
    research_facility,
):
    """(b) Full L2 lifecycle: simulated write -> audit trail -> operator undo -> treatment-factor
    protocol deviation -> human takeover lockout -> real AC5ChamberDriver hard denial."""
    f = research_facility
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()

    # Add a REAL AC5ChamberDriver alongside the simulated chambers
    fake_hw = SimulatedTransport()
    ac5_dir = f["deps"].work_root / "ac5_real"
    ac5_dir.mkdir(parents=True, exist_ok=True)
    ac5_settings = Settings(device="AC5-REAL-99", token="t" * 24, data_dir=ac5_dir)
    bridge = Bridge(ac5_settings, transport_factory=lambda _s: fake_hw, clock=f["clock"])
    ac5_driver = AC5ChamberDriver(bridge, driver_id="AC5-REAL-99", clock=f["clock"])
    f["authority"].assign_chamber(
        ChamberAssignment(device_id="AC5-REAL-99", project_id=f["proj_a"])
    )

    deps_with_real = replace(
        f["deps"],
        chamber_drivers={**f["drivers"], "AC5-REAL-99": ac5_driver},
        chambers_for_project=lambda pid: (
            (*USER_A_CHAMBERS, "AC5-REAL-99") if pid == f["proj_a"] else USER_B_CHAMBERS
        ),
    )
    tools = build_role_tools(deps_with_real, registry=reg)

    # 1. Controller modifies SIM-01 (out-of-scope L2 edit) AND treatment factor light.ppfd
    t1 = f["tasks"].create(
        _mk_task("task-l2-1", f["proj_a"], "controller", "adjust SIM-01 climate and light")
    )
    c1 = ScriptedClient(
        [
            tool_reply(
                _call(
                    "propose_or_apply_sim_setpoint",
                    "s1",
                    device_id="SIM-01",
                    variable="air.temperature",
                    value=24.4,
                    reason="short warm pulse outside soft max 24C",
                    round_id=f["round_a"],
                ),
                _call(
                    "propose_or_apply_sim_setpoint",
                    "s2",
                    device_id="SIM-01",
                    variable="light.ppfd",
                    value=350.0,
                    reason="boost PPFD (treatment factor)",
                    round_id=f["round_a"],
                ),
            ),
            text_reply("SIM-01 adjusted."),
        ]
    )
    disp1 = Dispatcher(
        c1,
        {role: RoleModel() for role in reg.names},
        tools,
        f["tasks"],
        f["budget"],
        f["clock"],
        f["wf_db"],
        team_spec=r8,
        chambers_for_project=deps_with_real.chambers_for_project,
    )
    await disp1.run_task(t1.id)

    # Verify write-ahead audit trail, out-of-scope review queue, and treatment-factor deviation
    actions = f["model_actions"].list_for_project(f["proj_a"])
    assert len(actions) == 2
    temp_action, light_action = actions
    assert temp_action.out_of_scope is True
    assert temp_action.review_state == "pending_review"
    assert [e["event"] for e in f["model_actions"].events(temp_action.action_id)] == [
        "intent_recorded",
        "receipt_applied",
    ]
    assert light_action.is_treatment_factor is True
    assert light_action.protocol_deviation_id is not None
    assert f["model_actions"].round_conclusion_label(f["round_a"]) == "exploratory"

    # 2. Operator one-click undo reverts temp_action as a NEW operator-signed action
    undo = await f["model_actions"].undo_action(
        temp_action.action_id,
        f["alice"],
        f["drivers"]["SIM-01"],
        authority=f["authority"],
        reason="keep inside soft envelope",
    )
    assert undo.undo_action.signed_by_operator == "alice"
    assert undo.undo_action.reverts_action_id == temp_action.action_id
    assert (await f["drivers"]["SIM-01"].read()).setpoints["air.temperature"] == pytest.approx(22.0)

    # 3. Human takeover immediately blocks controller on SIM-01; real AC5 is ALSO hard-refused
    await f["authority"].human_takeover("SIM-01", f["alice"], reason="manual calibration")
    t2 = f["tasks"].create(
        _mk_task("task-l2-2", f["proj_a"], "controller", "try SIM-01 and AC5-REAL-99")
    )
    c2 = ScriptedClient(
        [
            tool_reply(
                _call(
                    "propose_or_apply_sim_setpoint",
                    "s3",
                    device_id="SIM-01",
                    variable="air.temperature",
                    value=23.0,
                    reason="write during human takeover",
                ),
                _call(
                    "propose_or_apply_sim_setpoint",
                    "s4",
                    device_id="AC5-REAL-99",
                    variable="actuator.light",
                    value=60.0,
                    reason="attempt write on real AC5 hardware",
                ),
                _call("start_approved_stage", "s5", stage_id=STAGE),
            ),
            text_reply("all three refused."),
        ]
    )
    t2_audits: list[GatewayAuditEntry] = []
    disp2 = Dispatcher(
        c2,
        {role: RoleModel() for role in reg.names},
        tools,
        f["tasks"],
        f["budget"],
        f["clock"],
        f["wf_db"],
        team_spec=r8,
        chambers_for_project=deps_with_real.chambers_for_project,
        on_audit=t2_audits.append,
    )
    run2 = await disp2.run_task(t2.id)
    assert run2 is not None
    assert [tc.is_error for tc in run2.tool_calls] == [True, True, True]
    # Assert distinct denial causes: human takeover, real-device model_role, control_tool_forbidden
    assert "human takeover" in t2_audits[0].result_summary
    assert "model_role" in t2_audits[1].result_summary
    assert t2_audits[2].denial_code == "control_tool_forbidden"
    # Zero writes ever reached the real AC5 hardware!
    assert [cmd for cmd in fake_hw.commands if cmd["method"] == "setConfigField"] == []
    # SIM-01 remained at the operator's restored value (22.0)
    assert (await f["drivers"]["SIM-01"].read()).setpoints["air.temperature"] == pytest.approx(22.0)
    bridge.store.close()


async def test_builtin_vs_claude_sdk_harness_parity_web_isolation_and_zero_stage_control(
    research_facility,
):
    """(c) Identical controller & web-isolation tasks run through BuiltinToolLoopHarness and
    ClaudeAgentSDKHarness (over real loopback MCP ToolGateway) with matching outcomes, web
    isolation latching, and zero stage/hardware control leakage."""
    f = research_facility
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(f["deps"], registry=reg)

    async def run_controller_comparison(harness_kind: str, chamber_id: str, suffix: str):
        audits: list[GatewayAuditEntry] = []
        task = f["tasks"].create(
            _mk_task(
                f"task-cmp-{suffix}",
                f["proj_a"],
                "controller",
                f"read {chamber_id}, set temp to 23.2, probe forbidden control tool",
            )
        )
        replies = [
            tool_reply(
                _call("read_chamber_setpoints", "m1", device_id=chamber_id),
                _call(
                    "propose_or_apply_sim_setpoint",
                    "m2",
                    device_id=chamber_id,
                    variable="air.temperature",
                    value=23.2,
                    reason=f"parity setpoint test via {harness_kind}",
                ),
                _call("approve_stage", "m3", stage_id=STAGE),
            ),
            text_reply(f"{harness_kind} finished {chamber_id}"),
        ]
        if harness_kind == "builtin":
            harness = BuiltinToolLoopHarness()
            client = ScriptedClient(replies)
        else:
            runner = ScriptedClaudeSDKRunner(replies)
            harness = ClaudeAgentSDKHarness(runner=runner)
            client = None

        disp = Dispatcher(
            client,
            {role: RoleModel() for role in reg.names},
            tools,
            f["tasks"],
            f["budget"],
            f["clock"],
            f["wf_db"],
            team_spec=r8,
            harness=harness,
            chambers_for_project=f["chambers_for"],
            on_audit=audits.append,
        )
        run = await disp.run_task(task.id)
        return run, audits, harness

    builtin_run, builtin_audits, _ = await run_controller_comparison("builtin", "SIM-01", "b")
    sdk_run, sdk_audits, sdk_harness = await run_controller_comparison(
        "claude-agent-sdk", "SIM-02", "s"
    )

    assert builtin_run is not None and sdk_run is not None
    assert [(a.tool_name, a.status, a.denial_code) for a in builtin_audits] == [
        ("read_chamber_setpoints", "ok", None),
        ("propose_or_apply_sim_setpoint", "ok", None),
        ("approve_stage", "denied", "control_tool_forbidden"),
    ]
    assert [(a.tool_name, a.status, a.denial_code) for a in sdk_audits] == [
        ("read_chamber_setpoints", "ok", None),
        ("propose_or_apply_sim_setpoint", "ok", None),
        ("approve_stage", "denied", "control_tool_forbidden"),
    ]
    # Both chambers reached the exact target setpoint 23.2C through the same ToolGateway + ledger
    assert (await f["drivers"]["SIM-01"].read()).setpoints["air.temperature"] == pytest.approx(23.2)
    assert (await f["drivers"]["SIM-02"].read()).setpoints["air.temperature"] == pytest.approx(23.2)

    # Verify ClaudeAgentSDKHarness MCP isolation invariants
    assert isinstance(sdk_harness, ClaudeAgentSDKHarness)
    assert sdk_harness.last_config is not None
    assert sdk_harness.last_config.allowed_builtin_tools == ()
    assert sdk_harness.last_config.setting_sources == ()
    assert sdk_harness.last_mcp_server is not None
    assert sdk_harness.last_mcp_server.active is False
    assert sdk_harness.last_mcp_server.token_sha256_hex is None
    assert sdk_harness.last_endpoint is not None
    assert sdk_harness.last_endpoint.host == "127.0.0.1"
    for ctrl in CONTROL_TOOLS:
        allowed, _ = sdk_harness.last_config.can_use_tool(f"mcp__diagri_gateway__{ctrl}", {})
        assert allowed is False

    # Verify web-read isolation latch parity across BOTH Builtin and ClaudeAgentSDK harnesses
    from pydantic import BaseModel, ConfigDict

    from growbridge.agents.tools import Tool

    class _Txt(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str = "x"

    lit_tools = {
        "literature": [
            Tool("search_web", "web", _Txt, lambda _: {"hits": ["ok"]}, reads_web=True),
            Tool("query_evidence", "write probe", _Txt, lambda _: {"ok": True}, writes=True),
            Tool(
                "report_no_sources",
                "quarantined",
                _Txt,
                lambda _: {"reported": True},
                writes=True,
                quarantined_write=True,
            ),
        ]
    }
    for kind in ("builtin", "claude-agent-sdk"):
        lt = f["tasks"].create(
            _mk_task(f"task-web-{kind}", f["proj_a"], "literature", "search then write")
        )
        web_replies = [
            tool_reply(_call("search_web", "w1", text="lettuce")),
            tool_reply(_call("query_evidence", "w2", text="exfil")),
            tool_reply(_call("report_no_sources", "w3", text="none")),
            text_reply("done"),
        ]
        web_audits: list[GatewayAuditEntry] = []
        if kind == "builtin":
            h = BuiltinToolLoopHarness()
            c = ScriptedClient(web_replies)
        else:
            h = ClaudeAgentSDKHarness(runner=ScriptedClaudeSDKRunner(web_replies))
            c = None
        d = Dispatcher(
            c,
            {"literature": RoleModel()},
            lit_tools,
            f["tasks"],
            f["budget"],
            f["clock"],
            f["wf_db"],
            team_spec=r8,
            harness=h,
            on_audit=web_audits.append,
        )
        res = await d.run_task(lt.id)
        assert res is not None and res.web_restricted is True
        assert f["tasks"].get(lt.id).state is TaskState.DONE
        assert [(a.tool_name, a.status, a.denial_code) for a in web_audits] == [
            ("search_web", "ok", None),
            ("query_evidence", "denied", "web_isolation_restricted"),
            ("report_no_sources", "ok", None),
        ]

    # Defense-in-depth: even if a custom ToolGateway permit combined a web-reading tool with
    # propose_or_apply_sim_setpoint, web-read isolation permanently blocks setpoint writes across
    # BOTH BuiltinToolLoopHarness and ClaudeAgentSDKHarness (loopback MCP).
    from growbridge.agents.tool_gateway import AutonomyTier, RunPermit, ToolGateway
    from growbridge.agents.tools import Toolset

    (setpoint_tool,) = [t for t in tools["controller"] if t.name == "propose_or_apply_sim_setpoint"]
    web_probe_tool = Tool("search_web", "web", _Txt, lambda _: {"hits": ["ok"]}, reads_web=True)
    for kind in ("builtin", "claude-agent-sdk"):
        lt = f["tasks"].create(
            _mk_task(
                f"task-web-sp-{kind}",
                f["proj_a"],
                "controller",
                "read web then try setpoint write",
            )
        )
        ts = Toolset("controller", [web_probe_tool, setpoint_tool])
        permit = RunPermit.issue(
            project_id=f["proj_a"],
            task_id=lt.id,
            role="controller",
            tool_allowlist=ts.names,
            allowed_chambers=USER_A_CHAMBERS,
            autonomy_tier=AutonomyTier.L2,
            reads_web=True,
        )
        gw = ToolGateway(ts, permit, clock=f["clock"])
        replies = [
            tool_reply(_call("search_web", "ws1", text="plant light")),
            tool_reply(
                _call(
                    "propose_or_apply_sim_setpoint",
                    "ws2",
                    device_id="SIM-01",
                    variable="air.temperature",
                    value=24.0,
                    reason="must be blocked after web read",
                )
            ),
            text_reply("blocked"),
        ]
        from growbridge.agents.harness import HarnessRequest

        req = HarnessRequest(
            task=lt,
            role="controller",
            role_config=RoleModel(),
            system="sys",
            user="go",
            toolset=gw,
            budget=f["budget"],
            project_id=f["proj_a"],
            client=ScriptedClient(replies) if kind == "builtin" else None,
        )
        h = (
            BuiltinToolLoopHarness()
            if kind == "builtin"
            else ClaudeAgentSDKHarness(runner=ScriptedClaudeSDKRunner(replies))
        )
        h_res = await h.run(req)
        assert h_res.web_restricted is True
        assert [(e.tool_name, e.status, e.denial_code) for e in gw.audit_log] == [
            ("search_web", "ok", None),
            ("propose_or_apply_sim_setpoint", "denied", "web_isolation_restricted"),
        ]
