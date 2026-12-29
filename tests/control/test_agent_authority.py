"""Adversarial security and functional tests for RightKind.AGENT, 5-condition issuance,
submit-time recheck, priority arbitration, atomic human takeover, and independent AC5 refusal.

Covers every required-change scenario in ``.claude/agents/team-safety-reviewer.md`` and every
rule of ``docs/decisions/D-sim-ai-setpoint-autonomy.md`` at the control layer.
"""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest

from growbridge.archive.db import Database
from growbridge.archive.models import (
    ActionState,
    AuthorityLevel,
    Channel,
    RightKind,
    WriteRight,
)
from growbridge.control.ac5_driver import AC5ChamberDriver
from growbridge.control.agent_authority import (
    STAGE_LIFECYCLE_ACTIONS,
    AgentAuthorityService,
    ChamberAssignment,
    ChamberDelegation,
    ControlPriority,
    VariableSoftBound,
    arbitrate_priority,
    parse_authority_level,
    priority_of,
    priority_overrides,
    reject_agent_stage_control,
)
from growbridge.control.driver import (
    ApplyReceipt,
    DriverCapabilities,
    DriverReadback,
    DriverValidationError,
    SetpointTarget,
    VariableSpec,
    is_driver_simulated,
)
from growbridge.control.ledger import META_RECOVERY, Ledger
from growbridge.ports import Actor, Denied, RightScope
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport

MODEL_CLIMATE = Actor(kind="model", id="climate")
MODEL_OTHER = Actor(kind="model", id="steward-2")
OP_ALICE = Actor(kind="operator", id="alice")


def _make_sim_driver(
    clock: FakeClock,
    chamber_id: str = "SIM-01",
) -> SimulatedChamberDriver:
    return SimulatedChamberDriver(chamber_id=chamber_id, clock=clock, sensor_noise=False)


def _default_delegation(
    project_id: str = "proj-1",
    device_id: str = "SIM-01",
    level: AuthorityLevel = AuthorityLevel.L2,
    *,
    soft_bounds: dict[str, VariableSoftBound] | None = None,
) -> ChamberDelegation:
    bounds = (
        soft_bounds
        if soft_bounds is not None
        else {
            "air.temperature": VariableSoftBound(
                variable="air.temperature",
                soft_min=20.0,
                soft_max=25.0,
                max_changes_per_hour=10,
            ),
            "air.humidity": VariableSoftBound(
                variable="air.humidity",
                soft_min=55.0,
                soft_max=70.0,
                max_changes_per_hour=10,
            ),
            "light.ppfd": VariableSoftBound(
                variable="light.ppfd",
                soft_min=200.0,
                soft_max=400.0,
                max_changes_per_hour=10,
            ),
        }
    )
    return ChamberDelegation(
        project_id=project_id,
        device_id=device_id,
        authority_level=level,
        soft_bounds=bounds,
    )


def _build_authority(
    tmp_path,
    *,
    autonomy_on: dict[str, bool] | None = None,
    level_resolver=None,
) -> tuple[AgentAuthorityService, Ledger, FakeClock, dict[str, bool]]:
    clock = FakeClock(1_700_000_000.0)
    db = Database(tmp_path / "agent_control.sqlite3")
    ledger = Ledger(db)
    flags = {"proj-1": True} if autonomy_on is None else dict(autonomy_on)
    service = AgentAuthorityService(
        ledger,
        clock,
        autonomy_check=lambda pid: flags.get(pid, False),
        level_resolver=level_resolver,
    )
    service.assign_chamber(ChamberAssignment(device_id="SIM-01", project_id="proj-1"))
    return service, ledger, clock, flags


async def _make_ac5(settings):
    sim = SimulatedTransport()
    clk = FakeClock()
    bridge = Bridge(settings, lambda _: sim, clock=clk)
    bridge.request_timeout = 0.2
    bridge.readback_interval = 0.01
    await bridge.start()
    for _ in range(100):
        if bridge.identity:
            break
        await asyncio.sleep(0.01)
    driver = AC5ChamberDriver(bridge, clock=clk)
    return driver, bridge, sim, clk


# --- 1. Independent real-device / AC5 hard refusals -------------------------------------------


@pytest.mark.asyncio
async def test_ac5_driver_independently_refuses_agent_right_and_model_actor(settings) -> None:
    """Bypassing AgentAuthorityService still hits AC5ChamberDriver's own model/agent refusal."""
    driver, bridge, sim, _ = await _make_ac5(settings)
    try:
        assert is_driver_simulated(driver) is False
        target = SetpointTarget(variable="actuator.light", value=50.0, reason="ai test")

        with pytest.raises(Denied) as exc:
            await driver.apply_setpoint(target, right_kind=RightKind.AGENT)
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await driver.apply_setpoint(target, actor=MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        # Smuggling agent identity in SetpointTarget.metadata is also refused.
        for bad_meta in (
            {"right_kind": RightKind.AGENT},
            {"right_kind": "agent"},
            {"actor_kind": "model", "actor_id": "climate"},
            {"agent_role": "climate"},
        ):
            smuggled = SetpointTarget(
                variable="actuator.light", value=50.0, reason="smuggle", metadata=bad_meta
            )
            with pytest.raises(Denied) as exc:
                await driver.apply_setpoint(smuggled)
            assert exc.value.code == "model_role"

            with pytest.raises(Denied) as exc:
                await driver.apply_setpoints([smuggled])
            assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await driver.write_channel(Channel.LIGHT, 50, right_kind=RightKind.AGENT)
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await driver.write(Channel.LIGHT, 50, actor=MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await driver.write_outlet(Channel.LIGHT, 1, True, right_kind=RightKind.AGENT)
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await driver.write_block(Channel.LIGHT, {}, 50, actor=MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        # Zero BLE write commands were ever transmitted to AC5.
        writes = [c for c in sim.commands if c["method"] == "setConfigField"]
        assert writes == []
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_control_service_refuses_agent_grant_and_injected_agent_right(rig) -> None:
    """ControlService (real AC5 BLE path) refuses RightKind.AGENT at grant AND _authorize."""
    scope = RightScope(device_id="SIMULATED", channels=(Channel.LIGHT,))
    with pytest.raises(Denied) as exc:
        rig.service.grant(RightKind.AGENT, scope, operator="climate")
    assert exc.value.code == "model_role"

    # Adversarial SQLite injection: insert a kind='agent' row directly into control_rights.
    with rig.service.ledger.transaction():
        injected = rig.service.ledger.add_right(
            WriteRight(
                number=0,
                kind=RightKind.AGENT,
                device_id="SIMULATED",
                recovery_number=rig.service.ledger.recovery(),
                granted_at=rig.clock.now(),
                channels=(Channel.LIGHT,),
                operator="climate",
            )
        )

    req = rig.request(injected, Channel.LIGHT, 50, operator="climate")
    with pytest.raises(Denied) as exc:
        await rig.service.submit(req)
    assert exc.value.code == "model_role"

    pump_req = rig.request(injected, Channel.PUMP, 1, operator="climate")
    with pytest.raises(Denied) as exc:
        await rig.service.irrigate(pump_req, 5.0)
    assert exc.value.code == "model_role"

    snap = await rig.service.snapshot(Channel.LIGHT)
    restore_req = rig.request(injected, Channel.LIGHT, snap.level or 0, operator="climate")
    with pytest.raises(Denied) as exc:
        await rig.service.restore(restore_req, snap)
    assert exc.value.code == "model_role"
    assert rig.writes() == []


@pytest.mark.asyncio
async def test_forged_and_duck_typed_drivers_refused_for_agent_grant_and_submit(
    tmp_path, settings
) -> None:
    """Anything other than a birth-registered simulated BaseChamberDriver fails closed."""
    service, ledger, clock, _ = _build_authority(tmp_path)

    class DuckFakeDriver:
        is_simulated: ClassVar[bool] = True

        @property
        def driver_id(self) -> str:
            return "SIM-01"

        def capabilities(self) -> DriverCapabilities:
            return DriverCapabilities(
                driver_id="SIM-01",
                profile_id="fake",
                is_simulated=True,
                variables=(
                    VariableSpec(
                        key="air.temperature",
                        unit="C",
                        kind="setpoint",
                        hard_min=0.0,
                        hard_max=40.0,
                    ),
                ),
            )

        def connected(self) -> bool:
            return True

        async def read(self) -> DriverReadback:
            return DriverReadback(
                driver_id="SIM-01",
                at=clock.now(),
                mono=clock.monotonic(),
                connected=True,
                values={"air.temperature": 22.0},
                setpoints={"air.temperature": 22.0},
            )

        async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt:
            raise AssertionError("forged driver must never receive apply_setpoint")

        async def apply_setpoints(self, targets):
            raise AssertionError("forged driver must never receive apply_setpoints")

    forged = DuckFakeDriver()
    assert is_driver_simulated(forged) is False
    delegation = _default_delegation()

    with pytest.raises(Denied) as exc:
        service.grant_agent_right(
            driver=forged,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=delegation,
            expires_at=clock.now() + 3600,
        )
    assert exc.value.code == "model_role"

    # Real AC5 driver is also refused by AgentAuthorityService.
    ac5, bridge, _, _ = await _make_ac5(settings)
    try:
        service.assign_chamber(ChamberAssignment(device_id=ac5.driver_id, project_id="proj-1"))
        ac5_delegation = ChamberDelegation(
            project_id="proj-1",
            device_id=ac5.driver_id,
            authority_level=AuthorityLevel.L2,
            soft_bounds={
                "actuator.light": VariableSoftBound(
                    variable="actuator.light", soft_min=10.0, soft_max=80.0
                )
            },
        )
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=ac5,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=ac5_delegation,
                expires_at=clock.now() + 3600,
            )
        assert exc.value.code == "model_role"

        # Even if a valid simulated right exists, submitting it against a forged/AC5 driver fails.
        sim_driver = _make_sim_driver(clock)
        right = service.grant_agent_right(
            driver=sim_driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=delegation,
            expires_at=clock.now() + 3600,
        )
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=forged,
                target=SetpointTarget(variable="air.temperature", value=23.0, reason="spoof"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=ac5,
                target=SetpointTarget(variable="actuator.light", value=50.0, reason="spoof"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.code == "model_role"
    finally:
        await bridge.stop()
        ledger.db.close()


# --- 2. Five-condition issuance checks --------------------------------------------------------


def test_five_condition_grant_enforces_every_condition(tmp_path) -> None:
    service, ledger, clock, flags = _build_authority(tmp_path)
    try:
        driver = _make_sim_driver(clock)
        delegation = _default_delegation()
        exp = clock.now() + 3600.0

        # Condition (2): autonomy OFF -> refused
        flags["proj-1"] = False
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=delegation,
                expires_at=exp,
            )
        assert exc.value.reason == "autonomy_off"
        flags["proj-1"] = True

        # Condition (2): L0 -> refused; L3 -> hard refused
        l0_deleg = _default_delegation(level=AuthorityLevel.L0)
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=l0_deleg,
                expires_at=exp,
            )
        assert exc.value.reason == "autonomy_off"

        with pytest.raises(Denied) as exc:
            parse_authority_level("L3")
        assert exc.value.code == "model_role"

        # Condition (3): unassigned or wrong-project chamber -> refused
        other_driver = _make_sim_driver(clock, chamber_id="SIM-99")
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=other_driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=_default_delegation(device_id="SIM-99"),
                expires_at=exp,
            )
        assert exc.value.reason == "unknown_device"

        service.assign_chamber(ChamberAssignment(device_id="SIM-99", project_id="proj-other"))
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=other_driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=_default_delegation(device_id="SIM-99"),
                expires_at=exp,
            )
        assert exc.value.reason == "not_this_project"

        # Condition (4): empty soft bounds -> refused (suggest-only)
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=_default_delegation(soft_bounds={}),
                expires_at=exp,
            )
        assert exc.value.reason == "right_incomplete"

        # Condition (4): role_holds_chamber_right=False -> refused
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="researcher",
                run_id="run-1",
                delegation=delegation,
                expires_at=exp,
                role_holds_chamber_right=False,
            )
        assert exc.value.code == "model_role"

        # Condition (4): soft bounds outside hard bounds -> refused
        bad_soft = ChamberDelegation(
            project_id="proj-1",
            device_id="SIM-01",
            authority_level=AuthorityLevel.L2,
            soft_bounds={
                "air.temperature": VariableSoftBound(
                    variable="air.temperature", soft_min=20.0, soft_max=99.0
                )
            },
        )
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=bad_soft,
                expires_at=exp,
            )
        assert exc.value.reason == "param_out_of_range"

        # Condition (4): read-only sensor variable -> refused
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-1",
                delegation=delegation,
                variables=("air.vpd",),
                expires_at=exp,
            )
        assert exc.value.code == "param"

        # All 5 conditions satisfied -> granted!
        right1 = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=delegation,
            expires_at=exp,
        )
        assert right1.kind is RightKind.AGENT
        assert right1.authority_level is AuthorityLevel.L2
        assert service.active_agent_right("SIM-01") is not None

        # Condition (5): second agent on the SAME chamber -> refused (single-agent exclusivity)
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="steward-2",
                run_id="run-2",
                delegation=delegation,
                expires_at=exp,
            )
        assert exc.value.code == "right_held"
    finally:
        ledger.db.close()


# --- 3. Submit-time double-check, L1 vs L2, hard bounds & rolling rate cap --------------------


@pytest.mark.asyncio
async def test_l1_vs_l2_soft_and_hard_bounds_and_rolling_rate_limit(tmp_path) -> None:
    service, ledger, clock, flags = _build_authority(tmp_path)
    try:
        driver = _make_sim_driver(clock)
        # Start temperature is 22.0°C, soft=[20, 25], hard=[10, 40], max_change_per_hour=5.0°C/h
        l1_right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-l1",
            delegation=_default_delegation(level=AuthorityLevel.L1),
            expires_at=clock.now() + 7200,
        )

        # Within soft bounds under L1 -> succeeds, out_of_scope=False
        r1 = await service.submit_agent_setpoint(
            right_number=l1_right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=23.5, reason="warm slightly"),
            actor=MODEL_CLIMATE,
        )
        assert r1.state is ActionState.CONFIRMED
        assert r1.out_of_scope is False
        assert r1.applied_value == pytest.approx(23.5)

        # Outside soft bounds (26.0 > 25.0) under L1 -> REFUSED
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=l1_right.number,
                driver=driver,
                target=SetpointTarget(
                    variable="air.temperature", value=26.0, reason="beyond soft max"
                ),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "param_out_of_range"

        # Switch to L2 right on same chamber
        await service.revoke_agent_right(l1_right.number, reason="upgrade_test")
        clock.advance(4000.0)  # clear rolling 1-hour rate window
        l2_right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-l2",
            delegation=_default_delegation(level=AuthorityLevel.L2),
            expires_at=clock.now() + 7200,
        )

        # Outside soft bounds (26.5 > 25.0) but inside hard bounds & rate limit under L2 -> ALLOWED
        r2 = await service.submit_agent_setpoint(
            right_number=l2_right.number,
            driver=driver,
            target=SetpointTarget(
                variable="air.temperature", value=26.5, reason="heat stress response"
            ),
            actor=MODEL_CLIMATE,
        )
        assert r2.state is ActionState.CONFIRMED
        assert r2.out_of_scope is True
        assert r2.applied_value == pytest.approx(26.5)

        # Splitting into small steps STILL cannot beat rolling 1-hour max_change_per_hour (5°C/h):
        # Already moved 3.0°C (23.5 -> 26.5). Next +1.5°C -> 28.0 (total 4.5°C) succeeds.
        r3 = await service.submit_agent_setpoint(
            right_number=l2_right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=28.0, reason="step 2"),
            actor=MODEL_CLIMATE,
        )
        assert r3.state is ActionState.CONFIRMED

        # Next +1.0°C -> 29.0 (total 5.5°C > 5.0°C/h) is REFUSED by rolling rate tracker!
        with pytest.raises(DriverValidationError) as verr:
            await service.submit_agent_setpoint(
                right_number=l2_right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=29.0, reason="step 3"),
                actor=MODEL_CLIMATE,
            )
        assert verr.value.code == "rate_limit_exceeded"

        # Hard bound violation (> 45°C) is ALWAYS refused under L2
        with pytest.raises(DriverValidationError) as verr:
            await service.submit_agent_setpoint(
                right_number=l2_right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=50.0, reason="over hard"),
                actor=MODEL_CLIMATE,
            )
        assert verr.value.code == "hard_max"

        # Turning autonomy OFF after grant blocks submit!
        flags["proj-1"] = False
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=l2_right.number,
                driver=driver,
                target=SetpointTarget(variable="air.humidity", value=62.0, reason="after off"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "autonomy_off"
        flags["proj-1"] = True

        # Bumping recovery number invalidates existing right at submit time!
        with ledger.transaction():
            ledger.set_meta(META_RECOVERY, str(ledger.recovery() + 1))
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=l2_right.number,
                driver=driver,
                target=SetpointTarget(variable="air.humidity", value=62.0, reason="old recovery"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "right_from_old_recovery"
    finally:
        ledger.db.close()


# --- 4. Priority arbitration & atomic human takeover (never auto-restored) --------------------


def test_priority_arbitration_hierarchy() -> None:
    """protection > human_manual > treatment_factor > agent > idle_care."""
    ordered = (
        ControlPriority.PROTECTION,
        ControlPriority.HUMAN_MANUAL,
        ControlPriority.TREATMENT_FACTOR,
        ControlPriority.AGENT,
        ControlPriority.IDLE_CARE,
    )
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            assert priority_overrides(ordered[i], ordered[j]) is True
            assert priority_overrides(ordered[j], ordered[i]) is False

    assert priority_of(RightKind.PROTECTION) is ControlPriority.PROTECTION
    assert priority_of(RightKind.MANUAL) is ControlPriority.HUMAN_MANUAL
    assert priority_of(RightKind.HAND) is ControlPriority.HUMAN_MANUAL
    assert priority_of(RightKind.AGENT) is ControlPriority.AGENT
    assert priority_of(RightKind.CARE) is ControlPriority.IDLE_CARE

    allowed, blocker = arbitrate_priority("agent", ["idle_care"])
    assert allowed is True and blocker is None

    allowed, blocker = arbitrate_priority("agent", ["idle_care", "human_manual"])
    assert allowed is False and blocker is ControlPriority.HUMAN_MANUAL

    allowed, blocker = arbitrate_priority("human_manual", ["protection"])
    assert allowed is False and blocker is ControlPriority.PROTECTION


@pytest.mark.asyncio
async def test_human_takeover_atomically_revokes_and_never_auto_restores(tmp_path) -> None:
    service, ledger, clock, _ = _build_authority(tmp_path)
    try:
        driver = _make_sim_driver(clock)
        delegation = _default_delegation()
        right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=delegation,
            expires_at=clock.now() + 86400,
        )

        # Human takes over -> immediately revokes agent right in the same transaction
        revoked = await service.human_takeover("SIM-01", OP_ALICE, reason="manual inspection")
        assert revoked == (right.number,)
        assert service.is_taken_over("SIM-01") is True
        assert service.active_agent_right("SIM-01") is None

        stored = service.get_agent_right(right.number)
        assert stored is not None and stored.revoked_at is not None
        assert stored.revoked_by == "alice"

        # Old right is immediately rejected at submit time
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(
                    variable="air.temperature", value=23.0, reason="post-takeover"
                ),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "right_revoked"

        # Advancing clock by 30 days NEVER auto-restores agent authority!
        clock.advance(30 * 86400.0)
        assert service.is_taken_over("SIM-01") is True
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="climate",
                run_id="run-2",
                delegation=delegation,
                expires_at=clock.now() + 3600,
            )
        assert exc.value.reason == "hand_taken"

        # A model actor CANNOT hand back a chamber to itself!
        with pytest.raises(Denied) as exc:
            service.human_handback("SIM-01", MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        # Only explicit human handback unlocks new grants (old revoked right stays dead forever).
        service.human_handback("SIM-01", OP_ALICE)
        assert service.is_taken_over("SIM-01") is False

        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=23.0, reason="reuse dead"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "right_revoked"

        new_right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-3",
            delegation=delegation,
            expires_at=clock.now() + 3600,
        )
        assert new_right.number > right.number
    finally:
        ledger.db.close()


@pytest.mark.asyncio
async def test_control_service_manual_and_hand_grant_atomically_revoke_agent_rights(rig) -> None:
    """Granting RightKind.MANUAL or RightKind.HAND on ControlService revokes agent rights in the
    same ledger transaction."""
    with rig.service.ledger.transaction():
        agent_num = rig.service.ledger.add_agent_right(
            device_id="SIMULATED",
            recovery_number=rig.service.ledger.recovery(),
            granted_at=rig.clock.now(),
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            authority_level="L2",
            variables=("air.temperature",),
            soft_bounds={},
            expires_at=rig.clock.now() + 3600,
        )
    assert rig.service.ledger.active_agent_rights("SIMULATED", rig.service.ledger.recovery())

    # Granting HAND right atomically revokes the agent right & sets takeover flag.
    scope = RightScope(device_id="SIMULATED", channels=(Channel.LIGHT,))
    rig.service.grant(RightKind.HAND, scope, operator="alice")

    assert rig.service.ledger.active_agent_rights("SIMULATED", rig.service.ledger.recovery()) == []
    revoked = rig.service.ledger.right(agent_num)
    assert revoked is not None and revoked.revoked_at is not None
    takeover = rig.service.ledger.chamber_takeover_state("SIMULATED")
    assert takeover is not None and takeover["taken_over"] is True


@pytest.mark.asyncio
async def test_protection_write_never_blocked_by_agent_and_blocks_agent_override(tmp_path) -> None:
    """Protection outranks agent without revoking the agent right first (D-0137)."""
    service, ledger, clock, _ = _build_authority(tmp_path)
    try:
        driver = _make_sim_driver(clock)
        right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_default_delegation(),
            expires_at=clock.now() + 3600,
        )

        # Protection acts directly without touching/revoking the agent right
        prot_receipt = await service.apply_protection_write(
            driver,
            SetpointTarget(variable="air.temperature", value=18.0, reason="overheat protection"),
        )
        assert prot_receipt.state is ActionState.CONFIRMED
        assert prot_receipt.applied_value == pytest.approx(18.0)
        assert service.active_agent_right("SIM-01") is not None

        # Agent cannot override a variable held by protection
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=22.0, reason="undo prot"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "devices_protected"

        # Agent CAN still adjust another unprotected variable
        ok = await service.submit_agent_setpoint(
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.humidity", value=62.0, reason="tune humidity"),
            actor=MODEL_CLIMATE,
        )
        assert ok.state is ActionState.CONFIRMED
    finally:
        ledger.db.close()


def test_agent_stage_lifecycle_control_is_always_refused() -> None:
    for action in STAGE_LIFECYCLE_ACTIONS:
        with pytest.raises(Denied) as exc:
            reject_agent_stage_control(action, MODEL_CLIMATE)
        assert exc.value.code == "model_role"
        # Operators are not blocked by this guard.
        reject_agent_stage_control(action, OP_ALICE)


@pytest.mark.asyncio
async def test_queued_agent_write_voided_by_human_takeover_and_request_id_idempotent(
    tmp_path,
) -> None:
    """A queued agent write waiting on the gate is voided when human_takeover runs, and
    request_id stays idempotent while rejecting reuse with different arguments."""
    service, ledger, clock, _ = _build_authority(tmp_path)
    try:
        driver = _make_sim_driver(clock)
        right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_default_delegation(),
            expires_at=clock.now() + 7200,
        )

        # Idempotent request_id returns cached receipt; reuse with another value raises Denied.
        first = await service.submit_agent_setpoint(
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=23.0, reason="first write"),
            actor=MODEL_CLIMATE,
            request_id="req-idem-1",
        )
        again = await service.submit_agent_setpoint(
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=23.0, reason="first write"),
            actor=MODEL_CLIMATE,
            request_id="req-idem-1",
        )
        assert again.request_id == first.request_id
        assert again.applied_value == pytest.approx(23.0)

        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=24.0, reason="different"),
                actor=MODEL_CLIMATE,
                request_id="req-idem-1",
            )
        assert exc.value.code == "request_id_reused"

        # Hold the gate so an agent write queues in PENDING state, then trigger human_takeover.
        gate = service.gate_for("SIM-01")
        async with gate.acquire(1):
            queued = asyncio.create_task(
                service.submit_agent_setpoint(
                    right_number=right.number,
                    driver=driver,
                    target=SetpointTarget(
                        variable="air.humidity", value=64.0, reason="queued during takeover"
                    ),
                    actor=MODEL_CLIMATE,
                    request_id="req-queued-1",
                )
            )
            # Let queued task persist PENDING and block on gate.
            for _ in range(20):
                if ledger.agent_write("req-queued-1") is not None:
                    break
                await asyncio.sleep(0.005)
            assert ledger.agent_write("req-queued-1")["state"] is ActionState.PENDING

            # Takeover runs inside transaction: revokes right & voids queued PENDING write.
            takeover_task = asyncio.create_task(
                service.human_takeover("SIM-01", OP_ALICE, reason="urgent takeover")
            )
            await asyncio.sleep(0.01)

        revoked = await takeover_task
        assert revoked == (right.number,)
        with pytest.raises(Denied) as exc:
            await queued
        assert exc.value.code == "right_invalid"
        stored = ledger.agent_write("req-queued-1")
        assert stored is not None and stored["state"] is ActionState.VOID
        # Chamber humidity was never changed to 64.0
        rb = await driver.read()
        assert rb.setpoints["air.humidity"] != pytest.approx(64.0)
    finally:
        ledger.db.close()
