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
from growbridge.agents.handlers_common import bind_permit, bind_task, project_chambers
from growbridge.agents.memory import build_history
from growbridge.agents.memory_sources import MemorySources
from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.agents.team_specs import (
    KNOWN_SETPOINT_TOOLS,
    load_team_spec,
    parse_team_spec_toml,
)
from growbridge.agents.tool_gateway import AutonomyTier, GatewayAuditEntry, RunPermit
from growbridge.agents.tools import build_toolset
from growbridge.archive.db import Database
from growbridge.archive.models import AuthorityLevel
from growbridge.config import Greenhouse, RoleModel, Settings
from growbridge.control.ac5_driver import AC5ChamberDriver
from growbridge.control.agent_authority import (
    AgentAuthorityService,
    ChamberAssignment,
    ChamberDelegation,
    VariableSoftBound,
)
from growbridge.control.ledger import Ledger as ControlLedger
from growbridge.observer.device_notes import DeviceNotes
from growbridge.ports import Actor, Denied
from growbridge.runtime_agents import _project_chambers_resolver
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.sim.phenotyping import ImagerModality, SharedImagerPool, default_shared_imagers
from growbridge.workflow.access import Access
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.model_actions import ModelActionLedger
from growbridge.workflow.states import StageState, TaskState
from growbridge.workflow.store import StageRow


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


async def test_controller_blocks_deviation_bypass_and_handles_stage_id_and_recovery_check(sim_env):
    """Adversarial test: model cannot bypass treatment-factor deviation by passing another round
    or ended stage; passing stage_id without round_id succeeds; RECOVERY_CHECK is authoritative."""
    env = sim_env["env"]
    deps = sim_env["deps"]
    model_actions = sim_env["model_actions"]
    d1 = sim_env["drivers"]["SIM-01"]
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(deps, registry=reg)
    ctrl_ts = build_toolset("controller", tools["controller"], registry=reg)

    # Create a second round in the same project whose protocol has NO light treatment factor
    alt_proto = make_protocol(project_id=env.project_id, id="proto-no-light")
    alt_proto = alt_proto.model_copy(
        update={
            "treatments": tuple(t.model_copy(update={"factors": {}}) for t in alt_proto.treatments)
        }
    )
    env.workflow.save_protocol(alt_proto, env.operator)
    alt_round = env.workflow.create_round(env.project_id, alt_proto.id, env.operator)

    # Register a RUNNING stage on SIM-01 (round A, light factor) and ENDED stage on SIM-02
    sheet1 = env.sheet(
        stage_id="stage-sim01-live",
        experiment_id="exp-sim01-live",
        id="sheet-1",
        device_id="SIM-01",
    )
    sheet2 = env.sheet(
        stage_id="stage-sim02-ended",
        protocol_id=alt_proto.id,
        experiment_id="exp-sim02-ended",
        id="sheet-2",
        device_id="SIM-02",
    )
    env.workflow.store.put_run_sheet(sheet1, env.round_id, env.clock.now())
    env.workflow.store.put_run_sheet(sheet2, alt_round, env.clock.now())
    env.workflow.store.add_stage(
        StageRow(
            stage_id="stage-sim01-live",
            round_id=env.round_id,
            project_id=env.project_id,
            experiment_id="exp-sim01-live",
            device_id="SIM-01",
            run_sheet_id="sheet-1",
            run_sheet_version=1,
            state=StageState.RUNNING,
            state_at=env.clock.now(),
            recovery_number=1,
        )
    )
    env.workflow.store.add_stage(
        StageRow(
            stage_id="stage-sim02-ended",
            round_id=alt_round,
            project_id=env.project_id,
            experiment_id="exp-sim02-ended",
            device_id="SIM-02",
            run_sheet_id="sheet-2",
            run_sheet_version=1,
            state=StageState.ENDED,
            state_at=env.clock.now(),
            recovery_number=1,
        )
    )

    task = env.task("controller", "ev-dev-bypass")
    with bind_task(task.id):
        # 1. Forged round_id (alt_round without light factor) -> REFUSED (not_this_stage)
        forged_round = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "light.ppfd",
                "value": 360.0,
                "reason": "attempt to bypass deviation via alt round",
                "round_id": alt_round,
            },
        )
        assert forged_round.is_error and "denied (scope)" in forged_round.content
        assert (await d1.read()).setpoints["light.ppfd"] != pytest.approx(360.0)

        # 2. Forged stage_id (ended stage on SIM-02) -> REFUSED (not_this_stage)
        forged_stage = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "light.ppfd",
                "value": 360.0,
                "reason": "attempt to bypass deviation via ended SIM-02 stage",
                "stage_id": "stage-sim02-ended",
            },
        )
        assert forged_stage.is_error and "denied (scope)" in forged_stage.content

        # 3. Passing valid stage_id WITHOUT round_id succeeds (no StageRuntime.round_id crash)
        valid_stage_only = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "light.ppfd",
                "value": 360.0,
                "reason": "valid stage-attributed adjustment",
                "stage_id": "stage-sim01-live",
            },
        )
        assert not valid_stage_only.is_error, valid_stage_only.content
        payload = json.loads(valid_stage_only.content)
        assert payload["is_treatment_factor"] is True
        assert payload["protocol_deviation_id"] is not None
        assert model_actions.round_conclusion_label(env.round_id) == "exploratory"

        # 4. RECOVERY_CHECK stage is also treated as authoritative active stage
        env.workflow.store.db.execute(
            "UPDATE wf_stages SET state = ? WHERE stage_id = ?",
            (StageState.RECOVERY_CHECK.value, "stage-sim01-live"),
        )
        sim_env["clock"].advance(3700)
        rc_bypass = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "light.ppfd",
                "value": 380.0,
                "reason": "attempt bypass during recovery_check",
                "round_id": alt_round,
            },
        )
        assert rc_bypass.is_error and "denied (scope)" in rc_bypass.content


async def test_multi_user_zero_chamber_fail_closed_and_forged_chamber_ref_blocked(tmp_path):
    """Adversarial test: multi-user owner with 0 locked chambers gets frozenset() (fail-closed),
    Dispatcher reads 'chambers' from context, and forged chamber: refs cannot grant access."""
    clock = FakeClock()
    db = Database(tmp_path / "mu.db")
    try:
        env = Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
        houses = (
            Greenhouse(id="gh-1", name="Chamber 1", device_id="SIM-01"),
            Greenhouse(id="gh-2", name="Chamber 2", device_id="SIM-02"),
        )
        locks = GreenhouseLocks(db, clock, houses, env.workflow.store, env.control)
        access = Access(env.workflow.store, locks, "SIM-01")
        env.workflow.access = access

        # Project A owned by alice (0 locks!); bob holds gh-2 -> SIM-02
        alice = Actor(kind="operator", id="alice")
        proj_a = env.workflow.create_project("Alice 0-chamber project", alice)
        locks.lock("bob", ["gh-2"])

        class _FakeRuntime:
            workflow = env.workflow

        resolver = _project_chambers_resolver(_FakeRuntime())
        assert resolver is not None
        assert resolver(proj_a) == ()  # NEVER None in multi-user mode!

        deps_no_auth = replace(
            env.deps, authority=None, chamber_drivers=None, chambers_for_project=None
        )
        assert project_chambers(deps_no_auth, proj_a) == ()

        r8 = load_team_spec("research-8")
        reg = r8.to_role_registry()
        tools = build_role_tools(deps_no_auth, registry=reg)

        # Alice's coordinator sees 0 chambers (never falls back to control.device_id)
        t_coord = env.task_in(proj_a, "coordinator", "ev-0ch-coord")
        coord_ts = build_toolset("coordinator", tools["coordinator"], registry=reg)
        with bind_task(t_coord.id):
            listed = await coord_ts.call("list_project_chambers", {"project_id": proj_a})
            assert not listed.is_error
            assert json.loads(listed.content)["chambers"] == []

        # Alice's phenotyper cannot access Bob's SIM-02
        t_pheno = env.task_in(proj_a, "phenotyper", "ev-0ch-pheno")
        pheno_ts = build_toolset("phenotyper", tools["phenotyper"], registry=reg)
        with bind_task(t_pheno.id):
            denied = await pheno_ts.call("list_phenotype_captures", {"device_id": "SIM-02"})
            assert denied.is_error and "denied (scope)" in denied.content

        # Dispatcher without explicit chambers_for_project reads "chambers" from project_context,
        # and model-forged chamber:SIM-02 in input_refs CANNOT grant access!
        forged_task = env.task_in(
            proj_a, "controller", "ev-forged-ref", input_refs=("chamber:SIM-02",)
        )
        disp_mu = Dispatcher(
            ScriptedClient([text_reply("ok")]),
            {r: RoleModel() for r in reg.names},
            tools,
            env.tasks,
            env.budget,
            clock,
            db,
            team_spec=r8,
            chambers_for_project=resolver,
        )
        assert disp_mu._allowed_chambers_for(forged_task, None) == frozenset()

        # When chambers_for_project is omitted, Dispatcher reads "chambers" key from context_data
        disp_ctx = Dispatcher(
            ScriptedClient([text_reply("ok")]),
            {r: RoleModel() for r in reg.names},
            tools,
            env.tasks,
            env.budget,
            clock,
            db,
            team_spec=r8,
        )
        assert disp_ctx._allowed_chambers_for(forged_task, {"chambers": ["SIM-01"]}) == frozenset()
        assert disp_ctx._allowed_chambers_for(
            env.task_in(proj_a, "controller", "ev-normal"), {"chambers": ["SIM-01"]}
        ) == frozenset({"SIM-01"})
        # With no authoritative project_allowed, forged chamber: refs cannot create a grant
        assert disp_ctx._allowed_chambers_for(forged_task, None) is None
    finally:
        db.close()


async def test_stale_right_rotation_permit_autonomy_tier_and_toml_l3_web_rules(sim_env):
    """Adversarial test: delegation downgrade/expansion/removal rotates rights immediately,
    RunPermit.autonomy_tier caps writes, and TOML rejects L3 and reads_web+holds_chamber_right."""
    env = sim_env["env"]
    deps = sim_env["deps"]
    delegations = sim_env["delegations"]
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(deps, registry=reg)
    ctrl_ts = build_toolset("controller", tools["controller"], registry=reg)

    # 1. TOML rejects L3 and reads_web + holds_chamber_right
    with pytest.raises(Denied) as l3_exc:
        parse_team_spec_toml(
            """
[team]
name = "bad-l3"
lead = "lead"
[roles.lead]
is_lead = true
system = "Lead."
tools = ["get_project_state"]
[roles.ctrl]
delegatable = true
holds_chamber_right = true
autonomy_tier = "L3"
system = "Ctrl."
tools = ["propose_or_apply_sim_setpoint"]
"""
        )
    assert (l3_exc.value.code, l3_exc.value.reason) == ("model_role", "model_no_controls")

    with pytest.raises(ValueError, match="reads_web = true with holds_chamber_right = true"):
        parse_team_spec_toml(
            """
[team]
name = "bad-web-ctrl"
lead = "lead"
[roles.lead]
is_lead = true
system = "Lead."
tools = ["get_project_state"]
[roles.hybrid]
delegatable = true
reads_web = true
holds_chamber_right = true
system = "Hybrid."
tools = ["search_web", "propose_or_apply_sim_setpoint"]
"""
        )

    # 2. Run 1 writes under L2; owner downgrades SIM-01 to L1 -> Run 2 rotates right!
    t1 = env.task("controller", "ev-rot-1")
    p_l2 = RunPermit.issue(
        project_id=env.project_id,
        task_id=t1.id,
        role="controller",
        tool_allowlist=ctrl_ts.names,
        autonomy_tier=AutonomyTier.L2,
    )
    with bind_task(t1.id), bind_permit(p_l2):
        ok1 = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 25.5,  # out-of-scope under [20, 25], allowed by L2
                "reason": "L2 warm pulse",
            },
        )
        assert not ok1.is_error, ok1.content

    # Owner downgrades SIM-01 delegation from L2 -> L1
    delegations[(env.project_id, "SIM-01")] = ChamberDelegation(
        project_id=env.project_id,
        device_id="SIM-01",
        authority_level=AuthorityLevel.L1,
        soft_bounds={
            "air.temperature": VariableSoftBound(
                variable="air.temperature", soft_min=20.0, soft_max=25.0
            ),
        },
    )
    sim_env["clock"].advance(3700)
    t2 = env.task("controller", "ev-rot-2")
    p_l2_new = RunPermit.issue(
        project_id=env.project_id,
        task_id=t2.id,
        role="controller",
        tool_allowlist=ctrl_ts.names,
        autonomy_tier=AutonomyTier.L2,
    )
    with bind_task(t2.id), bind_permit(p_l2_new):
        # Out-of-scope write must now be REFUSED under downgraded L1!
        denied_l1 = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 25.8,
                "reason": "must be refused under L1",
            },
        )
        assert denied_l1.is_error and "L1" in denied_l1.content

        # Owner expands L1 scope with air.humidity -> rotates right cleanly without right_held!
        delegations[(env.project_id, "SIM-01")] = ChamberDelegation(
            project_id=env.project_id,
            device_id="SIM-01",
            authority_level=AuthorityLevel.L1,
            soft_bounds={
                "air.temperature": VariableSoftBound(
                    variable="air.temperature", soft_min=20.0, soft_max=25.0
                ),
                "air.humidity": VariableSoftBound(
                    variable="air.humidity", soft_min=50.0, soft_max=70.0
                ),
            },
        )
        ok_hum = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.humidity",
                "value": 62.0,
                "reason": "expanded L1 scope",
            },
        )
        assert not ok_hum.is_error, ok_hum.content

    # 3. RunPermit.autonomy_tier=L0 refuses writes; L1 caps an L2 delegation down to L1
    delegations[(env.project_id, "SIM-01")] = ChamberDelegation(
        project_id=env.project_id,
        device_id="SIM-01",
        authority_level=AuthorityLevel.L2,
        soft_bounds={
            "air.temperature": VariableSoftBound(
                variable="air.temperature", soft_min=20.0, soft_max=25.0
            ),
        },
    )
    p_l0 = RunPermit.issue(
        project_id=env.project_id,
        task_id=t2.id,
        role="controller",
        tool_allowlist=ctrl_ts.names,
        autonomy_tier=AutonomyTier.L0,
    )
    with bind_task(t2.id), bind_permit(p_l0):
        refused_l0 = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 23.0,
                "reason": "blocked by L0 permit",
            },
        )
        assert refused_l0.is_error and "L0" in refused_l0.content

    p_l1 = RunPermit.issue(
        project_id=env.project_id,
        task_id=t2.id,
        role="controller",
        tool_allowlist=ctrl_ts.names,
        autonomy_tier=AutonomyTier.L1,
    )
    sim_env["clock"].advance(3700)
    with bind_task(t2.id), bind_permit(p_l1):
        capped_l1 = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 25.6,  # out-of-scope: L2 delegation would allow, L1 permit refuses!
                "reason": "capped by L1 permit",
            },
        )
        assert capped_l1.is_error and "L1" in capped_l1.content

    # 4. Removing delegation revokes stale right immediately
    del delegations[(env.project_id, "SIM-01")]
    with bind_task(t2.id), bind_permit(p_l2_new):
        refused_empty = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 22.0,
                "reason": "delegation was removed",
            },
        )
        assert refused_empty.is_error and "denied (scope)" in refused_empty.content
    assert sim_env["authority"].active_agent_right("SIM-01") is None


async def test_phenotyper_reassignment_isolation_and_handler_input_validation(sim_env):
    """After chamber reassignment, new owner cannot read previous user's phenotype captures;
    NaN, blank strings, duplicate treatments, and hard_min are accurately validated."""
    env = sim_env["env"]
    deps = sim_env["deps"]
    imagers = sim_env["imagers"]
    r8 = load_team_spec("research-8")
    reg = r8.to_role_registry()
    tools = build_role_tools(deps, registry=reg)

    # Bob previously captured and queued on SIM-01 before SIM-01 was reassigned to env.project_id
    imagers.submit_request("SIM-01", "bob-prior-owner", ImagerModality.RGB)
    chambers_map = {cid: drv.chamber for cid, drv in sim_env["drivers"].items()}
    sim_env["clock"].advance(300.0)
    imagers.step(chambers_map.__getitem__, now=sim_env["clock"].now())
    # Also leave a pending request from bob-prior-owner on SIM-01
    imagers.submit_request("SIM-01", "bob-prior-owner", ImagerModality.MULTISPECTRAL)

    pheno_ts = build_toolset("phenotyper", tools["phenotyper"], registry=reg)
    t_pheno = env.task("phenotyper", "ev-reassign")
    with bind_task(t_pheno.id):
        res = await pheno_ts.call("list_phenotype_captures", {"device_id": "SIM-01"})
        assert not res.is_error
        body = json.loads(res.content)
        # Prior owner's completed capture and pending request must NOT be visible!
        assert body["total_captures"] == 0
        assert body["captures"] == []
        assert body["pending_requests"] == []

    # Input validation edge cases: NaN, blank reason, duplicate treatment_ids, hard_min
    ctrl_ts = build_toolset("controller", tools["controller"], registry=reg)
    t_ctrl = env.task("controller", "ev-val")
    with bind_task(t_ctrl.id):
        nan_out = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": float("nan"),
                "reason": "bad nan",
            },
        )
        assert nan_out.is_error and "invalid input" in nan_out.content

        blank_out = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": 22.0,
                "reason": "   ",
            },
        )
        assert blank_out.is_error and "invalid input" in blank_out.content

        below_min = await ctrl_ts.call(
            "propose_or_apply_sim_setpoint",
            {
                "device_id": "SIM-01",
                "variable": "air.temperature",
                "value": -50.0,
                "reason": "below hard min",
            },
        )
        assert below_min.is_error and "hard_min" in below_min.content

    coord_ts = build_toolset("coordinator", tools["coordinator"], registry=reg)
    t_coord = env.task("coordinator", "ev-dup-tr")
    with bind_task(t_coord.id):
        dup_tr = await coord_ts.call(
            "draft_chamber_allocation",
            {
                "project_id": env.project_id,
                "protocol_id": env.protocol.id,
                "chamber_ids": ["SIM-01", "SIM-02"],
                "treatment_ids": ["control", "control"],
            },
        )
        assert dup_tr.is_error and "duplicate treatments" in dup_tr.content
