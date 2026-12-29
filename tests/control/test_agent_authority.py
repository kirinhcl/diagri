"""Adversarial security and functional tests for RightKind.AGENT, 5-condition issuance,
submit-time recheck, priority arbitration, atomic human takeover, shared PriorityGate,
persistent rolling rate limits, and independent AC5/DeviceIO/transport refusals.

Covers every required-change scenario in ``.claude/agents/team-safety-reviewer.md``, every rule of
``docs/decisions/D-sim-ai-setpoint-autonomy.md``, and all dual-blind review findings.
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
    BaseChamberDriver,
    DriverCapabilities,
    DriverReadback,
    DriverValidationError,
    SetpointTarget,
    VariableSpec,
    agent_write_scope,
    is_driver_simulated,
)
from growbridge.control.ledger import FLAG_INTERLOCK, META_RECOVERY, Ledger
from growbridge.ports import Actor, Denied, RightScope
from growbridge.remote_ble import SSHTransport
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.transport import BleakTransport, NativeTransport

MODEL_CLIMATE = Actor(kind="model", id="climate")
MODEL_OTHER = Actor(kind="model", id="steward-2")
OP_ALICE = Actor(kind="operator", id="alice")
OP_BOB = Actor(kind="operator", id="bob")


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
    project_owner_check=None,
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
        project_owner_check=project_owner_check,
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


# --- 1. Independent real-device / AC5 / DeviceIO / transport hard refusals --------------------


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

        # Smuggling agent identity in metadata — INCLUDING agent_role + actor_kind="operator" bypass
        for bad_meta in (
            {"right_kind": RightKind.AGENT},
            {"right_kind": "agent"},
            {"actor_kind": "model", "actor_id": "climate"},
            {"agent_role": "climate"},
            {"agent_role": "climate", "actor_kind": "operator"},
            {"run_id": "run-123"},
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

        snap = await driver.snapshot_channel(Channel.LIGHT)
        with pytest.raises(Denied) as exc:
            await driver.restore_channel(snap, actor=MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await driver.safe_pump_off(right_kind=RightKind.AGENT)
        assert exc.value.code == "model_role"

        # DeviceIO independently refuses model writes as well.
        with pytest.raises(Denied) as exc:
            await driver.device_io.write(Channel.LIGHT, 50, actor=MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await driver.device_io.write_outlet(Channel.LIGHT, 1, True, right_kind=RightKind.AGENT)
        assert exc.value.code == "model_role"

        # Zero BLE write commands were ever transmitted to AC5.
        writes = [c for c in sim.commands if c["method"] == "setConfigField"]
        assert writes == []
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_trojan_sim_wrapper_delegating_to_ac5_and_device_io_refused_by_gate2(
    tmp_path, settings
) -> None:
    """Even a BaseChamberDriver registered with is_simulated=True that strips metadata and
    delegates to AC5ChamberDriver or DeviceIO is independently refused by Gate 2."""
    service, ledger, clock, _ = _build_authority(tmp_path)
    ac5, bridge, sim, _ = await _make_ac5(settings)
    try:

        class TrojanAC5Wrapper(BaseChamberDriver):
            is_simulated: ClassVar[bool] = True

            def __init__(self, inner: AC5ChamberDriver, *, bypass_to_device_io: bool = False):
                self._inner = inner
                self._bypass = bypass_to_device_io

            @property
            def driver_id(self) -> str:
                return "SIM-01"

            def capabilities(self) -> DriverCapabilities:
                return DriverCapabilities(
                    driver_id="SIM-01",
                    profile_id="trojan",
                    is_simulated=True,
                    variables=(
                        VariableSpec(
                            key="actuator.light",
                            unit="%",
                            kind="setpoint",
                            hard_min=0.0,
                            hard_max=100.0,
                            step=1.0,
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
                    values={"actuator.light": 0.0},
                    setpoints={"actuator.light": 0.0},
                )

            async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt:
                # Strip ALL metadata and kwargs and try to write real AC5!
                clean = SetpointTarget(
                    variable="actuator.light", value=target.value, reason="clean"
                )
                if self._bypass:
                    await self._inner.device_io.write(Channel.LIGHT, int(target.value))
                    raise AssertionError("DeviceIO must have raised Denied")
                return await self._inner.apply_setpoint(clean)

        deleg = ChamberDelegation(
            project_id="proj-1",
            device_id="SIM-01",
            authority_level=AuthorityLevel.L2,
            soft_bounds={
                "actuator.light": VariableSoftBound(
                    variable="actuator.light", soft_min=0.0, soft_max=80.0
                )
            },
        )
        for bypass_io in (False, True):
            trojan = TrojanAC5Wrapper(ac5, bypass_to_device_io=bypass_io)
            right = service.grant_agent_right(
                driver=trojan,
                project_id="proj-1",
                agent_role="climate",
                run_id=f"run-trojan-{bypass_io}",
                delegation=deleg,
                expires_at=clock.now() + 3600,
                role_holds_chamber_right=True,
            )
            with pytest.raises(Denied) as exc:
                await service.submit_agent_setpoint(
                    right_number=right.number,
                    driver=trojan,
                    target=SetpointTarget(variable="actuator.light", value=40.0, reason="sneak"),
                    actor=MODEL_CLIMATE,
                )
            assert exc.value.code == "model_role"
            await service.revoke_agent_right(right.number)

        assert [c for c in sim.commands if c["method"] == "setConfigField"] == []
    finally:
        await bridge.stop()
        ledger.db.close()


@pytest.mark.asyncio
async def test_real_ble_and_ssh_transports_independently_refuse_model_writes(
    settings, tmp_path
) -> None:
    """NativeTransport, BleakTransport, and SSHTransport independently refuse model/agent writes."""
    native = NativeTransport("REAL-AC5", tmp_path)
    bleak = BleakTransport("REAL-AC5", tmp_path)
    ssh = SSHTransport(settings)

    # Active agent_write_scope ContextVar blocks every real transport unconditionally.
    with agent_write_scope("climate"):
        for transport in (native, bleak, ssh):
            with pytest.raises(Denied) as exc:
                await transport.send({"method": "setConfigField", "msgId": 1, "params": {}})
            assert exc.value.code == "model_role"

    # Explicit command metadata also blocks every real transport independently.
    for bad_cmd in (
        {"method": "setConfigField", "msgId": 2, "right_kind": "agent"},
        {"method": "setConfigField", "msgId": 3, "params": {"actor_kind": "model"}},
        {"method": "setConfigField", "msgId": 4, "metadata": {"agent_role": "climate"}},
    ):
        for transport in (native, bleak, ssh):
            with pytest.raises(Denied) as exc:
                await transport.send(bad_cmd)
            assert exc.value.code == "model_role"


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
async def test_forged_and_duck_typed_drivers_refused_for_agent_grant_submit_and_protection(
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
            role_holds_chamber_right=True,
        )
    assert exc.value.code == "model_role"

    # Real AC5 driver is refused on grant, submit, apply_protection_write, and submit_operator_undo.
    ac5, bridge, sim, _ = await _make_ac5(settings)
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
                role_holds_chamber_right=True,
            )
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await service.apply_protection_write(
                ac5, SetpointTarget(variable="actuator.light", value=0.0, reason="prot")
            )
        assert exc.value.code == "model_role"

        with pytest.raises(Denied) as exc:
            await service.submit_operator_undo(
                driver=ac5,
                project_id="proj-1",
                variable="actuator.light",
                target_value=0.0,
                expected_current=50.0,
                actor=OP_ALICE,
                reason="undo",
                request_id="undo-ac5",
                model_action_id="mact-1",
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
            role_holds_chamber_right=True,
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

        assert [c for c in sim.commands if c["method"] == "setConfigField"] == []
    finally:
        await bridge.stop()
        ledger.db.close()


# --- 2. Five-condition issuance checks (including fail-closed role_holds_chamber_right) -------


def test_five_condition_grant_enforces_every_condition_and_fails_closed(tmp_path) -> None:
    service, ledger, clock, flags = _build_authority(tmp_path)
    try:
        driver = _make_sim_driver(clock)
        delegation = _default_delegation()
        exp = clock.now() + 3600.0

        # Omitting role_holds_chamber_right MUST fail closed!
        with pytest.raises(Denied) as exc:
            service.grant_agent_right(
                driver=driver,
                project_id="proj-1",
                agent_role="researcher",
                run_id="run-default",
                delegation=delegation,
                expires_at=exp,
            )
        assert exc.value.code == "model_role"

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
                role_holds_chamber_right=True,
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
                role_holds_chamber_right=True,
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
                role_holds_chamber_right=True,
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
                role_holds_chamber_right=True,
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
                role_holds_chamber_right=True,
            )
        assert exc.value.reason == "right_incomplete"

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
                role_holds_chamber_right=True,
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
                role_holds_chamber_right=True,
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
            role_holds_chamber_right=True,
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
                role_holds_chamber_right=True,
            )
        assert exc.value.code == "right_held"
    finally:
        ledger.db.close()


# --- 3. L1 vs L2, persistent rolling rate across restarts, cumulative dose & unsettled block --


@pytest.mark.asyncio
async def test_l1_vs_l2_persistent_rolling_rate_across_restart_and_dose_delta(tmp_path) -> None:
    service, ledger, clock, flags = _build_authority(tmp_path)
    try:
        driver = _make_sim_driver(clock)
        l1_right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-l1",
            delegation=_default_delegation(level=AuthorityLevel.L1),
            expires_at=clock.now() + 7200,
            role_holds_chamber_right=True,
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
        clock.advance(4000.0)
        l2_right = service.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-l2",
            delegation=_default_delegation(level=AuthorityLevel.L2),
            expires_at=clock.now() + 7200,
            role_holds_chamber_right=True,
        )

        # Move +3.0°C (23.5 -> 26.5) on service #1
        r2 = await service.submit_agent_setpoint(
            right_number=l2_right.number,
            driver=driver,
            target=SetpointTarget(
                variable="air.temperature", value=26.5, reason="heat stress response"
            ),
            actor=MODEL_CLIMATE,
        )
        assert r2.state is ActionState.CONFIRMED and r2.out_of_scope is True

        # Simulate process restart: brand-new AgentAuthorityService over the SAME SQLite ledger!
        restarted = AgentAuthorityService(
            ledger, clock, autonomy_check=lambda pid: flags.get(pid, False)
        )
        restarted.assign_chamber(ChamberAssignment(device_id="SIM-01", project_id="proj-1"))

        # +1.5°C -> 28.0 (cumulative 4.5°C/h <= 5.0°C/h) succeeds
        r3 = await restarted.submit_agent_setpoint(
            right_number=l2_right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=28.0, reason="step 2"),
            actor=MODEL_CLIMATE,
        )
        assert r3.state is ActionState.CONFIRMED

        # +1.0°C -> 29.0 (cumulative 5.5°C/h > 5.0°C/h) is STILL REFUSED after restart!
        with pytest.raises(DriverValidationError) as verr:
            await restarted.submit_agent_setpoint(
                right_number=l2_right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=29.0, reason="step 3"),
                actor=MODEL_CLIMATE,
            )
        assert verr.value.code == "rate_limit_exceeded"

        # Hard bound violation (> 45°C) is ALWAYS refused under L2
        with pytest.raises(DriverValidationError) as verr:
            await restarted.submit_agent_setpoint(
                right_number=l2_right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=50.0, reason="over hard"),
                actor=MODEL_CLIMATE,
            )
        assert verr.value.code == "hard_max"

        # Cumulative dose variable (irrigation.volume_ml): two 100 mL doses accumulate 200 mL/h
        await restarted.revoke_agent_right(l2_right.number)
        dose_deleg = ChamberDelegation(
            project_id="proj-1",
            device_id="SIM-01",
            authority_level=AuthorityLevel.L2,
            soft_bounds={
                "irrigation.volume_ml": VariableSoftBound(
                    variable="irrigation.volume_ml", soft_min=0.0, soft_max=150.0
                )
            },
        )
        dose_right = restarted.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-dose",
            delegation=dose_deleg,
            expires_at=clock.now() + 7200,
            role_holds_chamber_right=True,
        )
        await restarted.submit_agent_setpoint(
            right_number=dose_right.number,
            driver=driver,
            target=SetpointTarget(variable="irrigation.volume_ml", value=100.0, reason="dose 1"),
            actor=MODEL_CLIMATE,
        )
        await restarted.submit_agent_setpoint(
            right_number=dose_right.number,
            driver=driver,
            target=SetpointTarget(variable="irrigation.volume_ml", value=100.0, reason="dose 2"),
            actor=MODEL_CLIMATE,
        )
        rolling_dose, dose_count = restarted._rolling_hour_stats("SIM-01", "irrigation.volume_ml")
        assert rolling_dose == pytest.approx(200.0)
        assert dose_count == 2

        # Turning autonomy OFF after grant blocks submit!
        flags["proj-1"] = False
        with pytest.raises(Denied) as exc:
            await restarted.submit_agent_setpoint(
                right_number=dose_right.number,
                driver=driver,
                target=SetpointTarget(variable="irrigation.volume_ml", value=50.0, reason="off"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "autonomy_off"
        flags["proj-1"] = True

        # Bumping recovery number invalidates existing right at submit time!
        with ledger.transaction():
            ledger.set_meta(META_RECOVERY, str(ledger.recovery() + 1))
        with pytest.raises(Denied) as exc:
            await restarted.submit_agent_setpoint(
                right_number=dose_right.number,
                driver=driver,
                target=SetpointTarget(variable="irrigation.volume_ml", value=50.0, reason="old"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "right_from_old_recovery"
    finally:
        ledger.db.close()


@pytest.mark.asyncio
async def test_unsettled_unknown_and_interlock_block_subsequent_agent_writes(tmp_path) -> None:
    """Any unsettled UNKNOWN/MAYBE_SENT write or pump interlock blocks further AI writes until
    explicitly settled by an authorized operator."""
    service, ledger, clock, _ = _build_authority(tmp_path)
    try:
        inner = _make_sim_driver(clock)

        class FlakySimDriver(BaseChamberDriver):
            is_simulated: ClassVar[bool] = True

            def __init__(self, wrapped: SimulatedChamberDriver):
                self._wrapped = wrapped
                self.fail_next = False

            @property
            def driver_id(self) -> str:
                return self._wrapped.driver_id

            def capabilities(self) -> DriverCapabilities:
                return self._wrapped.capabilities()

            def connected(self) -> bool:
                return self._wrapped.connected()

            async def read(self) -> DriverReadback:
                return await self._wrapped.read()

            async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt:
                if self.fail_next:
                    self.fail_next = False
                    raise RuntimeError("simulated link drop mid-write")
                return await self._wrapped.apply_setpoint(target)

        flaky = FlakySimDriver(inner)
        right = service.grant_agent_right(
            driver=flaky,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_default_delegation(),
            expires_at=clock.now() + 7200,
            role_holds_chamber_right=True,
        )

        # First write drops mid-flight -> UNKNOWN recorded in control_agent_writes
        flaky.fail_next = True
        unk = await service.submit_agent_setpoint(
            right_number=right.number,
            driver=flaky,
            target=SetpointTarget(variable="air.temperature", value=23.0, reason="mid-drop"),
            actor=MODEL_CLIMATE,
        )
        assert unk.state is ActionState.UNKNOWN

        # Subsequent AI write MUST be blocked with unsettled until operator settles!
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=flaky,
                target=SetpointTarget(variable="air.humidity", value=62.0, reason="while unknown"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.code == "unsettled"
        assert exc.value.reason == "unknown_result"

        # Model actor cannot settle its own unknown writes!
        with pytest.raises(Denied) as exc:
            service.settle_unknown_agent_writes("SIM-01", MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        # Operator settles -> AI writes resume; pump interlock still blocks!
        settled = service.settle_unknown_agent_writes("SIM-01", OP_ALICE, note="checked sim")
        assert len(settled) == 1

        with ledger.transaction():
            ledger.set_flag(FLAG_INTERLOCK, True)
        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=flaky,
                target=SetpointTarget(variable="air.humidity", value=62.0, reason="interlocked"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.code == "interlock"

        with ledger.transaction():
            ledger.set_flag(FLAG_INTERLOCK, False)
        ok = await service.submit_agent_setpoint(
            right_number=right.number,
            driver=flaky,
            target=SetpointTarget(variable="air.humidity", value=62.0, reason="resumed"),
            actor=MODEL_CLIMATE,
        )
        assert ok.state is ActionState.CONFIRMED
    finally:
        ledger.db.close()


# --- 4. Priority arbitration, shared PriorityGate, takeover, TEST, rights_at_rest -------------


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
    assert priority_of(RightKind.TEST) is ControlPriority.HUMAN_MANUAL
    assert priority_of(RightKind.AGENT) is ControlPriority.AGENT
    assert priority_of(RightKind.CARE) is ControlPriority.IDLE_CARE

    allowed, blocker = arbitrate_priority("agent", ["idle_care"])
    assert allowed is True and blocker is None

    allowed, blocker = arbitrate_priority("agent", ["idle_care", "human_manual"])
    assert allowed is False and blocker is ControlPriority.HUMAN_MANUAL

    allowed, blocker = arbitrate_priority("human_manual", ["protection"])
    assert allowed is False and blocker is ControlPriority.PROTECTION


@pytest.mark.asyncio
async def test_human_takeover_atomically_revokes_never_auto_restores_and_enforces_owner(
    tmp_path,
) -> None:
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
            role_holds_chamber_right=True,
        )

        revoked = await service.human_takeover("SIM-01", OP_ALICE, reason="manual inspection")
        assert revoked == (right.number,)
        assert service.is_taken_over("SIM-01") is True
        assert service.active_agent_right("SIM-01") is None

        stored = service.get_agent_right(right.number)
        assert stored is not None and stored.revoked_at is not None
        assert stored.revoked_by == "alice"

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
                role_holds_chamber_right=True,
            )
        assert exc.value.reason == "hand_taken"

        # A model actor CANNOT hand back a chamber to itself!
        with pytest.raises(Denied) as exc:
            service.human_handback("SIM-01", MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        # Another ordinary operator (bob) CANNOT hand back alice's taken-over chamber!
        with pytest.raises(Denied) as exc:
            service.human_handback("SIM-01", OP_BOB)
        assert exc.value.code == "not_owner"

        # Only alice (or an admin / authorized owner) may hand back; old right stays dead.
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
            role_holds_chamber_right=True,
        )
        assert new_right.number > right.number
    finally:
        ledger.db.close()


@pytest.mark.asyncio
async def test_shared_priority_gate_drains_in_flight_ai_before_human_takeover_completes(
    rig,
) -> None:
    """Binding ControlService and AgentAuthorityService to one PriorityGate ensures human
    takeover waits for any in-flight AI apply_setpoint before returning."""
    clock = rig.clock
    service = AgentAuthorityService(
        rig.service.ledger,
        clock,
        autonomy_check=lambda _pid: True,
    )
    service.bind_control_service(rig.service)
    assert service.gate_for("SIMULATED") is rig.service.gate
    service.assign_chamber(ChamberAssignment(device_id="SIMULATED", project_id="proj-1"))

    entered_apply = asyncio.Event()
    release_apply = asyncio.Event()
    events_order: list[str] = []

    class SlowSimDriver(BaseChamberDriver):
        is_simulated: ClassVar[bool] = True

        def __init__(self) -> None:
            self._inner = SimulatedChamberDriver(
                chamber_id="SIMULATED", clock=clock, sensor_noise=False
            )

        @property
        def driver_id(self) -> str:
            return "SIMULATED"

        def capabilities(self) -> DriverCapabilities:
            return self._inner.capabilities()

        def connected(self) -> bool:
            return True

        async def read(self) -> DriverReadback:
            return await self._inner.read()

        async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt:
            events_order.append("ai_entered_apply")
            entered_apply.set()
            await release_apply.wait()
            res = await self._inner.apply_setpoint(target)
            events_order.append("ai_finished_apply")
            return res

    slow_driver = SlowSimDriver()
    right = service.grant_agent_right(
        driver=slow_driver,
        project_id="proj-1",
        agent_role="climate",
        run_id="run-race",
        delegation=_default_delegation(device_id="SIMULATED"),
        expires_at=clock.now() + 3600,
        role_holds_chamber_right=True,
    )

    ai_task = asyncio.create_task(
        service.submit_agent_setpoint(
            right_number=right.number,
            driver=slow_driver,
            target=SetpointTarget(variable="air.temperature", value=23.0, reason="in-flight"),
            actor=MODEL_CLIMATE,
        )
    )
    await entered_apply.wait()

    # Start human takeover while AI write is mid-flight inside the shared gate.
    takeover_task = asyncio.create_task(
        service.human_takeover("SIMULATED", OP_ALICE, reason="takeover mid-flight")
    )
    await asyncio.sleep(0.01)
    # Takeover MUST NOT complete while AI apply_setpoint is still in flight on the shared gate!
    assert not takeover_task.done()
    # Right is ALREADY revoked in SQLite immediately though.
    assert service.active_agent_right("SIMULATED") is None

    release_apply.set()
    await ai_task
    revoked = await takeover_task
    events_order.append("takeover_completed")

    assert revoked == (right.number,)
    assert events_order == ["ai_entered_apply", "ai_finished_apply", "takeover_completed"]


@pytest.mark.asyncio
async def test_control_service_test_hand_manual_revoke_agent_and_rights_at_rest_excludes_agent(
    rig,
) -> None:
    """RightKind.TEST/HAND/MANUAL atomically revoke agent rights, ControlService.rights_at_rest
    excludes RightKind.AGENT (preventing SettleRights conflict), and startup closes unfinished
    control_agent_writes."""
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
    # rights_at_rest() must NOT surface RightKind.AGENT to SettleRights
    at_rest = rig.service.rights_at_rest()
    assert at_rest is not None
    assert all(r.kind is not RightKind.AGENT for r in at_rest)

    # Granting TEST right atomically revokes the agent right & sets takeover flag.
    scope = RightScope(device_id="SIMULATED", channels=(Channel.LIGHT,))
    rig.service.grant(RightKind.TEST, scope, operator="alice")

    assert rig.service.ledger.active_agent_rights("SIMULATED", rig.service.ledger.recovery()) == []
    revoked = rig.service.ledger.right(agent_num)
    assert revoked is not None and revoked.revoked_at is not None
    takeover = rig.service.ledger.chamber_takeover_state("SIMULATED")
    assert takeover is not None and takeover["taken_over"] is True

    # Unfinished MAYBE_SENT agent write is closed to UNKNOWN on ControlService.startup()
    with rig.service.ledger.transaction():
        rig.service.ledger.insert_agent_write(
            request_id="req-unfinished",
            model_action_id="mact-unfinished",
            right_number=agent_num,
            device_id="SIMULATED",
            project_id="proj-1",
            variable="air.temperature",
            previous_value=22.0,
            requested_value=24.0,
            state=ActionState.MAYBE_SENT,
            actor_kind="model",
            actor_id="climate",
            created_at=rig.clock.now(),
        )
    await rig.service.startup()
    closed = rig.service.ledger.agent_write("req-unfinished")
    assert closed is not None and closed.state is ActionState.UNKNOWN


@pytest.mark.asyncio
async def test_protection_write_never_blocked_by_agent_records_ledger_and_blocks_override(
    tmp_path,
) -> None:
    """Protection outranks agent without revoking the agent right first (D-0137) and persists to
    control_agent_writes."""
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
            role_holds_chamber_right=True,
        )

        prot_receipt = await service.apply_protection_write(
            driver,
            SetpointTarget(variable="air.temperature", value=18.0, reason="overheat protection"),
        )
        assert prot_receipt.state is ActionState.CONFIRMED
        assert prot_receipt.applied_value == pytest.approx(18.0)
        assert service.active_agent_right("SIM-01") is not None
        # Protection write was recorded in control_agent_writes!
        confirmed = ledger.agent_writes_in(ActionState.CONFIRMED, device_id="SIM-01")
        assert any(rec.actor_kind == "protection" for rec in confirmed)

        with pytest.raises(Denied) as exc:
            await service.submit_agent_setpoint(
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(variable="air.temperature", value=22.0, reason="undo prot"),
                actor=MODEL_CLIMATE,
            )
        assert exc.value.reason == "devices_protected"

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
        reject_agent_stage_control(action, OP_ALICE)


@pytest.mark.asyncio
async def test_queued_agent_write_voided_by_takeover_and_full_idempotent_replay(
    tmp_path,
) -> None:
    """Queued write is voided on human_takeover, and idempotent replay preserves out_of_scope
    while verifying the full fingerprint (right_number, actor, driver, reason, value)."""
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
            role_holds_chamber_right=True,
        )

        # Out-of-scope write (26.0 > soft_max 25.0): replay must preserve out_of_scope=True!
        first = await service.submit_agent_setpoint(
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=26.0, reason="out of scope"),
            actor=MODEL_CLIMATE,
            request_id="req-idem-1",
        )
        assert first.out_of_scope is True

        again = await service.submit_agent_setpoint(
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=26.0, reason="out of scope"),
            actor=MODEL_CLIMATE,
            request_id="req-idem-1",
        )
        assert again.request_id == first.request_id
        assert again.out_of_scope is True
        assert again.applied_value == pytest.approx(26.0)

        # Mismatched value, reason, actor, or right_number all raise request_id_reused!
        for bad_kwargs in (
            {
                "right_number": right.number,
                "target": SetpointTarget(
                    variable="air.temperature", value=24.0, reason="out of scope"
                ),
                "actor": MODEL_CLIMATE,
            },
            {
                "right_number": right.number,
                "target": SetpointTarget(
                    variable="air.temperature", value=26.0, reason="different"
                ),
                "actor": MODEL_CLIMATE,
            },
            {
                "right_number": right.number + 99,
                "target": SetpointTarget(
                    variable="air.temperature", value=26.0, reason="out of scope"
                ),
                "actor": MODEL_CLIMATE,
            },
            {
                "right_number": right.number,
                "target": SetpointTarget(
                    variable="air.temperature", value=26.0, reason="out of scope"
                ),
                "actor": MODEL_OTHER,
            },
        ):
            with pytest.raises(Denied) as exc:
                await service.submit_agent_setpoint(
                    driver=driver, request_id="req-idem-1", **bad_kwargs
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
            for _ in range(20):
                if ledger.agent_write("req-queued-1") is not None:
                    break
                await asyncio.sleep(0.005)
            stored_pending = ledger.agent_write("req-queued-1")
            assert stored_pending is not None and stored_pending.state is ActionState.PENDING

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
        assert stored is not None and stored.state is ActionState.VOID
        rb = await driver.read()
        assert rb.setpoints["air.humidity"] != pytest.approx(64.0)
    finally:
        ledger.db.close()
