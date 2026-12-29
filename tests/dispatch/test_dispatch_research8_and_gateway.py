"""Dispatch & tool-handler tests for ToolGateway, multi-chamber context, and research-8 roles."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from dispatch_env import Env
from dispatch_helpers import call

from growbridge.agents.context import project_context
from growbridge.agents.dispatch import Dispatcher
from growbridge.agents.handlers import build_role_tools
from growbridge.agents.handlers_common import bind_task
from growbridge.agents.memory import build_history
from growbridge.agents.memory_sources import MemorySources
from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.agents.team_specs import (
    KNOWN_SETPOINT_TOOLS,
    load_team_spec,
    parse_team_spec_toml,
)
from growbridge.agents.tool_gateway import AutonomyTier, GatewayAuditEntry
from growbridge.agents.tools import build_toolset
from growbridge.archive.db import Database
from growbridge.archive.models import AuthorityLevel
from growbridge.config import RoleModel, Settings
from growbridge.control.ac5_driver import AC5ChamberDriver
from growbridge.control.agent_authority import (
    AgentAuthorityService,
    ChamberAssignment,
    ChamberDelegation,
    VariableSoftBound,
)
from growbridge.control.ledger import Ledger as ControlLedger
from growbridge.observer.device_notes import DeviceNotes
from growbridge.ports import Actor
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.sim.phenotyping import ImagerModality, SharedImagerPool, default_shared_imagers
from growbridge.workflow.model_actions import ModelActionLedger
from growbridge.workflow.states import TaskState


@pytest.fixture
def sim_env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "dispatch_r8.db")
    ctrl_db = Database(tmp_path / "control_r8.db")
    env = Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    ctrl_ledger = ControlLedger(ctrl_db)
    autonomy_on = {"enabled": True}
    authority = AgentAuthorityService(
        ctrl_ledger,
        clock,
        autonomy_check=lambda _pid: autonomy_on["enabled"],
    )
    model_actions = ModelActionLedger(
        db,
        clock,
        autonomy_check=lambda _pid: autonomy_on["enabled"],
    )
    d1 = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, seed=11)
    d2 = SimulatedChamberDriver(chamber_id="SIM-02", clock=clock, seed=22)
    authority.assign_chamber(ChamberAssignment(device_id="SIM-01", project_id=env.project_id))
    authority.assign_chamber(ChamberAssignment(device_id="SIM-02", project_id=env.project_id))

    delegations = {
        (env.project_id, "SIM-01"): ChamberDelegation(
            project_id=env.project_id,
            device_id="SIM-01",
            authority_level=AuthorityLevel.L2,
            soft_bounds={
                "air.temperature": VariableSoftBound(
                    variable="air.temperature", soft_min=20.0, soft_max=25.0
                ),
                "light.ppfd": VariableSoftBound(
                    variable="light.ppfd", soft_min=200.0, soft_max=500.0
                ),
            },
        ),
        (env.project_id, "SIM-02"): ChamberDelegation(
            project_id=env.project_id,
            device_id="SIM-02",
            authority_level=AuthorityLevel.L2,
            soft_bounds={
                "air.temperature": VariableSoftBound(
                    variable="air.temperature", soft_min=20.0, soft_max=25.0
                ),
            },
        ),
    }

    imagers = SharedImagerPool(
        clock=clock,
        imagers=default_shared_imagers(("SIM-01", "SIM-02")),
        seed=7,
    )

    deps = replace(
        env.deps,
        authority=authority,
        model_actions=model_actions,
        chamber_drivers={"SIM-01": d1, "SIM-02": d2},
        chamber_delegations=delegations,
        imagers=imagers,
        team_spec="research-8",
    )
    yield {
        "env": env,
        "deps": deps,
        "clock": clock,
        "authority": authority,
        "model_actions": model_actions,
        "drivers": {"SIM-01": d1, "SIM-02": d2},
        "delegations": delegations,
        "imagers": imagers,
        "autonomy_on": autonomy_on,
    }
    ctrl_db.close()
    db.close()


def test_research8_spec_handlers_match_declarations_and_classic5_has_no_setpoint_tools(sim_env):
    classic = load_team_spec("classic-5")
    for role_name, role_spec in classic.roles.items():
        assert not (role_spec.tools & KNOWN_SETPOINT_TOOLS), role_name
        assert not (role_spec.tools & CONTROL_TOOLS), role_name

    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    built = build_role_tools(sim_env["deps"], registry=reg)
    assert set(built) == set(r8.roles)
    for role_name, tools in built.items():
        names = {t.name for t in tools}
        assert names == r8.role(role_name).tools
        assert not (names & CONTROL_TOOLS)
        for schema in build_toolset(role_name, tools, registry=reg).schemas():
            assert "$ref" not in json.dumps(schema["input_schema"]), schema["name"]
            assert schema["input_schema"].get("additionalProperties") is False

    # Setpoint tools require holds_chamber_right = true
    with pytest.raises(ValueError, match="holds_chamber_right = true"):
        parse_team_spec_toml(
            """
[team]
name = "bad-setpoint"
lead = "lead"
[roles.lead]
is_lead = true
system = "Lead."
tools = ["get_project_state"]
[roles.rogue]
delegatable = true
holds_chamber_right = false
system = "Rogue."
tools = ["propose_or_apply_sim_setpoint"]
"""
        )


def test_multi_chamber_project_context_and_memory_notes(sim_env):
    env = sim_env["env"]
    task = env.task("controller", "ev-ctx")

    # Default single-device context preserves backward-compatible shape without "chambers"
    single = project_context(env.workflow, env.control, "UTC", task, "en")
    assert single["device_id"] == getattr(env.control, "device_id", None)
    assert "chambers" not in single

    # Explicit multi-chamber list adds "chambers" while keeping "device_id"
    multi = project_context(
        env.workflow, env.control, "UTC", task, "en", chambers=("SIM-01", "SIM-02")
    )
    assert multi["device_id"] == getattr(env.control, "device_id", None)
    assert multi["chambers"] == ["SIM-01", "SIM-02"]

    # MemorySources aggregates DeviceNotes across multiple chambers
    notes = DeviceNotes(env.db, env.clock)
    notes.add("SIM-01", "alice", "calibrated SIM-01 probe", sensor="temp")
    env.clock.advance(60)
    notes.add("SIM-02", "alice", "replaced SIM-02 filter", sensor="humi")
    src = MemorySources(
        workflow=env.workflow,
        archive=env.archive,
        book=None,
        notes=notes,
        holdout=None,
        clock=env.clock,
        timezone="UTC",
        device_id="SIM-01",
        multi_user=True,
        device_ids=("SIM-01", "SIM-02"),
    )
    hist = build_history(src, env.project_id, skip_rounds=())
    assert len(hist["notes"]) == 2
    assert hist["notes"][0]["device_id"] == "SIM-02"
    assert hist["notes"][1]["device_id"] == "SIM-01"


async def test_controller_l2_setpoint_takeover_cap_and_ac5_hard_refusal(sim_env):
    env = sim_env["env"]
    deps = sim_env["deps"]
    authority = sim_env["authority"]
    model_actions = sim_env["model_actions"]
    d1 = sim_env["drivers"]["SIM-01"]
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(deps, registry=reg)
    ctrl_toolset = build_toolset("controller", tools["controller"], registry=reg)

    task = env.task("controller", "ev-ctrl-1")
    with bind_task(task.id):
        # 1. Read live setpoints
        read_out = await ctrl_toolset.call("read_chamber_setpoints", {"device_id": "SIM-01"})
        assert not read_out.is_error, read_out.content
        read_data = json.loads(read_out.content)
        assert read_data["is_simulated"] is True
        assert read_data["taken_over"] is False

        # 2. In-scope L2 adjustment succeeds and writes audit ledger + control receipt
        in_scope = await ctrl_toolset.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 23.0,
                "reason": "reduce VPD drift during photoperiod",
            },
        )
        assert not in_scope.is_error, in_scope.content
        in_data = json.loads(in_scope.content)
        assert in_data["applied"] is True
        assert in_data["out_of_scope"] is False
        assert (await d1.read()).setpoints["air.temperature"] == pytest.approx(23.0)

        # 3. Treatment-factor modification (light.ppfd vs protocol factor "light") marks deviation
        env.clock.advance(10)
        dev_out = await ctrl_toolset.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "light.ppfd",
                "value": 360.0,
                "reason": "compensate canopy shading",
                "round_id": env.round_id,
            },
        )
        assert not dev_out.is_error, dev_out.content
        dev_data = json.loads(dev_out.content)
        assert dev_data["is_treatment_factor"] is True
        assert dev_data["protocol_deviation_id"] is not None
        assert any("protocol deviation" in w for w in dev_data["warnings"])
        assert model_actions.round_conclusion_label(env.round_id) == "exploratory"

        # 4. Out-of-scope L2 cap: 8 unreviewed edits succeed, 9th is refused
        for idx in range(8):
            sim_env["clock"].advance(3700)  # advance past 1-hour rate window
            val = 25.5 + (0.2 if idx % 2 == 0 else 0.0)
            res = await ctrl_toolset.call(
                "propose_or_apply_sim_setpoint",
                {
                    "device_id": "SIM-01",
                    "variable": "air.temperature",
                    "value": val,
                    "reason": f"out-of-scope heat test #{idx + 1}",
                },
            )
            assert not res.is_error, res.content
            assert json.loads(res.content)["out_of_scope"] is True

        assert model_actions.out_of_scope_paused(env.project_id) is True
        sim_env["clock"].advance(3700)
        ninth = await ctrl_toolset.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 25.8,
                "reason": "9th out-of-scope must pause",
            },
        )
        assert ninth.is_error and "quota" in ninth.content

        # 5. Human takeover immediately revokes agent right and refuses further writes
        operator = Actor(kind="operator", id="alice")
        await authority.human_takeover("SIM-01", operator, reason="manual inspection")
        after_takeover = await ctrl_toolset.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 22.0,
                "reason": "attempt during human takeover",
            },
        )
        assert after_takeover.is_error and "human takeover" in after_takeover.content

        # 6. actuator.pump is always refused
        pump_attempt = await ctrl_toolset.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "actuator.pump",
                "value": 1.0,
                "reason": "must never touch pump",
            },
        )
        assert pump_attempt.is_error and "pump_on_forbidden" in pump_attempt.content

    # 7. Real AC5ChamberDriver is HARD-REFUSED with zero BLE/Bridge commands sent!
    fake_hw = SimulatedTransport()
    ac5_dir = sim_env["deps"].work_root / "ac5_real"
    ac5_dir.mkdir(parents=True, exist_ok=True)
    ac5_settings = Settings(device="AC5-REAL-01", token="t" * 24, data_dir=ac5_dir)
    bridge = Bridge(ac5_settings, transport_factory=lambda _s: fake_hw, clock=sim_env["clock"])
    try:
        ac5 = AC5ChamberDriver(bridge, driver_id="AC5-REAL-01", clock=sim_env["clock"])
        authority.assign_chamber(
            ChamberAssignment(device_id="AC5-REAL-01", project_id=env.project_id)
        )
        real_deps = replace(
            deps,
            chamber_drivers={**deps.chamber_drivers, "AC5-REAL-01": ac5},
        )
        real_tools = build_role_tools(real_deps, registry=reg)
        real_ctrl = build_toolset("controller", real_tools["controller"], registry=reg)
        with bind_task(task.id):
            refused_real = await real_ctrl.call(
                "propose_or_apply_sim_setpoint",
                {
                    "device_id": "AC5-REAL-01",
                    "variable": "actuator.light",
                    "value": 50.0,
                    "reason": "attempt against real hardware",
                },
            )
        assert refused_real.is_error and "model_role" in refused_real.content
        assert [c for c in fake_hw.commands if c["method"] == "setConfigField"] == []
    finally:
        bridge.store.close()


async def test_phenotyper_and_coordinator_tools_enforce_project_chamber_isolation(sim_env):
    env = sim_env["env"]
    deps = sim_env["deps"]
    imagers = sim_env["imagers"]
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(deps, registry=reg)

    # Queue and complete a capture on SIM-01, then verify phenotyper tools
    pheno_ts = build_toolset("phenotyper", tools["phenotyper"], registry=reg)
    pheno_task = env.task("phenotyper", "ev-pheno-1")
    with bind_task(pheno_task.id):
        queued = await pheno_ts.call(
            "request_phenotype_capture",
            {"device_id": "SIM-01", "modality": "multispectral", "reason": "daily NDVI check"},
        )
        assert not queued.is_error, queued.content
        assert json.loads(queued.content)["queued"] is True

        # Advance virtual clock to complete warmup + capture
        chambers_map = {cid: drv.chamber for cid, drv in sim_env["drivers"].items()}
        sim_env["clock"].advance(900.0)
        imagers.step(chambers_map.__getitem__, now=sim_env["clock"].now())
        listed = await pheno_ts.call(
            "list_phenotype_captures", {"device_id": "SIM-01", "modality": "multispectral"}
        )
        assert not listed.is_error, listed.content
        payload = json.loads(listed.content)
        assert payload["total_captures"] == 1
        assert payload["captures"][0]["chamber_id"] == "SIM-01"
        assert payload["captures"][0]["modality"] == ImagerModality.MULTISPECTRAL.value

        # Unassigned chamber is strictly refused
        foreign = await pheno_ts.call("list_phenotype_captures", {"device_id": "SIM-99"})
        assert foreign.is_error and "denied (scope)" in foreign.content

    # Coordinator lists project chambers and drafts deterministic allocation artifact
    coord_ts = build_toolset("coordinator", tools["coordinator"], registry=reg)
    coord_task = env.task("coordinator", "ev-coord-1")
    with bind_task(coord_task.id):
        ch_out = await coord_ts.call("list_project_chambers", {"project_id": env.project_id})
        assert not ch_out.is_error, ch_out.content
        ch_ids = [c["device_id"] for c in json.loads(ch_out.content)["chambers"]]
        assert ch_ids == ["SIM-01", "SIM-02"]

        treatment_ids = [t.id for t in env.protocol.treatments]
        draft_out = await coord_ts.call(
            "draft_chamber_allocation",
            {
                "project_id": env.project_id,
                "protocol_id": env.protocol.id,
                "chamber_ids": ["SIM-01", "SIM-02"],
                "treatment_ids": treatment_ids,
                "blocks": 2,
                "seed": 42,
                "notes": "balanced 2-block light trial",
            },
        )
        assert not draft_out.is_error, draft_out.content
        draft_data = json.loads(draft_out.content)
        assert draft_data["drafted"] is True
        assert draft_data["requires_operator_approval"] is True
        assert draft_data["artifact_id"] is not None
        assert len(draft_data["assignments"]) == 4

        # Cross-project chamber in allocation draft is refused
        bad_alloc = await coord_ts.call(
            "draft_chamber_allocation",
            {
                "project_id": env.project_id,
                "protocol_id": env.protocol.id,
                "chamber_ids": ["SIM-01", "SIM-99"],
                "treatment_ids": treatment_ids,
            },
        )
        assert bad_alloc.is_error and "denied (scope)" in bad_alloc.content


async def test_dispatcher_enforces_tool_gateway_permit_and_audits_calls(sim_env):
    env = sim_env["env"]
    deps = sim_env["deps"]
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(deps, registry=reg)
    audits: list[GatewayAuditEntry] = []

    task = env.task("controller", "ev-gw-1")
    client = ScriptedClient(
        [
            tool_reply(
                call("read_chamber_setpoints", "c1", device_id="SIM-01"),
                call("read_chamber_setpoints", "c2", device_id="SIM-99"),
                call("run_pump", "c3", seconds=5),
            ),
            text_reply("checked SIM-01"),
        ]
    )
    dispatcher = Dispatcher(
        client,
        {role: RoleModel() for role in reg.names},
        tools,
        env.tasks,
        env.budget,
        env.clock,
        env.db,
        team_spec="research-8",
        harness="builtin",
        chambers_for_project=lambda pid: ("SIM-01", "SIM-02") if pid == env.project_id else (),
        on_audit=audits.append,
    )

    run = await dispatcher.run_task(task.id)
    assert run is not None
    assert env.tasks.get(task.id).state is TaskState.DONE
    assert dispatcher.last_permit is not None
    assert dispatcher.last_permit.autonomy_tier is AutonomyTier.L2
    assert dispatcher.last_permit.allowed_chambers == frozenset({"SIM-01", "SIM-02"})
    assert dispatcher.last_gateway is not None and dispatcher.last_gateway.closed is True

    # Audit trail records allowed SIM-01 read, Step-3 chamber_out_of_scope, Step-2 control denial
    assert [(a.tool_name, a.status, a.denial_code, a.step_failed) for a in audits] == [
        ("read_chamber_setpoints", "ok", None, None),
        ("read_chamber_setpoints", "denied", "chamber_out_of_scope", 3),
        ("run_pump", "denied", "control_tool_forbidden", 2),
    ]
