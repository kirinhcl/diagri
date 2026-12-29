"""Climate & Environment Controller tool handlers for the ``research-8`` team specification.

Enforces D-sim-ai-setpoint-autonomy and PR #246 §5.6 / §7 safety invariants:
- ``read_chamber_setpoints`` reads live sensor values, setpoints, hard/soft bounds, and takeover
  state strictly for chambers assigned to the running task's project.
- ``propose_or_apply_sim_setpoint`` executes simulated-chamber setpoint writes ONLY through
  ``ModelActionLedger.execute_agent_setpoint`` + ``AgentAuthorityService`` (write-ahead ``pending``
  intent -> 5-condition ``RightKind.AGENT`` issuance + ``is_driver_simulated`` check -> shared
  ``PriorityGate`` driver apply -> receipt settlement + automatic treatment-factor deviation).
- Real hardware drivers (e.g. ``AC5ChamberDriver``) are refused immediately by
  ``is_driver_simulated(driver)`` here, again by ``AgentAuthorityService``, and independently by
  the real transport layer.
- ``CONTROL_TOOLS`` (stage lifecycle controls and direct AC5 actuator commands) remain 100%
  unreachable; ``actuator.pump`` is unconditionally forbidden.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from growbridge.agents.handlers_auditor import _inspect as auditor_inspect
from growbridge.agents.handlers_common import (
    Deps,
    ToolInput,
    actor_for,
    bound_task,
    require_chamber_project,
    require_experiment_project,
    require_round_project,
    require_stage_project,
    unavailable,
)
from growbridge.agents.handlers_evidence import query_evidence_tool
from growbridge.agents.handlers_orchestrator import build_orchestrator_tools
from growbridge.agents.handlers_planner import build_planner_tools
from growbridge.agents.handlers_researcher import InspectInput
from growbridge.agents.role_registry import RoleRegistry
from growbridge.agents.tools import Tool
from growbridge.archive.models import AuthorityLevel
from growbridge.ports import Denied
from growbridge.workflow.model_actions import (
    DriverValidationError,
    SetpointTarget,
    is_driver_simulated,
)
from growbridge.workflow.states import StageState

ROLE = "controller"
DEFAULT_RIGHT_TTL_SECONDS = 3600.0
SHARED_ORCHESTRATOR_TOOLS = ("get_project_state", "get_run_status")
SHARED_PLANNER_TOOLS = ("get_device_capabilities",)
SETPOINT_TOOLS: frozenset[str] = frozenset({"propose_or_apply_sim_setpoint"})


class ReadChamberSetpointsInput(ToolInput):
    device_id: str = Field(min_length=1, max_length=128)


class SimSetpointInput(ToolInput):
    """Validated input for a simulated-chamber L1/L2 setpoint adjustment."""

    device_id: str = Field(min_length=1, max_length=128)
    variable: str = Field(min_length=1, max_length=128)
    value: float
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Concise scientific or operational justification stored in the audit ledger.",
    )
    round_id: str | None = None
    stage_id: str | None = None
    experiment_id: str | None = None


def _driver_for(deps: Deps, device_id: str) -> Any:
    drivers = deps.chamber_drivers
    if drivers is None or device_id not in drivers:
        raise Denied(
            "scope",
            f"chamber driver {device_id!r} is not available",
            reason="unknown_device",
            params={"device_id": device_id},
        )
    return drivers[device_id]


def _resolve_delegation(deps: Deps, project_id: str, device_id: str) -> Any:
    delegations = deps.chamber_delegations
    if delegations is None:
        return None
    if callable(delegations):
        return delegations(project_id, device_id)
    if (project_id, device_id) in delegations:
        return delegations[(project_id, device_id)]
    if device_id in delegations:
        candidate = delegations[device_id]
        if getattr(candidate, "project_id", None) == project_id:
            return candidate
    return None


def _active_stage_context(
    deps: Deps,
    project_id: str,
    device_id: str,
    *,
    round_id: str | None,
    stage_id: str | None,
    experiment_id: str | None,
) -> tuple[str | None, str | None, str | None, Any]:
    """Resolve ``(round_id, stage_id, experiment_id, protocol)`` for protocol-deviation checks."""
    store = getattr(deps.workflow, "store", None)
    eff_round = round_id
    eff_stage = stage_id
    eff_exp = experiment_id

    if eff_stage is not None:
        stage = deps.workflow.stage(eff_stage)
        eff_round = eff_round or stage.round_id
        eff_exp = eff_exp or stage.experiment_id
    elif store is not None:
        for st in store.stages_in((StageState.RUNNING, StageState.PAUSED)):
            if st.project_id == project_id and st.device_id == device_id:
                eff_stage = st.stage_id
                eff_round = eff_round or st.round_id
                eff_exp = eff_exp or st.experiment_id
                break

    protocol = None
    if eff_round is not None and store is not None:
        rnd = store.round(eff_round)
        protocol = store.protocol(rnd.protocol_id, rnd.protocol_version)
    return eff_round, eff_stage, eff_exp, protocol


def _ensure_agent_right(
    deps: Deps,
    *,
    driver: Any,
    project_id: str,
    role: str,
    run_id: str,
    variable: str,
    holds_chamber_right: bool,
) -> Any:
    """Reuse an active valid ``RightKind.AGENT`` for this role/project or grant via all 5 rules."""
    authority = deps.authority
    device_id = driver.driver_id
    actor = actor_for(role)
    existing = authority.active_agent_right(device_id)
    if (
        existing is not None
        and existing.project_id == project_id
        and existing.agent_role == role
        and variable in existing.variables
    ):
        return existing

    delegation = _resolve_delegation(deps, project_id, device_id)
    if delegation is None:
        raise Denied(
            "scope",
            f"no delegated setpoint scope configured for chamber {device_id} in project "
            f"{project_id}; AI may only suggest until the project owner configures soft bounds",
            reason="right_incomplete",
            params={"right_id": None},
        )

    caps = driver.capabilities()
    if delegation.authority_level is AuthorityLevel.L2:
        writable = [v.key for v in caps.writable_variables() if v.key != "actuator.pump"]
        chosen_vars: tuple[str, ...] = tuple(dict.fromkeys([*delegation.soft_bounds, *writable]))
    else:
        chosen_vars = tuple(dict.fromkeys([*delegation.soft_bounds]))

    expires_at = float(deps.clock.now()) + DEFAULT_RIGHT_TTL_SECONDS
    return authority.grant_agent_right(
        driver=driver,
        project_id=project_id,
        agent_role=role,
        run_id=run_id,
        delegation=delegation,
        expires_at=expires_at,
        variables=chosen_vars,
        role_holds_chamber_right=holds_chamber_right,
        actor=actor,
    )


def build_controller_tools(
    deps: Deps,
    *,
    registry: RoleRegistry | None = None,
    role: str = ROLE,
    holds_chamber_right: bool = True,
) -> list[Tool]:
    """Build the ``controller`` (climate & environment) role tools."""
    shared_orch = [t for t in build_orchestrator_tools(deps) if t.name in SHARED_ORCHESTRATOR_TOOLS]
    shared_plan = [t for t in build_planner_tools(deps) if t.name in SHARED_PLANNER_TOOLS]

    async def read_chamber_setpoints(data: ReadChamberSetpointsInput) -> dict[str, Any]:
        task = require_chamber_project(deps, data.device_id)
        driver = _driver_for(deps, data.device_id)
        readback = await driver.read()
        caps = driver.capabilities()
        delegation = _resolve_delegation(deps, task.project_id, data.device_id)
        soft_bounds = (
            {key: bound.model_dump(mode="json") for key, bound in delegation.soft_bounds.items()}
            if delegation is not None
            else {}
        )
        return {
            "device_id": data.device_id,
            "profile_id": caps.profile_id,
            "is_simulated": is_driver_simulated(driver),
            "connected": readback.connected,
            "values": dict(readback.values),
            "setpoints": dict(readback.setpoints),
            "writable_variables": [
                {
                    "key": spec.key,
                    "kind": spec.kind,
                    "unit": spec.unit,
                    "hard_min": spec.hard_min,
                    "hard_max": spec.hard_max,
                    "max_step": spec.max_step,
                    "max_change_per_hour": spec.max_change_per_hour,
                }
                for spec in caps.writable_variables()
                if spec.key != "actuator.pump"
            ],
            "authority_level": (
                delegation.authority_level.value if delegation is not None else "L0"
            ),
            "soft_bounds": soft_bounds,
            "taken_over": (
                bool(deps.authority.is_taken_over(data.device_id))
                if deps.authority is not None
                else False
            ),
            "unreviewed_out_of_scope": (
                int(deps.model_actions.unreviewed_out_of_scope_count(task.project_id))
                if deps.model_actions is not None
                else 0
            ),
            "out_of_scope_paused": (
                bool(deps.model_actions.out_of_scope_paused(task.project_id))
                if deps.model_actions is not None
                else False
            ),
        }

    async def propose_or_apply_sim_setpoint(data: SimSetpointInput) -> dict[str, Any]:
        task = require_chamber_project(deps, data.device_id)
        if task.owner_role != role:
            raise Denied(
                "scope",
                f"this run belongs to {task.owner_role!r}, not {role!r}",
                reason="wrong_task_kind",
                params={"task_kind": None},
            )
        if data.round_id is not None:
            require_round_project(deps, data.round_id)
        if data.stage_id is not None:
            require_stage_project(deps, data.stage_id)
        if data.experiment_id is not None:
            require_experiment_project(deps, data.experiment_id)

        if data.variable == "actuator.pump":
            raise Denied(
                "pump_on_forbidden",
                "model setpoint tools may never target actuator.pump",
                reason="pump_on_forbidden",
            )
        if deps.authority is None or deps.model_actions is None:
            unavailable("simulated setpoint authority")

        driver = _driver_for(deps, data.device_id)

        # Gate 1 (fast fail-closed): real hardware is rejected before right issuance.
        if not is_driver_simulated(driver):
            raise Denied(
                "model_role",
                f"model role {role!r} cannot write to real device {data.device_id!r}; "
                "AI setpoint autonomy applies strictly to simulated chambers",
                reason="model_no_controls",
                params={"role": role},
            )

        round_id, stage_id, experiment_id, protocol = _active_stage_context(
            deps,
            task.project_id,
            data.device_id,
            round_id=data.round_id,
            stage_id=data.stage_id,
            experiment_id=data.experiment_id,
        )

        run_id = f"run:{task.id}"
        try:
            right = _ensure_agent_right(
                deps,
                driver=driver,
                project_id=task.project_id,
                role=role,
                run_id=run_id,
                variable=data.variable,
                holds_chamber_right=holds_chamber_right,
            )
            target = SetpointTarget(
                variable=data.variable,
                value=data.value,
                reason=data.reason.strip(),
            )
            result = await deps.model_actions.execute_agent_setpoint(
                authority=deps.authority,
                right_number=right.number,
                driver=driver,
                target=target,
                actor=actor_for(role),
                task_id=task.id,
                run_id=run_id,
                team_spec=deps.team_spec,
                round_id=round_id,
                experiment_id=experiment_id,
                stage_id=stage_id,
                protocol=protocol,
            )
        except DriverValidationError as err:
            raise Denied(
                "param",
                f"{err.code}: {err.message}",
                reason="param_out_of_range",
                params={"field": err.variable, "minimum": None, "maximum": err.limit},
            ) from None

        action = result.action
        return {
            "applied": action.state.value == "applied",
            "action_id": action.action_id,
            "control_request_id": result.receipt.request_id,
            "right_number": result.receipt.right_number,
            "device_id": action.device_id,
            "variable": action.target_key,
            "previous_value": action.previous_value,
            "applied_value": action.applied_value,
            "state": action.state.value,
            "authority_level": result.receipt.authority_level.value,
            "out_of_scope": action.out_of_scope,
            "review_state": action.review_state,
            "within_undo_window": result.within_undo_window,
            "undo_window_until": action.undo_window_until,
            "is_treatment_factor": action.is_treatment_factor,
            "treatment_factor_name": action.treatment_factor_name,
            "protocol_deviation_id": action.protocol_deviation_id,
            "warnings": list(result.warnings),
        }

    def _inspect_stage(data: InspectInput) -> Any:
        bound_task(deps)
        return auditor_inspect(deps, data)

    return [
        *shared_orch,
        *shared_plan,
        Tool(
            "inspect_stage_data",
            "Read-only summary of a started stage's telemetry coverage, gaps, sensor ranges, "
            "and snapshots within your project.",
            InspectInput,
            _inspect_stage,
        ),
        query_evidence_tool(deps),
        Tool(
            "read_chamber_setpoints",
            "Read current sensor readings, active setpoints, hard/soft bounds, human-takeover "
            "status, and unreviewed out-of-scope quota for one chamber assigned to this project.",
            ReadChamberSetpointsInput,
            read_chamber_setpoints,
        ),
        Tool(
            "propose_or_apply_sim_setpoint",
            "Adjust a climate or lighting setpoint on a SIMULATED chamber assigned to this project "
            "via write-ahead ModelActionLedger + AgentAuthorityService (L1/L2). Refused on real "
            "hardware, under human takeover, beyond hard bounds/rate caps, or once 8 unreviewed "
            "out-of-scope edits are pending. Modifying a treatment factor automatically records a "
            "protocol deviation and marks the round exploratory.",
            SimSetpointInput,
            propose_or_apply_sim_setpoint,
            writes=True,
        ),
    ]
