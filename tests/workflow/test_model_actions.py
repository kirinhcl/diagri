"""Tests for simulated-chamber autonomy levels, write-ahead model action ledger, 30-min undo
window, 8-item per-project unreviewed cap, operator-signed undo, crash reconciliation,
treatment-factor protocol deviation annotation, and operator-only stage lifecycle enforcement.
"""

from __future__ import annotations

import pytest
from access_support import People

from growbridge.archive.db import Database
from growbridge.archive.models import (
    ActionState,
    AuthorityLevel,
    Treatment,
)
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
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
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
            self._on_apply(target)
        return await self._inner.apply_setpoint(target)


def _setup_stack(tmp_path):
    clock = FakeClock(1_700_000_000.0)
    ctrl_db = Database(tmp_path / "control.sqlite3")
    wf_db = Database(tmp_path / "workflow.sqlite3")
    ctrl_ledger = ControlLedger(ctrl_db)
    flags = {"proj-1": True, "proj-2": True}
    authority = AgentAuthorityService(
        ctrl_ledger,
        clock,
        autonomy_check=lambda pid: flags.get(pid, False),
    )
    authority.assign_chamber(ChamberAssignment(device_id="SIM-01", project_id="proj-1"))
    authority.assign_chamber(ChamberAssignment(device_id="SIM-02", project_id="proj-2"))
    actions = ModelActionLedger(
        wf_db,
        clock,
        autonomy_check=lambda pid: flags.get(pid, False),
    )
    return clock, ctrl_db, wf_db, ctrl_ledger, authority, actions, flags


def _delegation(project_id: str = "proj-1", device_id: str = "SIM-01") -> ChamberDelegation:
    return ChamberDelegation(
        project_id=project_id,
        device_id=device_id,
        authority_level=AuthorityLevel.L2,
        soft_bounds={
            "air.temperature": VariableSoftBound(
                variable="air.temperature", soft_min=20.0, soft_max=24.0
            ),
            "air.humidity": VariableSoftBound(
                variable="air.humidity", soft_min=55.0, soft_max=65.0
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

    # Switch OFF -> effective sim_level is L0
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L0

    # Switch ON -> defaults to L2 per D-sim-ai-setpoint-autonomy
    autonomy.switch(world.project_id, people.alice, 14)
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L2

    # Owner can downgrade to L1 or L0 and restore L2
    level = autonomy.set_sim_level(world.project_id, people.alice, AuthorityLevel.L1)
    assert level is AuthorityLevel.L1
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L1

    assert autonomy.set_sim_level(world.project_id, people.alice, "L0") is AuthorityLevel.L0
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L0

    assert autonomy.set_sim_level(world.project_id, people.alice, "L2") is AuthorityLevel.L2
    assert autonomy.sim_level(world.project_id) is AuthorityLevel.L2

    # L3 is strictly forbidden
    with pytest.raises(Denied) as exc:
        autonomy.set_sim_level(world.project_id, people.alice, "L3")
    assert exc.value.code == "model_role"

    # Model actor cannot change level
    with pytest.raises(Denied) as exc:
        autonomy.set_sim_level(world.project_id, MODEL_CLIMATE, AuthorityLevel.L2)
    assert exc.value.code == "model_role"

    # Switching autonomy off drops effective level back to L0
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


# --- 3. Crash reconciliation of pending intents -----------------------------------------------


@pytest.mark.asyncio
async def test_crash_reconciliation_handles_absent_maybe_sent_and_confirmed(tmp_path) -> None:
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
            )
            ctrl_ledger.update_agent_write(
                p_confirmed.control_request_id,
                state=ActionState.CONFIRMED,
                applied_value=420.0,
                settled_at=clock.now(),
            )

        reconciled = actions.reconcile_pending(ctrl_ledger)
        assert len(reconciled) == 3
        assert actions.pending_actions() == []

        a_row = actions.get(p_absent.action_id)
        assert a_row is not None and a_row.state is ModelActionState.REJECTED
        assert a_row.review_state == "not_required"

        b_row = actions.get(p_maybe.action_id)
        assert b_row is not None and b_row.state is ModelActionState.UNKNOWN
        ctrl_b = ctrl_ledger.agent_write(p_maybe.control_request_id)
        assert ctrl_b is not None and ctrl_b["state"] is ActionState.UNKNOWN

        c_row = actions.get(p_confirmed.action_id)
        assert c_row is not None and c_row.state is ModelActionState.APPLIED
        assert c_row.applied_value == pytest.approx(420.0)
        assert c_row.protocol_deviation_id is not None
        assert actions.round_conclusion_label("round-crash") == "exploratory"
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 4. 30-minute undo window & 8-item per-project unreviewed out-of-scope cap ----------------


@pytest.mark.asyncio
async def test_unreviewed_out_of_scope_cap_blocks_9th_and_resumes_after_review(tmp_path) -> None:
    clock, ctrl_db, wf_db, _, authority, actions, _ = _setup_stack(tmp_path)
    try:
        driver1 = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, sensor_noise=False)
        driver2 = SimulatedChamberDriver(chamber_id="SIM-02", clock=clock, sensor_noise=False)
        right1 = authority.grant_agent_right(
            driver=driver1,
            project_id="proj-1",
            agent_role="climate",
            run_id="run-1",
            delegation=_delegation("proj-1", "SIM-01"),
            expires_at=clock.now() + 20 * 3600,
        )
        right2 = authority.grant_agent_right(
            driver=driver2,
            project_id="proj-2",
            agent_role="climate",
            run_id="run-2",
            delegation=_delegation("proj-2", "SIM-02"),
            expires_at=clock.now() + 20 * 3600,
        )

        # Perform 8 unreviewed out-of-scope L2 edits on proj-1 (advance 1h each to respect rate cap)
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

        # 9th unreviewed out-of-scope edit MUST be refused!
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

        # In-scope edit on proj-1 STILL succeeds despite out-of-scope pause!
        in_scope = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right1.number,
            driver=driver1,
            target=SetpointTarget(variable="air.humidity", value=60.0, reason="in-scope tune"),
            actor=MODEL_CLIMATE,
            task_id="task-in-scope",
            run_id="run-1",
        )
        assert in_scope.action.state is ModelActionState.APPLIED
        assert in_scope.action.out_of_scope is False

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

        # Model actor cannot review actions to bypass the cap!
        with pytest.raises(Denied) as exc:
            actions.review_action(created_ids[0], MODEL_CLIMATE, "approve")
        assert exc.value.code == "model_role"

        # Operator reviews 1 item -> unreviewed count drops to 7 -> 9th edit now succeeds!
        reviewed = actions.review_action(created_ids[0], OP_ALICE, "approve", note="looks fine")
        assert reviewed.review_state == "approved"
        assert reviewed.reviewed_by == "alice"
        assert actions.unreviewed_out_of_scope_count("proj-1") == 7

        ninth = await actions.execute_agent_setpoint(
            authority=authority,
            right_number=right1.number,
            driver=driver1,
            target=SetpointTarget(
                variable="air.temperature", value=25.6, reason="9th after review"
            ),
            actor=MODEL_CLIMATE,
            task_id="task-9-retry",
            run_id="run-1",
        )
        assert ninth.action.state is ModelActionState.APPLIED
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 5. Operator-signed one-click undo & 30-min window & conflict detection -------------------


@pytest.mark.asyncio
async def test_operator_signed_undo_preserves_history_and_detects_conflicts(tmp_path) -> None:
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
        )

        # AI makes an out-of-scope edit: 22.0 -> 24.2 (soft_max=24.0, within 5°C/h rate cap)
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

        # 29 minutes later: still inside 30-min highlight window
        clock.advance(29 * 60.0)
        assert len(actions.highlighted_undo_queue("proj-1")) == 1

        # Model actor CANNOT perform undo!
        with pytest.raises(Denied) as exc:
            await actions.undo_action(orig_id, MODEL_CLIMATE, driver)
        assert exc.value.code == "model_role"

        # If chamber value changed externally since AI edit, direct undo raises UndoConflictError
        await driver.apply_setpoint(
            SetpointTarget(variable="air.temperature", value=24.5, reason="external edit")
        )
        with pytest.raises(UndoConflictError) as conflict:
            await actions.undo_action(orig_id, OP_ALICE, driver, reason="revert")
        assert conflict.value.current_value == pytest.approx(24.5)
        assert conflict.value.expected_value == pytest.approx(24.2)

        # Advance past 30-min window: no longer highlighted, but operator can still force-undo!
        clock.advance(2 * 60.0)
        assert actions.highlighted_undo_queue("proj-1") == []

        undo_res = await actions.undo_action(
            orig_id, OP_ALICE, driver, reason="revert after check", force=True
        )
        assert undo_res.within_undo_window is False
        assert undo_res.undo_action.kind == "undo"
        assert undo_res.undo_action.signed_by_operator == "alice"
        assert undo_res.undo_action.reverts_action_id == orig_id
        assert undo_res.undo_action.target_value == pytest.approx(22.0)
        assert undo_res.undo_action.state is ModelActionState.APPLIED

        # Chamber setpoint is back to 22.0°C
        readback = await driver.read()
        assert readback.setpoints["air.temperature"] == pytest.approx(22.0)

        # Original ledger row was NOT deleted or mutated in its historical fields!
        orig_after = actions.get(orig_id)
        assert orig_after is not None
        assert orig_after.previous_value == pytest.approx(22.0)
        assert orig_after.target_value == pytest.approx(24.2)
        assert orig_after.reason == "boost afternoon temp"
        assert orig_after.role == "climate"
        assert orig_after.review_state == "reverted"
        assert orig_after.reverted_by_action_id == undo_res.undo_action.action_id
        assert actions.unreviewed_out_of_scope_count("proj-1") == 0
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 6. Treatment factor protocol deviation & exploratory downgrade ---------------------------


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
        )

        # Protocol whose treatment factor is light PPFD only (NOT humidity)
        protocol = make_protocol(
            project_id="proj-1",
            treatments=(
                Treatment(id="low", name="Low PPFD", factors={"ppfd": 200.0}),
                Treatment(id="high", name="High PPFD", factors={"ppfd": 400.0}),
            ),
        )
        assert match_treatment_factor("light.ppfd", protocol=protocol) == "ppfd"
        assert match_treatment_factor("air.humidity", protocol=protocol) is None

        # Routine non-treatment-factor adjustment (air.humidity) -> NO protocol deviation!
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

        # AI modifies treatment factor (light.ppfd) -> mandatory ProtocolDeviation + exploratory!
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

        # Model cannot self-approve a protocol deviation!
        with pytest.raises(Denied) as exc:
            actions.approve_deviation(deviating.deviation.deviation_id, MODEL_CLIMATE)
        assert exc.value.code == "model_role"

        # Operator approval clears unapproved deviation and restores confirmatory eligibility.
        approved = actions.approve_deviation(
            deviating.deviation.deviation_id, OP_ALICE, note="accepted for analysis"
        )
        assert approved.approved_by == "alice"
        assert actions.round_conclusion_label("round-1") == "confirmatory"
    finally:
        ctrl_db.close()
        wf_db.close()


# --- 7. Stage lifecycle still refuses model actors even with L2 autonomy ON -------------------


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
