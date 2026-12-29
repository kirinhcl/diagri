"""Simulated-chamber AI setpoint authority, 5-condition issuance, priority arbitration, and
atomic human-takeover revocation (D-sim-ai-setpoint-autonomy & PR #246 §5.6 / §7).

Safety invariants enforced unconditionally here:
1. ``RightKind.AGENT`` may ONLY be issued for drivers where ``is_driver_simulated(driver)`` is
   ``True`` (birth-time class/instance registry in ``control/driver.py``; never configurable).
2. Issuance requires ALL 5 conditions in one atomic transaction:
   (a) simulated driver;
   (b) deployment + project autonomy ON and level in {L1, L2} (L0 refused; L3 forbidden);
   (c) chamber assigned to project and NOT under human takeover (MANUAL/HAND/TEST or lockout);
   (d) non-empty delegated scope, writable variables within hard bounds, role explicitly declares
       ``role_holds_chamber_right=True`` (fail-closed default ``False``);
   (e) single-agent exclusivity on that chamber.
3. Submit re-checks every condition inside the shared per-chamber ``PriorityGate`` right before
   dispatch, blocks on unsettled ``UNKNOWN``/``MAYBE_SENT`` writes or pump interlock, enforces
   hard bounds + step limits + persistent rolling 1-hour rate/count limits reconstructed from
   SQLite, and passes immutable model provenance via both ``SetpointTarget.metadata`` and
   ``agent_write_scope(...)`` so real hardware drivers/transports independently refuse.
4. Priority order is strictly ``protection > human_manual > treatment_factor > agent > idle_care``.
5. Human takeover revokes every active ``agent`` right on the chamber in one transaction, drains
   the shared ``PriorityGate(URGENT)``, and locks out re-issuance until an explicit authorized
   operator handback (never auto-restored by timer).
6. Stage lifecycle operations (approve/start/pause/resume/switch/stop) are NEVER permitted via
   ``RightKind.AGENT`` anywhere.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from pydantic import Field, model_validator

from growbridge.archive.clock import Clock
from growbridge.archive.ids import new_id
from growbridge.archive.models import (
    DEFAULT_SIM_AUTHORITY_LEVEL,
    ActionState,
    AuthorityLevel,
    Model,
    RightKind,
)
from growbridge.control import refusals
from growbridge.control.driver import (
    ApplyReceipt,
    ChamberDriver,
    DriverValidationError,
    SetpointTarget,
    VariableSpec,
    agent_write_scope,
    is_driver_simulated,
    is_finite_number,
    validate_target,
)
from growbridge.control.ledger import FLAG_INTERLOCK, AgentWriteRecord, Ledger
from growbridge.control.priority_gate import NORMAL, URGENT, PriorityGate
from growbridge.ports import Actor, Denied

STAGE_LIFECYCLE_ACTIONS = frozenset(
    {"approve", "start", "pause", "resume", "switch_run_sheet", "stop"}
)
ROLLING_WINDOW_SECONDS = 3600.0
_CUMULATIVE_DOSE_VARIABLES = frozenset({"irrigation.volume_ml"})


class ControlPriority(IntEnum):
    """Strict arbitration hierarchy (higher wins):
    ``protection > human_manual > treatment_factor > agent > idle_care``."""

    IDLE_CARE = 10
    AGENT = 20
    TREATMENT_FACTOR = 30
    HUMAN_MANUAL = 40
    PROTECTION = 50

    @property
    def label(self) -> str:
        return self.name.lower()


_PRIORITY_NAMES: Mapping[str, ControlPriority] = {
    "protection": ControlPriority.PROTECTION,
    "human_manual": ControlPriority.HUMAN_MANUAL,
    "manual": ControlPriority.HUMAN_MANUAL,
    "hand": ControlPriority.HUMAN_MANUAL,
    "hand_control": ControlPriority.HUMAN_MANUAL,
    "treatment_factor": ControlPriority.TREATMENT_FACTOR,
    "agent": ControlPriority.AGENT,
    "idle_care": ControlPriority.IDLE_CARE,
    "care": ControlPriority.IDLE_CARE,
}


def priority_of(source: ControlPriority | RightKind | str) -> ControlPriority:
    """Resolve a control source or ``RightKind`` to its canonical ``ControlPriority``."""
    if isinstance(source, ControlPriority):
        return source
    if isinstance(source, RightKind):
        if source is RightKind.PROTECTION:
            return ControlPriority.PROTECTION
        if source in (RightKind.MANUAL, RightKind.HAND, RightKind.TEST):
            return ControlPriority.HUMAN_MANUAL
        if source is RightKind.AGENT:
            return ControlPriority.AGENT
        if source is RightKind.CARE:
            return ControlPriority.IDLE_CARE
        return ControlPriority.TREATMENT_FACTOR
    key = str(source).strip().lower()
    if key in _PRIORITY_NAMES:
        return _PRIORITY_NAMES[key]
    raise ValueError(f"unknown control priority source {source!r}")


def priority_overrides(
    challenger: ControlPriority | RightKind | str,
    incumbent: ControlPriority | RightKind | str,
) -> bool:
    """Return True iff ``challenger`` strictly outranks ``incumbent``."""
    return priority_of(challenger) > priority_of(incumbent)


def arbitrate_priority(
    requester: ControlPriority | RightKind | str,
    active_sources: Collection[ControlPriority | RightKind | str],
) -> tuple[bool, ControlPriority | None]:
    """Check whether ``requester`` may act given ``active_sources``.

    Returns ``(True, None)`` if no active source strictly outranks ``requester``; otherwise
    returns ``(False, highest_blocking_priority)``.
    """
    req = priority_of(requester)
    blockers = [priority_of(src) for src in active_sources if priority_of(src) > req]
    if blockers:
        return False, max(blockers)
    return True, None


def parse_authority_level(level: AuthorityLevel | str) -> AuthorityLevel:
    """Validate an authority level; explicitly forbids L3 under D-sim-ai-setpoint-autonomy."""
    if isinstance(level, AuthorityLevel):
        return level
    raw = str(level).strip().upper()
    if raw == "L3":
        raise Denied(
            "model_role",
            "L3 stage autonomy is forbidden under D-sim-ai-setpoint-autonomy; stage lifecycle "
            "controls remain operator-only everywhere",
            reason="model_no_controls",
            params={"role": "L3"},
        )
    try:
        return AuthorityLevel(raw)
    except ValueError as error:
        raise Denied(
            "param",
            f"authority level must be one of L0, L1, L2; got {level!r}",
            reason="param_not_in_choices",
            params={"field": "authority_level", "choices": ["L0", "L1", "L2"]},
        ) from error


def reject_agent_stage_control(action: str, actor: Actor) -> None:
    """Explicit guard: ``RightKind.AGENT`` / model actors can never perform stage lifecycle ops."""
    if actor.kind == "model" and action in STAGE_LIFECYCLE_ACTIONS:
        raise Denied(
            "model_role",
            f"model role {actor.id!r} cannot perform stage lifecycle action {action!r} "
            "(L3 is not permitted even on simulated chambers)",
            reason="model_no_controls",
            params={"role": actor.id},
        )


def _require_human_operator(actor: Actor) -> None:
    if actor.kind == "model":
        raise Denied(
            "model_role",
            "model roles cannot perform human takeover, handback, or undo",
            reason="model_no_controls",
            params={"role": actor.id},
        )
    if actor.kind != "operator" or not actor.id.strip():
        raise Denied(
            "not_operator",
            "an authenticated operator is required",
            reason="not_operator",
        )


class UndoMismatchError(Exception):
    """Raised inside the gate when a chamber's live value no longer matches the AI write."""

    def __init__(
        self,
        *,
        variable: str,
        expected_value: float,
        current_value: float | None,
        previous_value: float,
    ) -> None:
        super().__init__(
            f"{variable} is currently {current_value!r}, expected {expected_value!r} "
            f"(previous was {previous_value!r})"
        )
        self.variable = variable
        self.expected_value = expected_value
        self.current_value = current_value
        self.previous_value = previous_value


class VariableSoftBound(Model):
    """Project-owner delegated soft operating envelope for one simulated chamber variable."""

    variable: str
    soft_min: float
    soft_max: float
    max_changes_per_hour: int | None = None

    @model_validator(mode="after")
    def _validate(self) -> VariableSoftBound:
        if not self.variable.strip():
            raise ValueError("variable must be a non-empty string")
        if not is_finite_number(self.soft_min) or not is_finite_number(self.soft_max):
            raise ValueError(f"{self.variable}: soft_min and soft_max must be finite")
        if self.soft_min > self.soft_max:
            raise ValueError(
                f"{self.variable}: soft_min ({self.soft_min}) > soft_max ({self.soft_max})"
            )
        if self.max_changes_per_hour is not None and (
            isinstance(self.max_changes_per_hour, bool) or self.max_changes_per_hour <= 0
        ):
            raise ValueError(f"{self.variable}: max_changes_per_hour must be a positive integer")
        return self

    def contains(self, value: float) -> bool:
        return self.soft_min - 1e-9 <= value <= self.soft_max + 1e-9


class ChamberAssignment(Model):
    """Ownership assignment of a simulated chamber to a project."""

    device_id: str
    project_id: str
    assigned_by: str = "operator"
    assigned_at: float = 0.0
    expires_at: float | None = None

    def active_at(self, now: float) -> bool:
        if self.expires_at is None:
            return True
        return now < self.expires_at


class ChamberDelegation(Model):
    """Project owner's setpoint delegation policy for one simulated chamber."""

    project_id: str
    device_id: str
    authority_level: AuthorityLevel = DEFAULT_SIM_AUTHORITY_LEVEL
    soft_bounds: dict[str, VariableSoftBound] = Field(default_factory=dict)

    def bound_for(self, variable: str) -> VariableSoftBound | None:
        return self.soft_bounds.get(variable)

    def is_within_soft_bounds(self, variable: str, value: float) -> bool:
        bound = self.soft_bounds.get(variable)
        if bound is None:
            return False
        return bound.contains(value)


class AgentWriteRight(Model):
    """Issued ``RightKind.AGENT`` record scoped to one simulated chamber and one model run."""

    number: int
    kind: RightKind = RightKind.AGENT
    project_id: str
    device_id: str
    recovery_number: int
    agent_role: str
    run_id: str
    authority_level: AuthorityLevel
    variables: tuple[str, ...]
    soft_bounds: dict[str, VariableSoftBound]
    granted_at: float
    expires_at: float
    revoked_at: float | None = None
    revoke_reason: str | None = None
    revoked_by: str | None = None


@dataclass(frozen=True)
class AgentWriteReceipt:
    """Control-layer receipt for one simulated-chamber AI setpoint write."""

    request_id: str
    model_action_id: str
    right_number: int
    device_id: str
    project_id: str
    variable: str
    requested_value: float
    previous_value: float | None
    applied_value: float | None
    state: ActionState
    authority_level: AuthorityLevel
    out_of_scope: bool
    at: float
    error: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class OperatorUndoDispatch:
    """Control-layer serialized receipt for an operator one-click undo on a simulated chamber."""

    request_id: str
    driver_receipt: ApplyReceipt
    observed_previous_value: float | None


class AgentAuthorityService:
    """Enforces 5-condition ``RightKind.AGENT`` issuance, submit-time re-verification, priority
    arbitration, serialized operator undo/protection writes, and atomic human-takeover revocation
    for simulated chambers.

    Real drivers (including ``AC5ChamberDriver`` and any unregistered / forged driver) are
    unconditionally refused at issuance, submission, undo, and protection paths.
    """

    def __init__(
        self,
        ledger: Ledger,
        clock: Clock,
        *,
        autonomy_check: Callable[[str], bool],
        level_resolver: Callable[[str], AuthorityLevel | str] | None = None,
        chamber_assignment: Callable[[str], ChamberAssignment | None] | None = None,
        gate_provider: Callable[[str], PriorityGate] | None = None,
        project_owner_check: Callable[[Actor, str], None] | None = None,
    ) -> None:
        self.ledger = ledger
        self.clock = clock
        self._autonomy_check = autonomy_check
        self._level_resolver = level_resolver
        self._assignment_lookup = chamber_assignment
        self._gate_provider = gate_provider
        self._project_owner_check = project_owner_check
        self._assignments: dict[str, ChamberAssignment] = {}
        self._gates: dict[str, PriorityGate] = {}
        self._protected_vars: dict[str, set[str]] = {}

    # --- chamber assignment, shared gate, and protection tracking -----------------------------

    def bind_control_service(self, control_service: Any) -> None:
        """Share ``control_service.gate`` for ``control_service.device_id`` so human writes and
        AI writes serialize on one single ``PriorityGate`` (Control-and-Safety-Model §2)."""
        self._gates[str(control_service.device_id)] = control_service.gate

    def assign_chamber(self, assignment: ChamberAssignment) -> None:
        """Register or update a simulated chamber's project assignment."""
        self._assignments[assignment.device_id] = assignment

    def unassign_chamber(self, device_id: str) -> None:
        """Remove a chamber's project assignment."""
        self._assignments.pop(device_id, None)

    def assignment_of(self, device_id: str) -> ChamberAssignment | None:
        if self._assignment_lookup is not None:
            return self._assignment_lookup(device_id)
        return self._assignments.get(device_id)

    def gate_for(self, device_id: str) -> PriorityGate:
        if self._gate_provider is not None:
            return self._gate_provider(device_id)
        gate = self._gates.get(device_id)
        if gate is None:
            gate = PriorityGate()
            self._gates[device_id] = gate
        return gate

    def set_protection_active(self, device_id: str, variable: str, active: bool = True) -> None:
        """Track variables currently held by ``ControlPriority.PROTECTION``."""
        held = self._protected_vars.setdefault(device_id, set())
        if active:
            held.add(variable)
        else:
            held.discard(variable)

    def protected_variables(self, device_id: str) -> frozenset[str]:
        return frozenset(self._protected_vars.get(device_id, ()))

    # --- persistent rolling rate & count helpers (backed by SQLite control_agent_writes) ------

    def _rolling_hour_stats(self, device_id: str, variable: str) -> tuple[float, int]:
        """Return ``(rolling_delta, confirmed_count)`` over the trailing 3600s from SQLite so
        restarts never reset ``max_change_per_hour`` or ``max_changes_per_hour``."""
        cutoff = self.clock.now() - ROLLING_WINDOW_SECONDS
        rows = self.ledger.confirmed_agent_writes_since(device_id, variable, cutoff + 1e-9)
        total_delta = 0.0
        for row in rows:
            applied = row.applied_value if row.applied_value is not None else row.requested_value
            if variable in _CUMULATIVE_DOSE_VARIABLES:
                total_delta += abs(float(applied))
            elif row.previous_value is not None:
                total_delta += abs(float(applied) - float(row.previous_value))
        return total_delta, len(rows)

    # --- condition checks ---------------------------------------------------------------------

    def _check_simulated_driver(self, driver: ChamberDriver, role: str) -> None:
        """Condition (1): ONLY birth-time class/instance registry decides simulation status."""
        if not is_driver_simulated(driver):
            raise refusals.agent_not_allowed_on_real_device(role)
        caps = driver.capabilities()
        if caps.is_simulated is not True:
            raise refusals.agent_not_allowed_on_real_device(role)

    def _check_autonomy_and_level(
        self,
        project_id: str,
        requested_level: AuthorityLevel | str,
    ) -> AuthorityLevel:
        """Condition (2): deployment & project autonomy ON and level in {L1, L2} (L0 refused)."""
        level = parse_authority_level(requested_level)
        try:
            enabled = bool(self._autonomy_check(project_id))
        except Exception:
            enabled = False
        if not enabled:
            raise Denied(
                "state",
                f"autonomy is off for project {project_id}: agent write rights are refused",
                reason="autonomy_off",
                params={"project_id": project_id},
            )
        if self._level_resolver is not None:
            project_level = parse_authority_level(self._level_resolver(project_id))
            if project_level is AuthorityLevel.L0:
                raise Denied(
                    "state",
                    f"project {project_id} is set to L0 (suggest-only): agent writes refused",
                    reason="autonomy_off",
                    params={"project_id": project_id},
                )
            order = {AuthorityLevel.L0: 0, AuthorityLevel.L1: 1, AuthorityLevel.L2: 2}
            if order[project_level] < order[level]:
                level = project_level
        if level is AuthorityLevel.L0:
            raise Denied(
                "state",
                f"project {project_id} authority level is L0 (suggest-only): agent writes refused",
                reason="autonomy_off",
                params={"project_id": project_id},
            )
        return level

    def _check_assignment_and_no_takeover(
        self, device_id: str, project_id: str, now: float
    ) -> None:
        """Condition (3): chamber assigned to project and NOT under human takeover/test."""
        assignment = self.assignment_of(device_id)
        if assignment is None:
            raise Denied(
                "scope",
                f"chamber {device_id} is not assigned to any project",
                reason="unknown_device",
                params={"device_id": device_id},
            )
        if assignment.project_id != project_id or not assignment.active_at(now):
            raise Denied(
                "scope",
                f"chamber {device_id} does not belong to project {project_id}"
                " (or assignment expired)",
                reason="not_this_project",
                params={"project_id": project_id},
            )
        takeover = self.ledger.chamber_takeover_state(device_id)
        if takeover is not None and takeover["taken_over"]:
            raise Denied(
                "state",
                f"chamber {device_id} is under human takeover; explicit human handback is required",
                reason="hand_taken",
                params={"greenhouse_id": device_id},
            )
        recovery = self.ledger.recovery()
        for human_kind in (RightKind.MANUAL, RightKind.HAND, RightKind.TEST):
            if self.ledger.active_rights(device_id, recovery, human_kind):
                raise Denied(
                    "state",
                    f"chamber {device_id} has an active {human_kind.value} human write right",
                    reason="hand_taken",
                    params={"greenhouse_id": device_id},
                )

    def _check_unsettled_and_interlock(self, device_id: str, *, inside_gate: bool = False) -> None:
        """Block AI writes while a pump interlock or unsettled write is open.

        Outside the gate, unsettled ``UNKNOWN`` writes block queueing while a legitimately
        in-flight ``MAYBE_SENT`` write is serialized by ``PriorityGate``. Inside the gate, no
        other write can be in flight, so any ``MAYBE_SENT`` row is an orphaned/crashed write and
        blocks unconditionally as well.
        """
        if self.ledger.flag(FLAG_INTERLOCK):
            raise refusals.pump_unconfirmed(device_id)
        unsettled_agent = self.ledger.unsettled_agent_writes(device_id)
        if not inside_gate:
            unsettled_agent = [r for r in unsettled_agent if r.state is ActionState.UNKNOWN]
        unsettled_ctrl = self.ledger.unsettled()
        total = len(unsettled_agent) + len(unsettled_ctrl)
        if total > 0:
            raise refusals.unknown_result(total)

    def _check_variables_and_bounds(
        self,
        driver: ChamberDriver,
        delegation: ChamberDelegation,
        variables: Sequence[str] | None,
    ) -> tuple[tuple[str, ...], dict[str, VariableSoftBound]]:
        """Condition (4): non-empty delegated scope and every variable/bound inside hard limits."""
        if not delegation.soft_bounds:
            raise Denied(
                "scope",
                "delegated soft bounds are empty: AI may only suggest until the owner sets scope",
                reason="right_incomplete",
                params={"right_id": None},
            )
        caps = driver.capabilities()
        chosen = (
            tuple(dict.fromkeys(variables))
            if variables is not None
            else tuple(sorted(delegation.soft_bounds.keys()))
        )
        if not chosen:
            raise Denied(
                "scope",
                "agent write right must list at least one writable variable",
                reason="right_incomplete",
                params={"right_id": None},
            )

        validated_bounds: dict[str, VariableSoftBound] = {}
        for var in chosen:
            spec = caps.variable(var)
            if spec is None or not spec.writable:
                choices = [v.key for v in caps.writable_variables()]
                raise Denied(
                    "param",
                    f"variable {var!r} is not writable on chamber {driver.driver_id}",
                    reason="param_not_in_choices",
                    params={"field": "variable", "choices": choices},
                )
            if var == "actuator.pump":
                raise Denied(
                    "pump_on_forbidden",
                    "agent write rights may never target actuator.pump",
                    reason="pump_on_forbidden",
                )
            bound = delegation.soft_bounds.get(var)
            if bound is not None:
                self._validate_soft_inside_hard(spec, bound)
                validated_bounds[var] = bound

        for var, bound in delegation.soft_bounds.items():
            if var in validated_bounds:
                continue
            spec = caps.variable(var)
            if spec is None or not spec.writable:
                choices = [v.key for v in caps.writable_variables()]
                raise Denied(
                    "param",
                    f"soft bound variable {var!r} is not writable on chamber {driver.driver_id}",
                    reason="param_not_in_choices",
                    params={"field": "variable", "choices": choices},
                )
            self._validate_soft_inside_hard(spec, bound)
            validated_bounds[var] = bound

        return chosen, validated_bounds

    @staticmethod
    def _validate_soft_inside_hard(spec: VariableSpec, bound: VariableSoftBound) -> None:
        if spec.hard_min is not None and bound.soft_min < spec.hard_min - 1e-9:
            raise Denied(
                "param",
                f"{spec.key} soft_min {bound.soft_min} is below hard_min {spec.hard_min}",
                reason="param_out_of_range",
                params={"field": spec.key, "minimum": spec.hard_min, "maximum": spec.hard_max},
            )
        if spec.hard_max is not None and bound.soft_max > spec.hard_max + 1e-9:
            raise Denied(
                "param",
                f"{spec.key} soft_max {bound.soft_max} is above hard_max {spec.hard_max}",
                reason="param_out_of_range",
                params={"field": spec.key, "minimum": spec.hard_min, "maximum": spec.hard_max},
            )

    def _check_chamber_operator_authority(
        self, device_id: str, actor: Actor, *, takeover: dict[str, Any] | None = None
    ) -> None:
        """Enforce project/chamber ownership on handback, undo, and unknown settlement."""
        assignment = self.assignment_of(device_id)
        if self._project_owner_check is not None:
            if assignment is None:
                raise Denied(
                    "scope",
                    f"chamber {device_id} is not assigned to any project",
                    reason="unknown_device",
                    params={"device_id": device_id},
                )
            self._project_owner_check(actor, assignment.project_id)
            return
        if takeover is not None and takeover.get("taken_over") and takeover.get("operator"):
            holder = str(takeover["operator"])
            if actor.id != holder and actor.role != "admin":
                project_id = assignment.project_id if assignment is not None else device_id
                raise Denied(
                    "not_owner",
                    f"only {holder!r} or an administrator may hand back chamber {device_id}",
                    reason="not_owner",
                    params={"project_id": project_id},
                )

    # --- 5-condition grant --------------------------------------------------------------------

    def grant_agent_right(
        self,
        *,
        driver: ChamberDriver,
        project_id: str,
        agent_role: str,
        run_id: str,
        delegation: ChamberDelegation,
        expires_at: float,
        variables: Sequence[str] | None = None,
        role_holds_chamber_right: bool = False,
        actor: Actor | None = None,
    ) -> AgentWriteRight:
        """Issue ``RightKind.AGENT`` only when all 5 safety conditions hold atomically.

        ``role_holds_chamber_right`` defaults to ``False`` (fail-closed); callers must explicitly
        affirm that the role specification declares ``holds_chamber_right = true``.
        """
        role = agent_role.strip()
        if not role:
            raise Denied(
                "param",
                "agent_role is required",
                reason="param_required",
                params={"field": "agent_role"},
            )
        if not run_id.strip():
            raise Denied(
                "param",
                "run_id is required",
                reason="param_required",
                params={"field": "run_id"},
            )
        if actor is not None and actor.kind != "model":
            raise Denied(
                "model_role",
                "RightKind.AGENT is only issued to model roles",
                reason="model_no_controls",
                params={"role": actor.id},
            )
        if not role_holds_chamber_right:
            raise Denied(
                "model_role",
                f"role {role!r} does not declare holds_chamber_right=true",
                reason="model_no_controls",
                params={"role": role},
            )

        # Condition (1): driver class/instance registry proves simulation.
        self._check_simulated_driver(driver, role)

        device_id = driver.driver_id
        if delegation.device_id != device_id or delegation.project_id != project_id:
            raise Denied(
                "scope",
                "delegation project/device does not match target chamber",
                reason="not_this_project",
                params={"project_id": project_id},
            )

        now = self.clock.now()
        if not is_finite_number(expires_at) or float(expires_at) <= now:
            raise Denied(
                "param",
                f"expires_at ({expires_at!r}) must be a finite future timestamp",
                reason="param_not_finite",
                params={"field": "expires_at"},
            )

        # Condition (2): autonomy ON and L1/L2 (never L0, never L3).
        effective_level = self._check_autonomy_and_level(project_id, delegation.authority_level)

        # Condition (4): delegated variables & bounds within hard limits.
        chosen_vars, validated_bounds = self._check_variables_and_bounds(
            driver, delegation, variables
        )

        # Conditions (3) & (5): verified and persisted in ONE atomic SQLite transaction.
        with self.ledger.transaction():
            self._check_assignment_and_no_takeover(device_id, project_id, now)
            recovery = self.ledger.recovery()
            active = self.ledger.active_agent_rights(device_id, recovery)
            for right_row, meta in active:
                if meta["expires_at"] <= now:
                    self.ledger.revoke_agent_right(
                        right_row.number, now, reason="expired", revoked_by="system"
                    )
                    continue
                raise Denied(
                    "right_held",
                    f"chamber {device_id} already has an active agent write right "
                    f"(#{right_row.number} held by {meta['agent_role']}/{meta['run_id']})",
                    reason="right_held",
                    params={"device_id": device_id, "stage_id": str(meta["run_id"])},
                )

            serialized_bounds = {
                key: bound.model_dump(mode="json") for key, bound in validated_bounds.items()
            }
            number = self.ledger.add_agent_right(
                device_id=device_id,
                recovery_number=recovery,
                granted_at=now,
                project_id=project_id,
                agent_role=role,
                run_id=run_id,
                authority_level=effective_level.value,
                variables=chosen_vars,
                soft_bounds=serialized_bounds,
                expires_at=float(expires_at),
            )
            self.ledger.event(
                "agent_right_granted",
                {
                    "right": number,
                    "device_id": device_id,
                    "project_id": project_id,
                    "agent_role": role,
                    "run_id": run_id,
                    "authority_level": effective_level.value,
                    "variables": list(chosen_vars),
                    "expires_at": float(expires_at),
                },
                now,
            )

        return AgentWriteRight(
            number=number,
            kind=RightKind.AGENT,
            project_id=project_id,
            device_id=device_id,
            recovery_number=recovery,
            agent_role=role,
            run_id=run_id,
            authority_level=effective_level,
            variables=chosen_vars,
            soft_bounds=validated_bounds,
            granted_at=now,
            expires_at=float(expires_at),
        )

    def get_agent_right(self, number: int) -> AgentWriteRight | None:
        """Load a stored ``RightKind.AGENT`` right by number."""
        base = self.ledger.right(number)
        meta = self.ledger.agent_right_meta(number)
        if base is None or meta is None or base.kind is not RightKind.AGENT:
            return None
        bounds = {
            key: VariableSoftBound.model_validate(item) for key, item in meta["soft_bounds"].items()
        }
        return AgentWriteRight(
            number=base.number,
            kind=base.kind,
            project_id=meta["project_id"],
            device_id=base.device_id,
            recovery_number=base.recovery_number,
            agent_role=meta["agent_role"],
            run_id=meta["run_id"],
            authority_level=AuthorityLevel(meta["authority_level"]),
            variables=tuple(meta["variables"]),
            soft_bounds=bounds,
            granted_at=base.granted_at,
            expires_at=meta["expires_at"],
            revoked_at=base.revoked_at or meta["revoked_at"],
            revoke_reason=meta["revoke_reason"],
            revoked_by=meta["revoked_by"],
        )

    def active_agent_right(self, device_id: str) -> AgentWriteRight | None:
        """Return the single active, non-expired agent right on ``device_id``, or None."""
        now = self.clock.now()
        recovery = self.ledger.recovery()
        for base, meta in self.ledger.active_agent_rights(device_id, recovery):
            if meta["expires_at"] > now:
                return self.get_agent_right(base.number)
        return None

    async def revoke_agent_right(
        self, number: int, *, reason: str = "revoked", revoked_by: str | None = None
    ) -> None:
        """Revoke an agent right, void its pending writes, and drain any in-flight write."""
        right = self.get_agent_right(number)
        if right is None:
            return
        now = self.clock.now()
        with self.ledger.transaction():
            self.ledger.revoke_agent_right(number, now, reason=reason, revoked_by=revoked_by)
            for pending in self.ledger.agent_writes_in(
                ActionState.PENDING, device_id=right.device_id
            ):
                if pending.right_number == number:
                    self.ledger.update_agent_write(
                        pending.request_id,
                        state=ActionState.VOID,
                        settled_at=now,
                        error=f"right revoked: {reason}",
                        error_code="void_revoked",
                    )
        async with self.gate_for(right.device_id).acquire(URGENT):
            pass

    # --- submit-time double-check and execution -----------------------------------------------

    def evaluate_setpoint(
        self,
        *,
        right_number: int,
        driver: ChamberDriver,
        target: SetpointTarget,
        actor: Actor,
        current_value: float | None,
        inside_gate: bool = False,
    ) -> tuple[AgentWriteRight, AuthorityLevel, bool]:
        """Run ALL submit-time checks without performing I/O.

        Returns ``(right, effective_level, out_of_scope)`` or raises ``Denied`` /
        ``DriverValidationError``.
        """
        if actor.kind != "model":
            raise Denied(
                "model_role",
                "agent setpoint submission requires a model actor",
                reason="model_no_controls",
                params={"role": actor.id},
            )
        # Condition (1) re-checked independently at submit time.
        self._check_simulated_driver(driver, actor.id)

        if not target.reason.strip():
            raise Denied(
                "param",
                "a non-empty justification reason is required for every AI setpoint change",
                reason="param_required",
                params={"field": "reason"},
            )

        right = self.get_agent_right(right_number)
        if right is None:
            raise Denied(
                "right_invalid",
                f"unknown agent write right {right_number}",
                reason="right_unknown",
                params={"right_id": right_number},
            )
        if right.revoked_at is not None:
            why = right.revoke_reason or "revoked"
            raise Denied(
                "right_invalid",
                f"agent write right {right.number} was revoked ({why})",
                reason="right_revoked",
                params={"right_id": right.number},
            )
        if right.recovery_number != self.ledger.recovery():
            raise Denied(
                "right_invalid",
                f"agent write right {right.number} is from an earlier recovery",
                reason="right_from_old_recovery",
                params={"right_id": right.number},
            )
        if right.device_id != driver.driver_id:
            raise Denied(
                "scope",
                f"agent right {right.number} is for {right.device_id}, not {driver.driver_id}",
                reason="unknown_device",
                params={"device_id": driver.driver_id},
            )
        if right.agent_role != actor.id:
            raise Denied(
                "scope",
                f"agent right {right.number} belongs to {right.agent_role!r}, not {actor.id!r}",
                reason="right_binding",
                params={"right_id": right.number, "stage_id": right.run_id},
            )

        now = self.clock.now()
        if now >= right.expires_at:
            raise Denied(
                "right_invalid",
                f"agent write right {right.number} has expired",
                reason="right_revoked",
                params={"right_id": right.number},
            )

        # Conditions (2), (3), and unsettled/interlock safety gates.
        effective_level = self._check_autonomy_and_level(right.project_id, right.authority_level)
        self._check_assignment_and_no_takeover(right.device_id, right.project_id, now)
        self._check_unsettled_and_interlock(right.device_id, inside_gate=inside_gate)

        # Priority arbitration: protection > human_manual > treatment_factor > agent > idle_care.
        if target.variable in self.protected_variables(right.device_id):
            raise Denied(
                "state",
                f"variable {target.variable!r} on {right.device_id} is held by protection",
                reason="devices_protected",
                params={"greenhouse_id": right.device_id, "channel": target.variable},
            )

        if target.variable == "actuator.pump" and target.value != 0.0:
            raise Denied(
                "pump_on_forbidden",
                "agent writes may never switch the pump on",
                reason="pump_on_forbidden",
            )
        if target.variable not in right.variables:
            raise Denied(
                "param",
                f"variable {target.variable!r} is outside agent write right {right.number}",
                reason="param_not_in_choices",
                params={"field": "variable", "choices": list(right.variables)},
            )

        caps = driver.capabilities()
        spec = caps.require_variable(target.variable)
        rolling_delta, recent_count = self._rolling_hour_stats(right.device_id, target.variable)
        effective_current = 0.0 if target.variable in _CUMULATIVE_DOSE_VARIABLES else current_value
        # Hard bounds + step + persistent rolling 1-hour rate cap enforced at the control layer.
        validate_target(
            spec,
            target,
            current_value=effective_current,
            rolling_hour_delta=rolling_delta,
        )

        # Soft bounds + persistent hourly change count evaluation.
        bound = right.soft_bounds.get(target.variable)
        out_of_scope = False
        if bound is None or not bound.contains(target.value):
            out_of_scope = True
        elif bound.max_changes_per_hour is not None and recent_count >= bound.max_changes_per_hour:
            out_of_scope = True

        if out_of_scope and effective_level is AuthorityLevel.L1:
            low = bound.soft_min if bound is not None else spec.hard_min
            high = bound.soft_max if bound is not None else spec.hard_max
            raise Denied(
                "param",
                f"{target.variable}={target.value} is outside L1 delegated soft bounds "
                f"[{low}, {high}]; suggest-only under L1",
                reason="param_out_of_range",
                params={"field": target.variable, "minimum": low, "maximum": high},
            )

        return right, effective_level, out_of_scope

    def _replay_if_known(
        self,
        *,
        req_id: str,
        right_number: int,
        driver: ChamberDriver,
        target: SetpointTarget,
        actor: Actor,
    ) -> AgentWriteReceipt | None:
        existing = self.ledger.agent_write(req_id)
        if existing is None:
            return None
        matches = (
            existing.device_id == driver.driver_id
            and existing.right_number == right_number
            and existing.actor_kind == actor.kind
            and existing.actor_id == actor.id
            and existing.variable == target.variable
            and math.isclose(existing.requested_value, target.value, abs_tol=1e-9)
            and existing.reason == target.reason.strip()
        )
        if not matches:
            raise Denied(
                "request_id_reused",
                f"{req_id} was already used for another agent setpoint write",
                reason="request_id_reused",
                params={"request_id": req_id},
            )
        return AgentWriteReceipt(
            request_id=existing.request_id,
            model_action_id=existing.model_action_id,
            right_number=existing.right_number,
            device_id=existing.device_id,
            project_id=existing.project_id,
            variable=existing.variable,
            requested_value=existing.requested_value,
            previous_value=existing.previous_value,
            applied_value=existing.applied_value,
            state=existing.state,
            authority_level=AuthorityLevel(existing.authority_level),
            out_of_scope=existing.out_of_scope,
            at=existing.settled_at or existing.created_at,
            error=existing.error,
            error_code=existing.error_code,
        )

    async def submit_agent_setpoint(
        self,
        *,
        right_number: int,
        driver: ChamberDriver,
        target: SetpointTarget,
        actor: Actor,
        request_id: str | None = None,
        model_action_id: str = "",
        out_of_scope_guard: Callable[[str], None] | None = None,
    ) -> AgentWriteReceipt:
        """Check, persist write-ahead control intent, re-check inside shared gate, apply with
        immutable model provenance, and store the confirmed/failed/unknown receipt."""
        # Always verify actor and simulated driver FIRST — even before idempotent replay.
        if actor.kind != "model":
            raise Denied(
                "model_role",
                "agent setpoint submission requires a model actor",
                reason="model_no_controls",
                params={"role": actor.id},
            )
        self._check_simulated_driver(driver, actor.id)

        req_id = request_id or new_id("areq")
        replayed = self._replay_if_known(
            req_id=req_id,
            right_number=right_number,
            driver=driver,
            target=target,
            actor=actor,
        )
        if replayed is not None:
            return replayed

        if not driver.connected():
            raise Denied(
                "not_connected",
                f"chamber {driver.driver_id} is disconnected",
                reason="no_live_link",
                params={"device_id": driver.driver_id},
            )
        readback = await driver.read()
        if not readback.connected:
            raise Denied(
                "not_connected",
                f"chamber {driver.driver_id} readback reported disconnected",
                reason="no_live_link",
                params={"device_id": driver.driver_id},
            )
        current_value = readback.setpoints.get(target.variable)
        right, effective_level, out_of_scope = self.evaluate_setpoint(
            right_number=right_number,
            driver=driver,
            target=target,
            actor=actor,
            current_value=current_value,
        )

        created_at = self.clock.now()
        with self.ledger.transaction():
            self.ledger.insert_agent_write(
                request_id=req_id,
                model_action_id=model_action_id or req_id,
                right_number=right.number,
                device_id=right.device_id,
                project_id=right.project_id,
                variable=target.variable,
                previous_value=current_value,
                requested_value=target.value,
                state=ActionState.PENDING,
                actor_kind=actor.kind,
                actor_id=actor.id,
                created_at=created_at,
                authority_level=effective_level.value,
                out_of_scope=out_of_scope,
                reason=target.reason.strip(),
            )

        async with self.gate_for(right.device_id).acquire(NORMAL):
            stored = self.ledger.agent_write(req_id)
            if stored is None or stored.state is not ActionState.PENDING:
                raise Denied(
                    "right_invalid",
                    f"queued agent write {req_id} was voided before dispatch",
                    reason="right_voided",
                    params={"right_id": right.number},
                )
            try:
                if not driver.connected():
                    raise Denied(
                        "not_connected",
                        f"chamber {driver.driver_id} disconnected before dispatch",
                        reason="no_live_link",
                        params={"device_id": driver.driver_id},
                    )
                fresh_readback = await driver.read()
                if not fresh_readback.connected:
                    raise Denied(
                        "not_connected",
                        f"chamber {driver.driver_id} readback disconnected before dispatch",
                        reason="no_live_link",
                        params={"device_id": driver.driver_id},
                    )
                fresh_current = fresh_readback.setpoints.get(target.variable)
                right, effective_level, out_of_scope = self.evaluate_setpoint(
                    right_number=right_number,
                    driver=driver,
                    target=target,
                    actor=actor,
                    current_value=fresh_current,
                    inside_gate=True,
                )
                # Close TOCTOU: if out_of_scope is True inside the gate, verify the project cap.
                if out_of_scope and out_of_scope_guard is not None:
                    out_of_scope_guard(right.project_id)
            except (Denied, DriverValidationError) as error:
                now = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        req_id,
                        state=ActionState.VOID,
                        settled_at=now,
                        error=str(error),
                        error_code=getattr(error, "code", "void_denied"),
                    )
                raise

            sent_at = self.clock.now()
            with self.ledger.transaction():
                self.ledger.update_agent_write(
                    req_id,
                    state=ActionState.MAYBE_SENT,
                    previous_value=fresh_current,
                    out_of_scope=out_of_scope,
                    sent_at=sent_at,
                )

            # Propagate immutable model provenance via BOTH metadata and ContextVar (Gate 2).
            provenance_target = SetpointTarget(
                variable=target.variable,
                value=target.value,
                reason=target.reason,
                metadata={
                    **dict(target.metadata),
                    "right_kind": RightKind.AGENT.value,
                    "actor_kind": "model",
                    "agent_role": actor.id,
                    "right_number": right.number,
                    "run_id": right.run_id,
                },
            )

            try:
                with agent_write_scope(actor.id):
                    apply_receipt: ApplyReceipt = await driver.apply_setpoint(provenance_target)
            except DriverValidationError as error:
                now = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        req_id,
                        state=ActionState.FAILED,
                        settled_at=now,
                        error=str(error),
                        error_code=error.code,
                    )
                raise
            except Denied as error:
                now = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        req_id,
                        state=ActionState.FAILED,
                        settled_at=now,
                        error=str(error),
                        error_code=error.code,
                    )
                raise
            except BaseException as error:
                now = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        req_id,
                        state=ActionState.UNKNOWN,
                        settled_at=now,
                        error=f"{type(error).__name__}: {error}",
                        error_code="driver_error",
                    )
                if not isinstance(error, Exception):
                    # Preserve CancelledError / BaseException while recording UNKNOWN first.
                    raise
                return AgentWriteReceipt(
                    request_id=req_id,
                    model_action_id=model_action_id or req_id,
                    right_number=right.number,
                    device_id=right.device_id,
                    project_id=right.project_id,
                    variable=target.variable,
                    requested_value=target.value,
                    previous_value=fresh_current,
                    applied_value=None,
                    state=ActionState.UNKNOWN,
                    authority_level=effective_level,
                    out_of_scope=out_of_scope,
                    at=now,
                    error=f"{type(error).__name__}: {error}",
                    error_code="driver_error",
                )

            settled_at = self.clock.now()
            prev = (
                apply_receipt.previous_value
                if apply_receipt.previous_value is not None
                else fresh_current
            )
            with self.ledger.transaction():
                self.ledger.update_agent_write(
                    req_id,
                    state=apply_receipt.state,
                    previous_value=prev,
                    applied_value=apply_receipt.applied_value,
                    out_of_scope=out_of_scope,
                    settled_at=settled_at,
                    error=apply_receipt.error,
                    error_code=apply_receipt.error_code,
                )

            return AgentWriteReceipt(
                request_id=req_id,
                model_action_id=model_action_id or req_id,
                right_number=right.number,
                device_id=right.device_id,
                project_id=right.project_id,
                variable=target.variable,
                requested_value=target.value,
                previous_value=prev,
                applied_value=apply_receipt.applied_value,
                state=apply_receipt.state,
                authority_level=effective_level,
                out_of_scope=out_of_scope,
                at=settled_at,
                error=apply_receipt.error,
                error_code=apply_receipt.error_code,
            )

    # --- serialized operator undo (simulated chambers only, URGENT gate + ledger) -------------

    async def submit_operator_undo(
        self,
        *,
        driver: ChamberDriver,
        project_id: str,
        variable: str,
        target_value: float,
        expected_current: float | None,
        actor: Actor,
        reason: str,
        request_id: str,
        model_action_id: str,
        force: bool = False,
    ) -> OperatorUndoDispatch:
        """Execute an operator-signed one-click undo on a simulated chamber via the shared
        ``PriorityGate(URGENT)`` and write-ahead ``control_agent_writes`` ledger.

        Real hardware drivers are refused here (real hardware must go through ``ControlService``).
        """
        _require_human_operator(actor)
        self._check_simulated_driver(driver, actor.id)
        if not driver.connected():
            raise Denied(
                "not_connected",
                f"chamber {driver.driver_id} is disconnected",
                reason="no_live_link",
                params={"device_id": driver.driver_id},
            )

        device_id = driver.driver_id
        created_at = self.clock.now()
        with self.ledger.transaction():
            self.ledger.insert_agent_write(
                request_id=request_id,
                model_action_id=model_action_id,
                right_number=0,
                device_id=device_id,
                project_id=project_id,
                variable=variable,
                previous_value=expected_current,
                requested_value=float(target_value),
                state=ActionState.PENDING,
                actor_kind="operator",
                actor_id=actor.id,
                created_at=created_at,
                authority_level=AuthorityLevel.L2.value,
                out_of_scope=False,
                reason=reason.strip(),
            )

        async with self.gate_for(device_id).acquire(URGENT):
            try:
                if not driver.connected():
                    raise Denied(
                        "not_connected",
                        f"chamber {device_id} disconnected before undo dispatch",
                        reason="no_live_link",
                        params={"device_id": device_id},
                    )
                readback = await driver.read()
                if not readback.connected:
                    raise Denied(
                        "not_connected",
                        f"chamber {device_id} readback disconnected before undo dispatch",
                        reason="no_live_link",
                        params={"device_id": device_id},
                    )
                current_value = readback.setpoints.get(variable)
                if (
                    not force
                    and expected_current is not None
                    and (
                        current_value is None
                        or not math.isclose(current_value, expected_current, abs_tol=1e-6)
                    )
                ):
                    raise UndoMismatchError(
                        variable=variable,
                        expected_value=float(expected_current),
                        current_value=current_value,
                        previous_value=float(target_value),
                    )
                spec = driver.capabilities().require_variable(variable)
                undo_target = SetpointTarget(
                    variable=variable,
                    value=float(target_value),
                    reason=reason.strip(),
                    metadata={
                        "actor_kind": "operator",
                        "actor_id": actor.id,
                        "reverts_action_id": model_action_id,
                    },
                )
                eff_curr = 0.0 if variable in _CUMULATIVE_DOSE_VARIABLES else current_value
                validate_target(spec, undo_target, current_value=eff_curr)
            except (Denied, DriverValidationError, UndoMismatchError) as error:
                now = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        request_id,
                        state=ActionState.VOID,
                        settled_at=now,
                        error=str(error),
                        error_code=getattr(error, "code", "void_undo"),
                    )
                raise

            sent_at = self.clock.now()
            with self.ledger.transaction():
                self.ledger.update_agent_write(
                    request_id,
                    state=ActionState.MAYBE_SENT,
                    previous_value=current_value,
                    sent_at=sent_at,
                )

            try:
                receipt = await driver.apply_setpoint(undo_target)
            except DriverValidationError as error:
                now = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        request_id,
                        state=ActionState.FAILED,
                        settled_at=now,
                        error=str(error),
                        error_code=error.code,
                    )
                raise
            except BaseException as error:
                now = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        request_id,
                        state=ActionState.UNKNOWN,
                        settled_at=now,
                        error=f"{type(error).__name__}: {error}",
                        error_code="driver_error",
                    )
                if not isinstance(error, Exception):
                    raise
                receipt = ApplyReceipt(
                    variable=variable,
                    requested_value=float(target_value),
                    applied_value=None,
                    previous_value=current_value,
                    state=ActionState.UNKNOWN,
                    at=now,
                    error=f"{type(error).__name__}: {error}",
                    error_code="driver_error",
                )
                return OperatorUndoDispatch(
                    request_id=request_id,
                    driver_receipt=receipt,
                    observed_previous_value=current_value,
                )

            settled_at = self.clock.now()
            with self.ledger.transaction():
                self.ledger.update_agent_write(
                    request_id,
                    state=receipt.state,
                    previous_value=current_value,
                    applied_value=receipt.applied_value,
                    settled_at=settled_at,
                    error=receipt.error,
                    error_code=receipt.error_code,
                )
            return OperatorUndoDispatch(
                request_id=request_id,
                driver_receipt=receipt,
                observed_previous_value=current_value,
            )

    # --- atomic human takeover, explicit handback, and unknown settlement ---------------------

    async def human_takeover(
        self,
        device_id: str,
        actor: Actor,
        *,
        reason: str = "human_takeover",
    ) -> tuple[int, ...]:
        """Atomically revoke all ``RightKind.AGENT`` rights on ``device_id``, void pending
        writes, lock out re-issuance until explicit handback, and drain the shared gate."""
        _require_human_operator(actor)
        now = self.clock.now()
        with self.ledger.transaction():
            revoked = self.ledger.revoke_agent_rights_for_takeover(
                device_id, actor.id, now, reason=reason
            )
        async with self.gate_for(device_id).acquire(URGENT):
            pass
        return tuple(revoked)

    def human_handback(self, device_id: str, actor: Actor) -> None:
        """Explicitly restore agent-right eligibility after a human takeover (never timed)."""
        _require_human_operator(actor)
        takeover = self.ledger.chamber_takeover_state(device_id)
        self._check_chamber_operator_authority(device_id, actor, takeover=takeover)
        now = self.clock.now()
        with self.ledger.transaction():
            self.ledger.handback_chamber_to_agent(device_id, actor.id, now)

    def settle_unknown_agent_writes(
        self, device_id: str, actor: Actor, *, note: str = ""
    ) -> list[AgentWriteRecord]:
        """Operator inspection settlement clearing unsettled ``UNKNOWN`` simulated writes."""
        _require_human_operator(actor)
        self._check_chamber_operator_authority(device_id, actor)
        now = self.clock.now()
        with self.ledger.transaction():
            settled = self.ledger.settle_unknown_agent_writes(device_id, now)
            self.ledger.event(
                "agent_unknown_settled",
                {"device_id": device_id, "operator": actor.id, "count": len(settled), "note": note},
                now,
            )
        return settled

    def is_taken_over(self, device_id: str) -> bool:
        state = self.ledger.chamber_takeover_state(device_id)
        return bool(state is not None and state["taken_over"])

    # --- protection write (highest priority, simulated chambers only, ledger-backed) ----------

    async def apply_protection_write(
        self,
        driver: ChamberDriver,
        target: SetpointTarget,
        *,
        hold_protection: bool = True,
    ) -> ApplyReceipt:
        """Execute a ``ControlPriority.PROTECTION`` write on a simulated chamber at URGENT
        priority with full write-ahead ledger recording (``PENDING`` -> ``MAYBE_SENT`` -> final).

        Real hardware drivers are refused here (real hardware protection must go through
        ``ControlService``). Protection never requires revoking an agent right first (D-0137),
        voids queued pending agent writes on the same variable, and overrides agent control.
        """
        self._check_simulated_driver(driver, "protection")
        device_id = driver.driver_id
        assignment = self.assignment_of(device_id)
        project_id = assignment.project_id if assignment is not None else ""
        now = self.clock.now()
        req_id = new_id("prot")
        if hold_protection:
            self.set_protection_active(device_id, target.variable, True)
        with self.ledger.transaction():
            for pending in self.ledger.agent_writes_in(ActionState.PENDING, device_id=device_id):
                if pending.variable == target.variable and pending.actor_kind == "model":
                    self.ledger.update_agent_write(
                        pending.request_id,
                        state=ActionState.VOID,
                        settled_at=now,
                        error=f"superseded by protection write on {target.variable}",
                        error_code="void_superseded",
                    )
            self.ledger.insert_agent_write(
                request_id=req_id,
                model_action_id=req_id,
                right_number=0,
                device_id=device_id,
                project_id=project_id,
                variable=target.variable,
                previous_value=None,
                requested_value=target.value,
                state=ActionState.PENDING,
                actor_kind="protection",
                actor_id="protection",
                created_at=now,
                authority_level=AuthorityLevel.L2.value,
                out_of_scope=False,
                reason=target.reason.strip() or "protection",
            )
        async with self.gate_for(device_id).acquire(URGENT):
            sent_at = self.clock.now()
            with self.ledger.transaction():
                self.ledger.update_agent_write(
                    req_id,
                    state=ActionState.MAYBE_SENT,
                    sent_at=sent_at,
                )
            try:
                receipt = await driver.apply_setpoint(target)
            except DriverValidationError as error:
                settled_at = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        req_id,
                        state=ActionState.FAILED,
                        settled_at=settled_at,
                        error=str(error),
                        error_code=error.code,
                    )
                raise
            except BaseException as error:
                settled_at = self.clock.now()
                with self.ledger.transaction():
                    self.ledger.update_agent_write(
                        req_id,
                        state=ActionState.UNKNOWN,
                        settled_at=settled_at,
                        error=f"{type(error).__name__}: {error}",
                        error_code="driver_error",
                    )
                raise
            settled_at = self.clock.now()
            with self.ledger.transaction():
                self.ledger.update_agent_write(
                    req_id,
                    state=receipt.state,
                    previous_value=receipt.previous_value,
                    applied_value=receipt.applied_value,
                    settled_at=settled_at,
                    error=receipt.error,
                    error_code=receipt.error_code,
                )
            return receipt

    # --- startup / crash recovery for control-layer agent writes ------------------------------

    def reconcile_startup(self) -> list[AgentWriteRecord]:
        """Close unfinished agent writes on restart: ``MAYBE_SENT`` -> ``UNKNOWN`` (never
        replayed) and ``PENDING`` -> ``VOID``."""
        with self.ledger.transaction():
            return self.ledger.close_unfinished_agent_writes(self.clock.now())
