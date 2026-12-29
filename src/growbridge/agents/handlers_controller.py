"""Climate & Environment Controller tool handlers for the ``research-8`` team specification.

Enforces D-sim-ai-setpoint-autonomy and PR #246 §5.6 / §7 safety invariants:
- ``read_chamber_setpoints`` reads live sensor values, setpoints, hard/soft bounds, and takeover
  state strictly for chambers assigned to the running task's project.
- ``propose_or_apply_sim_setpoint`` executes simulated-chamber setpoint writes ONLY through
  ``ModelActionLedger.execute_agent_setpoint`` + ``AgentAuthorityService`` (write-ahead ``pending``
  intent -> 5-condition ``RightKind.AGENT`` issuance + ``is_driver_simulated`` check -> shared
  ``PriorityGate`` driver apply -> receipt settlement + automatic treatment-factor deviation).
- Active stage & protocol resolution is strictly server-authoritative by ``(project_id, device_id)``
  across ``RUNNING``, ``PAUSED``, and ``RECOVERY_CHECK`` stages so model-supplied ``round_id`` or
  ``stage_id`` can never suppress or misattribute a treatment-factor ``ProtocolDeviation``.
- ``AgentWriteRight`` is scoped to the active run and latest delegation policy (never silently
  reused across runs or after delegation downgrades/tightening/removal) and capped by
  ``RunPermit.autonomy_tier`` (L0 refused, L3 forbidden).
- Real hardware drivers (e.g. ``AC5ChamberDriver``) are refused immediately by
  ``is_driver_simulated(driver)`` here, again by ``AgentAuthorityService``, and independently by
  the real transport layer.
- ``CONTROL_TOOLS`` (stage lifecycle controls and direct AC5 actuator commands) remain 100%
  unreachable; ``actuator.pump`` is unconditionally forbidden.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator

from growbridge.agents.handlers_auditor import _inspect as auditor_inspect
from growbridge.agents.handlers_common import (
    Deps,
    ToolInput,
    actor_for,
    bound_permit,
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
from growbridge.agents.tool_gateway import AutonomyTier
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
ACTIVE_STAGE_STATES = (StageState.RUNNING, StageState.PAUSED, StageState.RECOVERY_CHECK)
_LEVEL_ORDER: dict[AuthorityLevel, int] = {
    AuthorityLevel.L0: 0,
    AuthorityLevel.L1: 1,
    AuthorityLevel.L2: 2,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    trimmed = value.strip()
    if not trimmed:
        raise ValueError(f"{field_name} must not be blank or whitespace-only")
    return trimmed


class ReadChamberSetpointsInput(ToolInput):
    device_id: str = Field(min_length=1, max_length=128)

    @field_validator("device_id")
    @classmethod
    def _non_blank_device(cls, value: str) -> str:
        return _strip_non_empty(value, "device_id")


class SimSetpointInput(ToolInput):
    """Validated input for a simulated-chamber L1/L2 setpoint adjustment."""

    device_id: str = Field(min_length=1, max_length=128)
    variable: str = Field(min_length=1, max_length=128)
    value: float = Field(allow_inf_nan=False)
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Concise scientific or operational justification stored in the audit ledger.",
    )
    round_id: str | None = None
    stage_id: str | None = None
    experiment_id: str | None = None

    @field_validator("device_id", "variable", "reason")
    @classmethod
    def _non_blank_required(cls, value: str, info: Any) -> str:
        return _strip_non_empty(value, info.field_name)

    @field_validator("round_id", "stage_id", "experiment_id")
    @classmethod
    def _non_blank_optional(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _strip_non_empty(value, info.field_name)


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
    """Authoritatively resolve ``(round_id, stage_id, experiment_id, protocol)`` for a chamber.

    When ``(project_id, device_id)`` has an active stage (``RUNNING``, ``PAUSED``, or
    ``RECOVERY_CHECK``), server state is strictly authoritative: any conflicting model-supplied
    ``stage_id``, ``round_id``, or ``experiment_id`` is refused with ``Denied("scope")`` so a
    model cannot suppress or misattribute a treatment-factor ``ProtocolDeviation``.
    """
    store = getattr(deps.workflow, "store", None)
    active_row = None
    if store is not None:
        for st in store.stages_in(ACTIVE_STAGE_STATES):
            if st.project_id == project_id and st.device_id == device_id:
                active_row = st
                break

    if active_row is not None:
        if stage_id is not None and stage_id != active_row.stage_id:
            raise Denied(
                "scope",
                f"chamber {device_id} is running stage {active_row.stage_id}; cannot attribute "
                f"setpoint change to stage {stage_id}",
                reason="not_this_stage",
                params={"experiment_id": active_row.experiment_id},
            )
        if round_id is not None and round_id != active_row.round_id:
            raise Denied(
                "scope",
                f"chamber {device_id} is running round {active_row.round_id}; cannot attribute "
                f"setpoint change to round {round_id}",
                reason="not_this_stage",
                params={"experiment_id": active_row.experiment_id},
            )
        if experiment_id is not None and experiment_id != active_row.experiment_id:
            raise Denied(
                "scope",
                f"chamber {device_id} is running experiment {active_row.experiment_id}; cannot "
                f"attribute setpoint change to experiment {experiment_id}",
                reason="not_this_stage",
                params={"experiment_id": active_row.experiment_id},
            )
        eff_round: str | None = active_row.round_id
        eff_stage: str | None = active_row.stage_id
        eff_exp: str | None = active_row.experiment_id
    else:
        eff_round = round_id
        eff_stage = stage_id
        eff_exp = experiment_id
        if eff_stage is not None:
            row = store.stage(eff_stage) if store is not None else None
            if row is None:
                stage_obj = deps.workflow.stage(eff_stage)
                row_device = getattr(stage_obj, "device_id", None)
                row_round = getattr(stage_obj, "round_id", None)
                row_exp = getattr(stage_obj, "experiment_id", "")
            else:
                row_device = row.device_id
                row_round = row.round_id
                row_exp = row.experiment_id
            if row_device is not None and row_device != device_id:
                raise Denied(
                    "scope",
                    f"stage {eff_stage} belongs to chamber {row_device}, not {device_id}",
                    reason="not_this_stage",
                    params={"experiment_id": row_exp},
                )
            if eff_round is not None and row_round is not None and eff_round != row_round:
                raise Denied(
                    "scope",
                    f"stage {eff_stage} belongs to round {row_round}, not {eff_round}",
                    reason="not_this_stage",
                    params={"experiment_id": row_exp},
                )
            if eff_exp is not None and row_exp and eff_exp != row_exp:
                raise Denied(
                    "scope",
                    f"stage {eff_stage} belongs to experiment {row_exp}, not {eff_exp}",
                    reason="not_this_stage",
                    params={"experiment_id": row_exp},
                )
            eff_round = eff_round or row_round
            eff_exp = eff_exp or (row_exp or None)

    protocol = None
    if eff_round is not None and store is not None:
        rnd = store.round(eff_round)
        protocol = store.protocol(rnd.protocol_id, rnd.protocol_version)
    return eff_round, eff_stage, eff_exp, protocol


def _effective_authority_level(
    project_id: str,
    role: str,
    delegation_level: AuthorityLevel,
    permit: Any,
) -> AuthorityLevel:
    """Enforce the stricter of ``delegation.authority_level`` and ``RunPermit.autonomy_tier``."""
    level = delegation_level
    if permit is not None:
        tier = permit.autonomy_tier
        if tier is AutonomyTier.L3 or str(tier) == "L3":
            raise Denied(
                "model_role",
                "L3 stage autonomy is forbidden under D-sim-ai-setpoint-autonomy",
                reason="model_no_controls",
                params={"role": role},
            )
        if tier is AutonomyTier.L0 or str(tier) == "L0":
            raise Denied(
                "state",
                f"run permit autonomy_tier is L0 (suggest-only) for project {project_id}",
                reason="autonomy_off",
                params={"project_id": project_id},
            )
        permit_level = AuthorityLevel(str(tier))
        if _LEVEL_ORDER[permit_level] < _LEVEL_ORDER[level]:
            level = permit_level
    if level is AuthorityLevel.L0:
        raise Denied(
            "state",
            f"effective authority level is L0 (suggest-only) for project {project_id}",
            reason="autonomy_off",
            params={"project_id": project_id},
        )
    return level


def _map_driver_validation_error(err: DriverValidationError) -> Denied:
    """Translate ``DriverValidationError`` accurately to registered ``denial_codes``."""
    if err.code in ("non_finite_value", "not_finite"):
        return Denied(
            "param",
            f"{err.code}: {err.message}",
            reason="param_not_finite",
            params={"field": err.variable},
        )
    if err.code == "hard_min":
        return Denied(
            "param",
            f"{err.code}: {err.message}",
            reason="param_out_of_range",
            params={"field": err.variable, "minimum": err.limit, "maximum": None},
        )
    if err.code in ("unknown_variable", "read_only_variable", "invalid_spectrum"):
        return Denied(
            "param",
            f"{err.code}: {err.message}",
            reason="param_bad_format",
            params={"field": err.variable},
        )
    return Denied(
        "param",
        f"{err.code}: {err.message}",
        reason="param_out_of_range",
        params={"field": err.variable, "minimum": None, "maximum": err.limit},
    )


async def _ensure_agent_right(
    deps: Deps,
    *,
    driver: Any,
    project_id: str,
    role: str,
    run_id: str,
    variable: str,
    holds_chamber_right: bool,
    permit: Any,
) -> Any:
    """Obtain a fresh or exact-matching ``RightKind.AGENT`` for this run & latest delegation.

    Never silently reuses a stale right across runs or after the project owner downgrades
    ``authority_level``, tightens/expands ``soft_bounds``, or removes the delegation.
    """
    if not holds_chamber_right:
        raise Denied(
            "model_role",
            f"role {role!r} does not declare holds_chamber_right=true",
            reason="model_no_controls",
            params={"role": role},
        )

    authority = deps.authority
    device_id = driver.driver_id
    actor = actor_for(role)
    existing = authority.active_agent_right(device_id)
    delegation = _resolve_delegation(deps, project_id, device_id)

    if delegation is None or not delegation.soft_bounds:
        if (
            existing is not None
            and existing.project_id == project_id
            and existing.agent_role == (role)
        ):
            await authority.revoke_agent_right(
                existing.number,
                reason="delegation_removed",
                revoked_by=role,
            )
        raise Denied(
            "scope",
            f"no delegated setpoint scope configured for chamber {device_id} in project "
            f"{project_id}; AI may only suggest until the project owner configures soft bounds",
            reason="right_incomplete",
            params={"right_id": None},
        )

    effective_level = _effective_authority_level(
        project_id, role, delegation.authority_level, permit
    )
    effective_delegation = (
        delegation
        if delegation.authority_level is effective_level
        else delegation.model_copy(update={"authority_level": effective_level})
    )

    if (
        existing is not None
        and existing.project_id == project_id
        and existing.agent_role == role
        and existing.run_id == run_id
        and existing.authority_level is effective_level
        and existing.soft_bounds == effective_delegation.soft_bounds
        and variable in existing.variables
    ):
        return existing

    # Rotate stale right held by the same (project, role) when run or delegation changed.
    if existing is not None and existing.project_id == project_id and existing.agent_role == role:
        await authority.revoke_agent_right(
            existing.number,
            reason="delegation_or_run_updated",
            revoked_by=role,
        )

    caps = driver.capabilities()
    if effective_level is AuthorityLevel.L2:
        writable = [v.key for v in caps.writable_variables() if v.key != "actuator.pump"]
        chosen_vars: tuple[str, ...] = tuple(
            dict.fromkeys([*effective_delegation.soft_bounds, *writable])
        )
    else:
        chosen_vars = tuple(dict.fromkeys([*effective_delegation.soft_bounds]))

    expires_at = float(deps.clock.now()) + DEFAULT_RIGHT_TTL_SECONDS
    return authority.grant_agent_right(
        driver=driver,
        project_id=project_id,
        agent_role=role,
        run_id=run_id,
        delegation=effective_delegation,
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

        active_permit = bound_permit()
        run_id = active_permit.run_id if active_permit is not None else f"run:{task.id}"
        try:
            right = await _ensure_agent_right(
                deps,
                driver=driver,
                project_id=task.project_id,
                role=role,
                run_id=run_id,
                variable=data.variable,
                holds_chamber_right=holds_chamber_right,
                permit=active_permit,
            )
            target = SetpointTarget(
                variable=data.variable,
                value=data.value,
                reason=data.reason,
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
            raise _map_driver_validation_error(err) from None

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
