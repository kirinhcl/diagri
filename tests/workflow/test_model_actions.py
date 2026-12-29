"""Tests for simulated-chamber autonomy levels, write-ahead model action ledger, 30-min undo
window, 8-item per-project unreviewed cap (including concurrent TOCTOU defense), serialized
operator-signed undo, crash reconciliation (including undo recovery), treatment-factor protocol
deviation annotation, project-ownership isolation, terminal immutability, and operator-only stage
lifecycle enforcement.
"""

from __future__ import annotations

import asyncio

import pytest
from access_support import People

from growbridge.archive.db import Database
from growbridge.archive.models import (
    ActionState,
    AuthorityLevel,
    Treatment,
)
from growbridge.control.ac5_driver import AC5ChamberDriver
from growbridge.control.agent_authority import (
    AgentAuthorityService,
    ChamberAssignment,
    ChamberDelegation,
    VariableSoftBound,
)
from growbridge.control.driver import (
    ApplyReceipt,
    BaseChamberDriver,
    DriverCapabilities,
    DriverReadback,
    SetpointTarget,
)
from growbridge.control.ledger import Ledger as ControlLedger
from growbridge.ports import Actor, Denied
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow.autonomy import ProjectAutonomy
from growbridge.workflow.model_actions import (
    MAX_UNREVIEWED_OUT_OF_SCOPE,
    UNDO_WINDOW_SECONDS,
    ModelActionLedger,
    ModelActionState,
    UndoConflictError,
    match_treatment_factor,
)

MODEL_CLIMATE = Actor(kind="model", id="climate")
OP_ALICE = Actor(kind="operator", id="alice")
OP_BOB = Actor(kind="operator", id="bob")


class SpySimDriver(BaseChamberDriver):
    """Birth-registered simulated wrapper around ``SimulatedChamberDriver`` that lets tests
    inspect the workflow database AT THE EXACT MOMENT ``apply_setpoint`` is called."""

    is_simulated = True

    def __init__(self, inner: SimulatedChamberDriver, on_apply=None) -> None:
        self._inner = inner
        self._on_apply = on_apply

    @property
    def driver_id(self) -> str:
        return self._inner.driver_id

    def capabilities(self) -> DriverCapabilities:
        return self._inner.capabilities()

    def connected(self) -> bool:
        return self._inner.connected()

    async def read(self) -> DriverReadback:
        return await self._inner.read()

    async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt:
        if self._on_apply is not None:
            res = self._on_apply(target)
            if asyncio.iscoroutine(res):
                await res
        return await self._inner.apply_setpoint(target)


def _setup_stack(tmp_path, *, project_owner_check=None):
    clock = FakeClock(1_700_000_000.0)
    ctrl_db = Database(tmp_path / "control.sqlite3")
    wf_db = Database(tmp_path / "workflow.sqlite3")
    ctrl_ledger = ControlLedger(ctrl_db)
    flags = {"proj-1": True, "proj-2": True}
    authority = AgentAuthorityService(
        ctrl_ledger,
        clock,
        autonomy_check=lambda pid: flags.get(pid, False),
        project_owner_check=project_owner_check,
    )
    authority.assign_chamber(ChamberAssignment(device_id="SIM-01", project_id="proj-1"))
    authority.assign_chamber(ChamberAssignment(device_id="SIM-02", project_id="proj-2"))
    actions = ModelActionLedger(
        wf_db,
        clock,
        autonomy_check=lambda pid: flags.get(pid, False),
        project_owner_check=project_owner_check,
    )
    return clock, ctrl_db, wf_db, ctrl_ledger, authority, actions, flags


def _delegation(
    project_id: str = "proj-1",
    device_id: str = "SIM-01",
    *,
    humidity_max_changes: int | None = None,
) -> ChamberDelegation:
    return ChamberDelegation(
        project_id=project_id,
        device_id=device_id,
        authority_level=AuthorityLevel.L2,
        soft_bounds={
            "air.temperature": VariableSoftBound(
                variable="air.temperature", soft_min=20.0, soft_max=24.0
            ),
            "air.humidity": VariableSoftBound(
                variable="air.humidity",
                soft_min=55.0,
                soft_max=65.0,
                max_changes_per_hour=humidity_max_changes,
            ),
            "air.co2": VariableSoftBound(variable="air.co2", soft_min=600.0, soft_max=900.0),
            "light.ppfd": VariableSoftBound(variable="light.ppfd", soft_min=200.0, soft_max=350.0),
        },
    )


# --- 1. Simulated autonomy level in ProjectAutonomy -------------------------------------------


def test_project_autonomy_sim_level_defaults_to_l2_and_forbids_l3(world) -> None:
    people = People(world)
    people.design()
    autonomy = ProjectAutonomy(
        world.db,
        world.clock,
        people.access,
        lambda _name: True,
        lambda: world.control.recovery_number(),
    )

    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L0

    autonomy.switch(world.project_id, people.alice, 14)
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L2

    level = autonomy.set_sim_level(world.project_id, people.alice, AuthorityLevel.L1)
    assert level is AuthorityLevel.L1
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L1

    assert autonomy.set_sim_level(world.project_id, people.alice, "L0") is AuthorityLevel.L0
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L0

    assert autonomy.set_sim_level(world.project_id, people.alice, "L2") is AuthorityLevel.L2
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L2

    with pytest.raises(Denied) as exc:
        autonomy.set_sim_level(world.project_id, people.alice, "L3")
    assert exc.value.code == "model_role"

    with pytest.raises(Denied) as exc:
        autonomy.set_sim_level(world.project_id, MODEL_CLIMATE, AuthorityLevel.L2)
    assert exc.value.code == "model_role"

    autonomy.switch(world.project_id, people.alice, None)
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L0


# --- 2. Write-ahead intent persisted BEFORE device write --------------------------------------


@pytest.mark.asyncio
async def test_write_ahead_intent_persisted_before_device_write(tmp_path) -> None:
    """Safety reviewer criterion #5: pending intent MUST be on disk before driver.apply_setpoint."""
    clock, ctrl_db, wf_db, _, authority, actions, _ = _setup_stack(tmp_path)
    try:
        inner = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, sensor_noise=False)
        observed_before_write: list[dict] = []

        def inspect_db_on_apply(target: SetpointTarget) -> None:
            pending = actions.pending_actions()
            assert len(pending) == 1
            row = pending[0]
            # Verify immutable model provenance was attached to target.metadata!
            assert target.metadata["right_kind"] == "agent"
            assert target.metadata["actor_kind"] == "model"
            assert target.metadata["agent_role"] == "climate"
            observed_before_write.append(
                {
                    "action_id": row.action_id,
                    "state": row.state,
                    "previous_value": row.previous_value,
                    "target_value": row.target_value,
                    "reason": row.reason,
                    "out_of_scope": row.out_of_scope,
                    "is_treatment_factor": row.is_treatment_factor,
                }
            )

        spy_driver = SpySimDriver(inner, on_apply=inspect_db_on_apply)
        right = authority.grant_agent_right(
            driver=spy_driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_delegation(),
            expires_at=clock.now() + 3600,
            role_holds_chamber_right=True,
        )

        result = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right.number,
            driver=spy_driver,
            target=SetpointTarget(
                variable="air.temperature", value=25.5, reason="stabilize canopy temp"
            ),
            actor=MODEL_CLIMATE,
            task_id="task-1",
            run_id="run-1",
            round_id="round-1",
            stage_id="stage-1",
        )

        assert len(observed_before_write) == 1
        snap = observed_before_write[0]
        assert snap["state"] is ModelActionState.PENDING
        assert snap["previous_value"] == pytest.approx(22.0)
        assert snap["target_value"] == pytest.approx(25.5)
        assert snap["reason"] == "stabilize canopy temp"
        assert snap["out_of_scope"] is True

        assert result.action.action_id == snap["action_id"]
        assert result.action.state is ModelActionState.APPLIED
        assert result.action.applied_value == pytest.approx(25.5)
        assert result.within_undo_window is True
        event_names = [e["event"] for e in actions.events(result.action.action_id)]
        assert event_names == ["intent_recorded", "receipt_applied"]
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 3. Crash reconciliation of pending intents (including undo crash recovery) ---------------


@pytest.mark.asyncio
async def test_crash_reconciliation_handles_absent_maybe_sent_confirmed_and_undo(tmp_path) -> None:
    clock, ctrl_db, wf_db, ctrl_ledger, authority, actions, _ = _setup_stack(tmp_path)
    try:
        # Case A: crash between Step 1 (workflow pending) and Step 2 (nothing in control ledger)
        p_absent = actions.record_pending_intent(
            project_id="proj-1",
            role="climate",
            task_id="t1",
            run_id="r1",
            device_id="SIM-01",
            variable="air.temperature",
            previous_value=22.0,
            target_value=26.0,
            reason="crash before control",
            authority_level=AuthorityLevel.L2,
            out_of_scope=True,
            is_treatment_factor=False,
        )

        # Case B: crash while control write was MAYBE_SENT (must become UNKNOWN, NEVER replayed)
        p_maybe = actions.record_pending_intent(
            project_id="proj-1",
            role="climate",
            task_id="t2",
            run_id="r1",
            device_id="SIM-01",
            variable="air.humidity",
            previous_value=60.0,
            target_value=68.0,
            reason="crash mid-send",
            authority_level=AuthorityLevel.L2,
            out_of_scope=True,
            is_treatment_factor=False,
        )
        with ctrl_ledger.transaction():
            ctrl_ledger.insert_agent_write(
                request_id=p_maybe.control_request_id,
                model_action_id=p_maybe.action_id,
                right_number=1,
                device_id="SIM-01",
                project_id="proj-1",
                variable="air.humidity",
                previous_value=60.0,
                requested_value=68.0,
                state=ActionState.MAYBE_SENT,
                actor_kind="model",
                actor_id="climate",
                created_at=clock.now(),
            )

        # Case C: crash after control CONFIRMED (before Step 3 updated workflow) + treatment factor
        p_confirmed = actions.record_pending_intent(
            project_id="proj-1",
            role="climate",
            task_id="t3",
            run_id="r1",
            device_id="SIM-01",
            variable="light.ppfd",
            previous_value=300.0,
            target_value=420.0,
            reason="crash after confirmed write",
            authority_level=AuthorityLevel.L2,
            out_of_scope=True,
            is_treatment_factor=True,
            treatment_factor_name="ppfd",
            round_id="round-crash",
            stage_id="stage-crash",
        )
        with ctrl_ledger.transaction():
            ctrl_ledger.insert_agent_write(
                request_id=p_confirmed.control_request_id,
                model_action_id=p_confirmed.action_id,
                right_number=1,
                device_id="SIM-01",
                project_id="proj-1",
                variable="light.ppfd",
                previous_value=300.0,
                requested_value=420.0,
                state=ActionState.CONFIRMED,
                actor_kind="model",
                actor_id="climate",
                created_at=clock.now(),
                out_of_scope=True,
            )
            ctrl_ledger.update_agent_write(
                p_confirmed.control_request_id,
                state=ActionState.CONFIRMED,
                applied_value=420.0,
                settled_at=clock.now(),
            )

        # Case D: crash during undo after control CONFIRMED undo write
        orig = actions.record_pending_intent(
            project_id="proj-1",
            role="climate",
            task_id="t4",
            run_id="r1",
            device_id="SIM-01",
            variable="air.co2",
            previous_value=800.0,
            target_value=950.0,
            reason="orig before undo crash",
            authority_level=AuthorityLevel.L2,
            out_of_scope=True,
            is_treatment_factor=False,
        )
        actions.finalize_receipt(
            orig.action_id, state=ModelActionState.APPLIED, applied_value=950.0
        )
        with wf_db.transaction():
            wf_db.execute(
                "INSERT INTO model_actions("
                " action_id, created_at, project_id, role, kind, device_id, target_key,"
                " previous_value, target_value, reason, state, review_state, control_request_id,"
                " right_number, signed_by_operator, reverts_action_id"
                ") VALUES (?, ?, 'proj-1', 'operator:alice', 'undo', 'SIM-01', 'air.co2',"
                " 950.0, 800.0, 'crash undo', 'pending', 'not_required', 'undo-req-crash',"
                " 0, 'alice', ?)",
                ("mact-undo-crash", clock.now(), orig.action_id),
            )
        with ctrl_ledger.transaction():
            ctrl_ledger.insert_agent_write(
                request_id="undo-req-crash",
                model_action_id="mact-undo-crash",
                right_number=0,
                device_id="SIM-01",
                project_id="proj-1",
                variable="air.co2",
                previous_value=950.0,
                requested_value=800.0,
                state=ActionState.CONFIRMED,
                actor_kind="operator",
                actor_id="alice",
                created_at=clock.now(),
            )
            ctrl_ledger.update_agent_write(
                "undo-req-crash",
                state=ActionState.CONFIRMED,
                applied_value=800.0,
                settled_at=clock.now(),
            )

        reconciled = actions.reconcile_pending(ctrl_ledger)
        assert len(reconciled) == 4
        assert actions.pending_actions() == []

        a_row = actions.get(p_absent.action_id)
        assert a_row is not None and a_row.state is ModelActionState.REJECTED
        assert a_row.review_state == "not_required"

        b_row = actions.get(p_maybe.action_id)
        assert b_row is not None and b_row.state is ModelActionState.UNKNOWN
        ctrl_b = ctrl_ledger.agent_write(p_maybe.control_request_id)
        assert ctrl_b is not None and ctrl_b.state is ActionState.UNKNOWN

        c_row = actions.get(p_confirmed.action_id)
        assert c_row is not None and c_row.state is ModelActionState.APPLIED
        assert c_row.applied_value == pytest.approx(420.0)
        assert c_row.protocol_deviation_id is not None
        assert actions.round_conclusion_label("round-crash") == "exploratory"

        # Case D: reconciled undo settled BOTH undo row AND original action's reverted state!
        d_undo = actions.get("mact-undo-crash")
        d_orig = actions.get(orig.action_id)
        assert d_undo is not None and d_undo.state is ModelActionState.APPLIED
        assert d_orig is not None and d_orig.review_state == "reverted"
        assert d_orig.reverted_by_action_id == "mact-undo-crash"
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 4. 8-item cap + concurrent out_of_scope TOCTOU defense & stale previous_value sync -------


@pytest.mark.asyncio
async def test_unreviewed_out_of_scope_cap_blocks_9th_and_concurrent_toctou_flip(tmp_path) -> None:
    clock, ctrl_db, wf_db, _, authority, actions, _ = _setup_stack(tmp_path)
    try:
        driver1 = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, sensor_noise=False)
        driver2 = SimulatedChamberDriver(chamber_id="SIM-02", clock=clock, sensor_noise=False)
        right1 = authority.grant_agent_right(
            driver=driver1,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_delegation("proj-1", "SIM-01", humidity_max_changes=1),
            expires_at=clock.now() + 20 * 3600,
            role_holds_chamber_right=True,
        )
        right2 = authority.grant_agent_right(
            driver=driver2,
            project_id="proj-2",
            agent_role="climate",
            run_id="run-2",
            delegation=_delegation("proj-2", "SIM-02"),
            expires_at=clock.now() + 20 * 3600,
            role_holds_chamber_right=True,
        )

        # Perform 8 unreviewed out-of-scope L2 edits on proj-1
        created_ids: list[str] = []
        for idx in range(MAX_UNREVIEWED_OUT_OF_SCOPE):
            target_val = 25.0 + (0.2 if idx % 2 == 0 else 0.4)
            res = await actions.execute_agent_setpoint(
                authority=authority,
                right_number=right1.number,
                driver=driver1,
                target=SetpointTarget(
                    variable="air.temperature",
                    value=target_val,
                    reason=f"out-of-scope edit #{idx + 1}",
                ),
                actor=MODEL_CLIMATE,
                task_id=f"task-{idx}",
                run_id="run-1",
            )
            assert res.action.out_of_scope is True
            assert res.action.state is ModelActionState.APPLIED
            created_ids.append(res.action.action_id)
            clock.advance(3700.0)

        assert actions.unreviewed_out_of_scope_count("proj-1") == 8
        assert actions.out_of_scope_paused("proj-1") is True

        # 9th sequential out-of-scope edit MUST be refused!
        with pytest.raises(Denied) as exc:
            await actions.execute_agent_setpoint(
                authority=authority,
                right_number=right1.number,
                driver=driver1,
                target=SetpointTarget(
                    variable="air.temperature", value=25.6, reason="9th out-of-scope edit"
                ),
                actor=MODEL_CLIMATE,
                task_id="task-9",
                run_id="run-1",
            )
        assert exc.value.code == "quota"
        assert exc.value.reason == "quota_proposal_limit"

        # TOCTOU TEST: humidity max_changes_per_hour=1, cap ALREADY at 8.
        # Two concurrent in-scope humidity edits pass pre-gate with out_of_scope=False.
        # T1 succeeds (in-scope), flipping recent_count -> 1 so T2 becomes out_of_scope=True
        # INSIDE the gate -> T2 MUST be refused with quota_proposal_limit!
        t1_entered = asyncio.Event()
        release_t1 = asyncio.Event()
        first_call = True

        async def pause_first(_target: SetpointTarget) -> None:
            nonlocal first_call
            if first_call:
                first_call = False
                t1_entered.set()
                await release_t1.wait()

        gated_driver = SpySimDriver(driver1, on_apply=pause_first)
        t1 = asyncio.create_task(
            actions.execute_agent_setpoint(
                authority=authority,
                right_number=right1.number,
                driver=gated_driver,
                target=SetpointTarget(variable="air.humidity", value=61.0, reason="concurrent 1"),
                actor=MODEL_CLIMATE,
                task_id="task-toctou-1",
                run_id="run-1",
            )
        )
        await t1_entered.wait()
        t2 = asyncio.create_task(
            actions.execute_agent_setpoint(
                authority=authority,
                right_number=right1.number,
                driver=gated_driver,
                target=SetpointTarget(variable="air.humidity", value=62.0, reason="concurrent 2"),
                actor=MODEL_CLIMATE,
                task_id="task-toctou-2",
                run_id="run-1",
            )
        )
        await asyncio.sleep(0.01)
        release_t1.set()

        r_t1 = await t1
        assert r_t1.action.state is ModelActionState.APPLIED
        assert r_t1.action.out_of_scope is False

        with pytest.raises(Denied) as exc:
            await t2
        assert exc.value.code == "quota"
        assert exc.value.reason == "quota_proposal_limit"
        assert actions.unreviewed_out_of_scope_count("proj-1") == 8

        # Separate project proj-2 is NOT affected by proj-1's cap!
        other_proj = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right2.number,
            driver=driver2,
            target=SetpointTarget(
                variable="air.temperature", value=25.5, reason="proj-2 out-of-scope"
            ),
            actor=MODEL_CLIMATE,
            task_id="task-p2",
            run_id="run-2",
        )
        assert other_proj.action.state is ModelActionState.APPLIED

        # Review 1 item -> drops to 7 unreviewed. Now run a concurrent pair where T4 flips
        # out_of_scope=True AND previous_value changed while queued -> BOTH must sync!
        reviewed = actions.review_action(created_ids[0], OP_ALICE, "approve", note="looks fine")
        assert reviewed.review_state == "approved"
        assert actions.unreviewed_out_of_scope_count("proj-1") == 7

        clock.advance(3700.0)
        t3_entered = asyncio.Event()
        release_t3 = asyncio.Event()
        first_call2 = True

        async def pause_t3(_target: SetpointTarget) -> None:
            nonlocal first_call2
            if first_call2:
                first_call2 = False
                t3_entered.set()
                await release_t3.wait()

        gated2 = SpySimDriver(driver1, on_apply=pause_t3)
        t3 = asyncio.create_task(
            actions.execute_agent_setpoint(
                authority=authority,
                right_number=right1.number,
                driver=gated2,
                target=SetpointTarget(variable="air.humidity", value=63.0, reason="sync 1"),
                actor=MODEL_CLIMATE,
                task_id="task-sync-1",
                run_id="run-1",
            )
        )
        await t3_entered.wait()
        t4 = asyncio.create_task(
            actions.execute_agent_setpoint(
                authority=authority,
                right_number=right1.number,
                driver=gated2,
                target=SetpointTarget(variable="air.humidity", value=64.0, reason="sync 2"),
                actor=MODEL_CLIMATE,
                task_id="task-sync-2",
                run_id="run-1",
            )
        )
        await asyncio.sleep(0.01)
        release_t3.set()
        await t3
        r_t4 = await t4
        assert r_t4.action.state is ModelActionState.APPLIED
        assert r_t4.action.out_of_scope is True
        assert r_t4.action.review_state == "pending_review"
        assert r_t4.action.undo_window_until is not None
        assert r_t4.action.previous_value == pytest.approx(63.0)
        assert actions.unreviewed_out_of_scope_count("proj-1") == 8
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 5. Serialized operator-signed undo, re-undo prevention, exception -> UNKNOWN, AC5 block --


@pytest.mark.asyncio
async def test_operator_signed_undo_serialized_immutable_and_refuses_re_undo_and_ac5(
    tmp_path, settings
) -> None:
    clock, ctrl_db, wf_db, ctrl_ledger, authority, actions, _ = _setup_stack(tmp_path)
    try:
        driver = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, sensor_noise=False)
        right = authority.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_delegation(),
            expires_at=clock.now() + 7200,
            role_holds_chamber_right=True,
        )

        res = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(
                variable="air.temperature", value=24.2, reason="boost afternoon temp"
            ),
            actor=MODEL_CLIMATE,
            task_id="task-1",
            run_id="run-1",
        )
        orig_id = res.action.action_id
        assert res.action.undo_window_until == pytest.approx(
            res.action.created_at + UNDO_WINDOW_SECONDS
        )
        assert len(actions.highlighted_undo_queue("proj-1")) == 1

        clock.advance(29 * 60.0)
        assert len(actions.highlighted_undo_queue("proj-1")) == 1

        # Model actor CANNOT perform undo!
        with pytest.raises(Denied) as exc:
            await actions.undo_action(orig_id, MODEL_CLIMATE, driver, authority=authority)
        assert exc.value.code == "model_role"

        # Real AC5 driver is refused even if its driver_id matches!
        sim_ble = SimulatedTransport()
        bridge = Bridge(settings, lambda _: sim_ble, clock=clock)
        bridge.request_timeout = 0.2
        bridge.readback_interval = 0.01
        await bridge.start()
        try:
            for _ in range(100):
                if bridge.identity:
                    break
                await asyncio.sleep(0.01)
            ac5 = AC5ChamberDriver(bridge, driver_id="SIM-01", clock=clock)
            with pytest.raises(Denied) as exc:
                await actions.undo_action(orig_id, OP_ALICE, ac5, authority=authority)
            assert exc.value.code == "model_role"
            assert [c for c in sim_ble.commands if c["method"] == "setConfigField"] == []
        finally:
            await bridge.stop()

        # External modification triggers UndoConflictError
        await driver.apply_setpoint(
            SetpointTarget(variable="air.temperature", value=24.5, reason="external edit")
        )
        with pytest.raises(UndoConflictError) as conflict:
            await actions.undo_action(orig_id, OP_ALICE, driver, authority=authority, reason="rev")
        assert conflict.value.current_value == pytest.approx(24.5)
        assert conflict.value.expected_value == pytest.approx(24.2)

        # Past 30-min highlight window, force=True succeeds and logs to control_agent_writes
        clock.advance(2 * 60.0)
        assert actions.highlighted_undo_queue("proj-1") == []

        undo_res = await actions.undo_action(
            orig_id, OP_ALICE, driver, authority=authority, reason="revert after check", force=True
        )
        assert undo_res.within_undo_window is False
        assert undo_res.undo_action.kind == "undo"
        assert undo_res.undo_action.signed_by_operator == "alice"
        assert undo_res.undo_action.reverts_action_id == orig_id
        assert undo_res.undo_action.control_request_id is not None
        assert undo_res.undo_action.target_value == pytest.approx(22.0)
        assert undo_res.undo_action.state is ModelActionState.APPLIED

        # Control ledger recorded the undo write!
        ctrl_undo = ctrl_ledger.agent_write(undo_res.undo_action.control_request_id)
        assert ctrl_undo is not None
        assert ctrl_undo.state is ActionState.CONFIRMED
        assert ctrl_undo.actor_kind == "operator"
        assert ctrl_undo.actor_id == "alice"

        readback = await driver.read()
        assert readback.setpoints["air.temperature"] == pytest.approx(22.0)

        # Original ledger row preserved immutably; re-undo is strictly refused!
        orig_after = actions.get(orig_id)
        assert orig_after is not None
        assert orig_after.previous_value == pytest.approx(22.0)
        assert orig_after.target_value == pytest.approx(24.2)
        assert orig_after.review_state == "reverted"
        assert orig_after.reverted_by_action_id == undo_res.undo_action.action_id

        with pytest.raises(Denied) as exc:
            await actions.undo_action(
                orig_id, OP_ALICE, driver, authority=authority, reason="re-undo", force=True
            )
        assert exc.value.code == "state"

        # Unexpected exception during undo settles BOTH control and workflow rows to UNKNOWN!
        res2 = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.humidity", value=67.0, reason="oos humidity"),
            actor=MODEL_CLIMATE,
            task_id="task-2",
            run_id="run-1",
        )

        def boom(_target: SetpointTarget) -> None:
            raise RuntimeError("mid-undo transport failure")

        failing_driver = SpySimDriver(driver, on_apply=boom)
        undo_unk = await actions.undo_action(
            res2.action.action_id, OP_ALICE, failing_driver, authority=authority
        )
        assert undo_unk.undo_action.state is ModelActionState.UNKNOWN
        ctrl_unk = ctrl_ledger.agent_write(undo_unk.undo_action.control_request_id)
        assert ctrl_unk is not None and ctrl_unk.state is ActionState.UNKNOWN
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 6. Cross-project ownership, terminal immutability & deviation approval idempotency -------


@pytest.mark.asyncio
async def test_cross_project_ownership_and_terminal_immutability(tmp_path) -> None:
    owners = {"proj-1": "alice", "proj-2": "bob"}

    def check_owner(actor: Actor, project_id: str) -> None:
        if owners.get(project_id) != actor.id:
            raise Denied(
                "not_owner",
                f"{actor.id} does not own {project_id}",
                reason="not_owner",
                params={"project_id": project_id},
            )

    clock, ctrl_db, wf_db, _, authority, actions, _ = _setup_stack(
        tmp_path, project_owner_check=check_owner
    )
    try:
        driver = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, sensor_noise=False)
        right = authority.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_delegation(),
            expires_at=clock.now() + 7200,
            role_holds_chamber_right=True,
        )
        protocol = make_protocol(
            project_id="proj-1",
            treatments=(
                Treatment(id="low", name="Low PPFD", factors={"ppfd": 200.0}),
                Treatment(id="high", name="High PPFD", factors={"ppfd": 400.0}),
            ),
        )
        res = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="light.ppfd", value=380.0, reason="adjust light"),
            actor=MODEL_CLIMATE,
            task_id="task-1",
            run_id="run-1",
            round_id="round-1",
            protocol=protocol,
        )
        assert res.deviation is not None

        # Cross-project operator (bob) is REFUSED on review, undo, and deviation approval!
        with pytest.raises(Denied) as exc:
            actions.review_action(res.action.action_id, OP_BOB, "approve")
        assert exc.value.code == "not_owner"

        with pytest.raises(Denied) as exc:
            await actions.undo_action(res.action.action_id, OP_BOB, driver, authority=authority)
        assert exc.value.code == "not_owner"

        with pytest.raises(Denied) as exc:
            actions.approve_deviation(res.deviation.deviation_id, OP_BOB)
        assert exc.value.code == "not_owner"

        # Terminal finalize_receipt cannot overwrite an already-APPLIED action!
        with pytest.raises(Denied) as exc:
            actions.finalize_receipt(res.action.action_id, state=ModelActionState.REJECTED)
        assert exc.value.code == "state"

        # Owner approves review -> second review_action cannot overwrite terminal review_state!
        actions.review_action(res.action.action_id, OP_ALICE, "approve", note="ok")
        with pytest.raises(Denied) as exc:
            actions.review_action(res.action.action_id, OP_ALICE, "veto", note="overwrite")
        assert exc.value.code == "state"

        # Approving a deviation twice is idempotent and appends only ONE deviation_approved event!
        actions.approve_deviation(res.deviation.deviation_id, OP_ALICE, note="first")
        actions.approve_deviation(res.deviation.deviation_id, OP_ALICE, note="second")
        dev_events = [
            e for e in actions.events(res.action.action_id) if e["event"] == "deviation_approved"
        ]
        assert len(dev_events) == 1
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 7. Treatment factor protocol deviation & exploratory downgrade ---------------------------


@pytest.mark.asyncio
async def test_treatment_factor_triggers_protocol_deviation_and_exploratory_downgrade(
    tmp_path,
) -> None:
    clock, ctrl_db, wf_db, _, authority, actions, _ = _setup_stack(tmp_path)
    try:
        driver = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, sensor_noise=False)
        right = authority.grant_agent_right(
            driver=driver,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_delegation(),
            expires_at=clock.now() + 7200,
            role_holds_chamber_right=True,
        )

        protocol = make_protocol(
            project_id="proj-1",
            treatments=(
                Treatment(id="low", name="Low PPFD", factors={"ppfd": 200.0}),
                Treatment(id="high", name="High PPFD", factors={"ppfd": 400.0}),
            ),
        )
        assert match_treatment_factor("light.ppfd", protocol=protocol) == "ppfd"
        assert match_treatment_factor("air.humidity", protocol=protocol) is None

        routine = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.humidity", value=62.0, reason="routine RH tuning"),
            actor=MODEL_CLIMATE,
            task_id="task-rh",
            run_id="run-1",
            round_id="round-1",
            stage_id="stage-1",
            protocol=protocol,
        )
        assert routine.action.is_treatment_factor is False
        assert routine.deviation is None
        assert actions.deviations_for_round("round-1") == []
        assert actions.round_conclusion_label("round-1") == "confirmatory"

        deviating = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(
                variable="light.ppfd", value=320.0, reason="compensate leaf chlorosis"
            ),
            actor=MODEL_CLIMATE,
            task_id="task-ppfd",
            run_id="run-1",
            round_id="round-1",
            stage_id="stage-1",
            protocol=protocol,
        )
        assert deviating.action.is_treatment_factor is True
        assert deviating.deviation is not None
        assert deviating.deviation.factor_name == "ppfd"
        assert deviating.deviation.variable == "light.ppfd"
        assert deviating.deviation.conclusion_label == "exploratory"
        assert any("protocol deviation" in w for w in deviating.warnings)
        assert actions.round_conclusion_label("round-1") == "exploratory"
        assert len(actions.deviations_for_round("round-1")) == 1

        with pytest.raises(Denied) as exc:
            actions.approve_deviation(deviating.deviation.deviation_id, MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        approved = actions.approve_deviation(
            deviating.deviation.deviation_id, OP_ALICE, note="accepted for analysis"
        )
        assert approved.approved_by == "alice"
        assert actions.round_conclusion_label("round-1") == "confirmatory"
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 8. Stage lifecycle still refuses model actors even with L2 autonomy ON -------------------


@pytest.mark.asyncio
async def test_stage_lifecycle_still_refuses_model_actors_with_sim_l2_autonomy_on(world) -> None:
    """D-sim-ai-setpoint-autonomy rule 3: stage lifecycle controls remain operator-only."""
    people = People(world)
    people.design()
    autonomy = ProjectAutonomy(
        world.db,
        world.clock,
        people.access,
        lambda _name: True,
        lambda: world.control.recovery_number(),
    )
    world.svc.autonomy = autonomy
    autonomy.switch(world.project_id, people.alice, 14)
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L2

    stage_id = people.pending("stage-1")

    with pytest.raises(Denied) as exc:
        world.svc.approve(stage_id, MODEL_CLIMATE)
    assert exc.value.code == "model_role"

    world.svc.approve(stage_id, people.alice)

    with pytest.raises(Denied) as exc:
        await world.svc.start_stage(stage_id, MODEL_CLIMATE)
    assert exc.value.code == "model_role"

    await world.svc.start_stage(stage_id, people.alice)

    with pytest.raises(Denied) as exc:
        await world.svc.pause_stage(stage_id, MODEL_CLIMATE, "ai pause")
    assert exc.value.code == "model_role"

    with pytest.raises(Denied) as exc:
        await world.svc.switch_run_sheet(stage_id, world.sheet(stage_id, version=2), MODEL_CLIMATE)
    assert exc.value.code == "model_role"

    with pytest.raises(Denied) as exc:
        await world.svc.stop_stage(stage_id, MODEL_CLIMATE)
    assert exc.value.code == "model_role"

    await world.svc.pause_stage(stage_id, people.alice, "operator pause")
    with pytest.raises(Denied) as exc:
        await world.svc.resume_stage(stage_id, MODEL_CLIMATE)
    assert exc.value.code == "model_role"
