"""Write-ahead model action ledger, post-hoc review queue, 30-minute undo window, operator-signed
undo, crash reconciliation, and treatment-factor protocol deviation annotation.

Aligned with D-sim-ai-setpoint-autonomy (rules 3, 5, 6, 9) and PR #246 §5.6 / §7:
- Every AI setpoint change persists a ``pending`` intent row in ``model_actions`` (previous value,
  target value, mandatory reason, out-of-scope flag, treatment-factor flag) BEFORE touching the
  device driver, then updates receipt state (``applied`` / ``rejected`` / ``unknown``) and appends
  an immutable audit event to ``model_action_events``.
- Out-of-scope L2 edits (outside delegated soft bounds, inside hard bounds) enter the post-hoc
  review queue with a 30-minute simulated-time undo window.
- When a project reaches ``MAX_UNREVIEWED_OUT_OF_SCOPE`` (8) unreviewed out-of-scope edits, new
  out-of-scope writes are automatically paused (refused back to suggest-only) until an operator
  reviews or reverts at least one — verified BOTH at write-ahead intent AND inside the shared
  ``PriorityGate`` to eliminate concurrent TOCTOU bypasses.
- Undo is ALWAYS routed through ``AgentAuthorityService.submit_operator_undo`` (checking
  ``is_driver_simulated``, acquiring the shared ``PriorityGate(URGENT)``, and writing to
  ``control_agent_writes``), recorded as a NEW operator-signed action (never mutating or deleting
  historical intent rows or allowing re-undo overwrite), and never stops a stage or deletes data.
- Modifying a variable that is a treatment factor of the active protocol automatically records a
  ``ProtocolDeviation`` and downgrades the round's conclusion label to ``exploratory`` until the
  project owner approves the deviation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.ids import new_id
from growbridge.archive.models import (
    ActionState,
    AuthorityLevel,
    Label,
    Model,
    ResearchProtocol,
)
from growbridge.control.agent_authority import (
    AgentAuthorityService,
    AgentWriteReceipt,
    UndoMismatchError,
)
from growbridge.control.driver import (
    ApplyReceipt,
    ChamberDriver,
    DriverValidationError,
    SetpointTarget,
    is_driver_simulated,
)
from growbridge.control.ledger import Ledger as ControlLedger
from growbridge.ports import Actor, Denied
from growbridge.workflow import denials
from growbridge.workflow.permissions import require_operator

NAMESPACE = "model_actions"
UNDO_WINDOW_SECONDS = 30 * 60.0  # 30 minutes simulated time (D-sim-ai-setpoint-autonomy rule 3)
MAX_UNREVIEWED_OUT_OF_SCOPE = 8  # per-project cap before out-of-scope writes pause (rule 3)

ModelActionKind = Literal["setpoint", "protocol_edit", "catalog_entry", "pointer_change", "undo"]
ReviewState = Literal["not_required", "pending_review", "approved", "vetoed", "reverted"]


class ModelActionState(StrEnum):
    PENDING = "pending"
    APPLIED = "applied"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    REVERTED = "reverted"
    APPROVED = "approved"
    VETOED = "vetoed"
    OVERRIDDEN = "overridden"


STEPS = (
    "CREATE TABLE model_actions("
    " action_id TEXT PRIMARY KEY,"
    " created_at REAL NOT NULL,"
    " project_id TEXT NOT NULL,"
    " round_id TEXT,"
    " experiment_id TEXT,"
    " stage_id TEXT,"
    " role TEXT NOT NULL,"
    " task_id TEXT NOT NULL DEFAULT '',"
    " run_id TEXT NOT NULL DEFAULT '',"
    " team_spec TEXT NOT NULL DEFAULT '',"
    " kind TEXT NOT NULL,"
    " device_id TEXT,"
    " target_key TEXT NOT NULL,"
    " previous_value REAL,"
    " target_value REAL,"
    " applied_value REAL,"
    " reason TEXT NOT NULL,"
    " authority_level TEXT,"
    " out_of_scope INTEGER NOT NULL DEFAULT 0,"
    " is_treatment_factor INTEGER NOT NULL DEFAULT 0,"
    " treatment_factor_name TEXT,"
    " protocol_deviation_id TEXT,"
    " state TEXT NOT NULL,"
    " review_state TEXT NOT NULL DEFAULT 'not_required',"
    " undo_window_until REAL,"
    " control_request_id TEXT,"
    " right_number INTEGER,"
    " signed_by_operator TEXT,"
    " reverts_action_id TEXT,"
    " reverted_by_action_id TEXT,"
    " reviewed_by TEXT,"
    " reviewed_at REAL,"
    " review_note TEXT,"
    " receipt_error TEXT,"
    " settled_at REAL"
    ")",
    "CREATE INDEX model_actions_project ON model_actions(project_id, created_at)",
    "CREATE INDEX model_actions_review ON model_actions(project_id, out_of_scope, review_state)",
    "CREATE INDEX model_actions_state ON model_actions(state)",
    "CREATE TABLE model_action_events("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " action_id TEXT NOT NULL,"
    " at REAL NOT NULL,"
    " event TEXT NOT NULL,"
    " actor TEXT NOT NULL,"
    " detail TEXT NOT NULL"
    ")",
    "CREATE INDEX model_action_events_action ON model_action_events(action_id, id)",
    "CREATE TABLE protocol_deviations("
    " deviation_id TEXT PRIMARY KEY,"
    " project_id TEXT NOT NULL,"
    " round_id TEXT,"
    " experiment_id TEXT,"
    " stage_id TEXT,"
    " device_id TEXT NOT NULL,"
    " action_id TEXT NOT NULL,"
    " variable TEXT NOT NULL,"
    " factor_name TEXT NOT NULL,"
    " previous_value REAL,"
    " new_value REAL NOT NULL,"
    " reason TEXT NOT NULL,"
    " actor_role TEXT NOT NULL,"
    " created_at REAL NOT NULL,"
    " conclusion_label TEXT NOT NULL DEFAULT 'exploratory',"
    " approved_by TEXT,"
    " approved_at REAL,"
    " approval_note TEXT"
    ")",
    "CREATE INDEX protocol_deviations_round ON protocol_deviations(round_id, created_at)",
    "CREATE INDEX protocol_deviations_stage ON protocol_deviations(stage_id, created_at)",
    "CREATE INDEX protocol_deviations_project ON protocol_deviations(project_id, created_at)",
)


# Canonical alias groups mapping protocol factor names to chamber variable keys.
_CANONICAL_FACTOR_ALIASES: Mapping[str, frozenset[str]] = {
    "air.temperature": frozenset({"air.temperature", "air_temperature", "temperature", "temp"}),
    "air.humidity": frozenset(
        {"air.humidity", "air_relative_humidity", "air_humidity", "humidity", "humi", "rh"}
    ),
    "air.co2": frozenset({"air.co2", "co2_concentration", "co2", "air_co2"}),
    "light.ppfd": frozenset(
        {"light.ppfd", "photosynthetic_photon_flux_density", "ppfd", "light", "actuator.light"}
    ),
    "light.spectrum.red": frozenset({"light.spectrum.red", "spectrum.red", "red", "red_fraction"}),
    "light.spectrum.blue": frozenset(
        {"light.spectrum.blue", "spectrum.blue", "blue", "blue_fraction"}
    ),
    "light.spectrum.far_red": frozenset(
        {"light.spectrum.far_red", "spectrum.far_red", "far_red", "far_red_fraction"}
    ),
    "light.spectrum.white": frozenset(
        {"light.spectrum.white", "spectrum.white", "white", "white_fraction"}
    ),
    "irrigation.volume_ml": frozenset(
        {"irrigation.volume_ml", "irrigation_volume", "irrigation", "watering"}
    ),
    "actuator.exhaust": frozenset({"actuator.exhaust", "exhaust"}),
    "actuator.fan": frozenset({"actuator.fan", "fan"}),
}


def _normalize_factor_key(name: str) -> str:
    return name.strip().lower().replace("-", "_").replace(" ", "_")


def match_treatment_factor(
    variable: str,
    *,
    protocol: ResearchProtocol | None = None,
    treatment_factors: Collection[str] | None = None,
    variable_catalog_key: str | None = None,
) -> str | None:
    """Return the matched treatment factor name if ``variable`` is a treatment factor of the
    active protocol/experiment, else ``None``."""
    factor_names: list[str] = []
    if treatment_factors:
        factor_names.extend(str(item) for item in treatment_factors if str(item).strip())
    if protocol is not None:
        for treatment in protocol.treatments:
            for key in treatment.factors:
                if key not in factor_names:
                    factor_names.append(key)
    if not factor_names:
        return None

    var_norm = _normalize_factor_key(variable)
    candidates = {var_norm, variable.strip().lower()}
    if variable_catalog_key:
        candidates.add(_normalize_factor_key(variable_catalog_key))
    for canonical_var, aliases in _CANONICAL_FACTOR_ALIASES.items():
        if variable.strip().lower() == canonical_var or var_norm in aliases:
            candidates.update(aliases)

    for factor in factor_names:
        raw = factor.strip().lower()
        norm = _normalize_factor_key(factor)
        if raw in candidates or norm in candidates:
            return factor
    return None


class UndoConflictError(Exception):
    """Raised when an operator undo sees that the chamber's current value has changed since the
    AI edit (design §5.6: show the operator the current value unless ``force=True``)."""

    def __init__(
        self,
        *,
        action_id: str,
        variable: str,
        expected_value: float,
        current_value: float | None,
        previous_value: float,
    ) -> None:
        super().__init__(
            f"cannot directly undo {action_id}: {variable} is currently {current_value!r}, "
            f"expected {expected_value!r} (original was {previous_value!r})"
        )
        self.action_id = action_id
        self.variable = variable
        self.expected_value = expected_value
        self.current_value = current_value
        self.previous_value = previous_value


class ModelActionRecord(Model):
    """Immutable view of one row in the append-only ``model_actions`` ledger."""

    action_id: str
    created_at: float
    project_id: str
    round_id: str | None = None
    experiment_id: str | None = None
    stage_id: str | None = None
    role: str
    task_id: str = ""
    run_id: str = ""
    team_spec: str = ""
    kind: ModelActionKind
    device_id: str | None = None
    target_key: str
    previous_value: float | None = None
    target_value: float | None = None
    applied_value: float | None = None
    reason: str
    authority_level: AuthorityLevel | None = None
    out_of_scope: bool = False
    is_treatment_factor: bool = False
    treatment_factor_name: str | None = None
    protocol_deviation_id: str | None = None
    state: ModelActionState
    review_state: ReviewState = "not_required"
    undo_window_until: float | None = None
    control_request_id: str | None = None
    right_number: int | None = None
    signed_by_operator: str | None = None
    reverts_action_id: str | None = None
    reverted_by_action_id: str | None = None
    reviewed_by: str | None = None
    reviewed_at: float | None = None
    review_note: str | None = None
    receipt_error: str | None = None
    settled_at: float | None = None

    def within_undo_window(self, now: float) -> bool:
        return self.undo_window_until is not None and now <= self.undo_window_until


class ProtocolDeviation(Model):
    """Mandatory append-only deviation record created whenever AI alters a treatment factor."""

    deviation_id: str
    project_id: str
    round_id: str | None = None
    experiment_id: str | None = None
    stage_id: str | None = None
    device_id: str
    action_id: str
    variable: str
    factor_name: str
    previous_value: float | None = None
    new_value: float
    reason: str
    actor_role: str
    created_at: float
    conclusion_label: Label = "exploratory"
    approved_by: str | None = None
    approved_at: float | None = None
    approval_note: str | None = None


@dataclass(frozen=True)
class SetpointExecutionResult:
    """Combined workflow + control outcome of an AI simulated-chamber setpoint write."""

    action: ModelActionRecord
    receipt: AgentWriteReceipt
    deviation: ProtocolDeviation | None
    within_undo_window: bool
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class UndoResult:
    """Result of an operator-signed one-click undo (records a NEW action; preserves history)."""

    original_action: ModelActionRecord
    undo_action: ModelActionRecord
    driver_receipt: ApplyReceipt
    within_undo_window: bool


class ModelActionLedger:
    """Workflow-side durable write-ahead ledger for AI setpoint edits, post-hoc review queue,
    operator-signed undo, crash reconciliation, and treatment-factor protocol deviations."""

    def __init__(
        self,
        db: Database,
        clock: Clock,
        *,
        autonomy_check: Callable[[str], bool] | None = None,
        access: Any | None = None,
        project_owner_check: Callable[[Actor, str], None] | None = None,
        undo_window_seconds: float = UNDO_WINDOW_SECONDS,
        max_unreviewed_out_of_scope: int = MAX_UNREVIEWED_OUT_OF_SCOPE,
    ) -> None:
        self.db = db
        self.clock = clock
        self._autonomy_check = autonomy_check
        self._access = access
        self._project_owner_check = project_owner_check
        self.undo_window_seconds = float(undo_window_seconds)
        self.max_unreviewed_out_of_scope = int(max_unreviewed_out_of_scope)
        db.migrate(NAMESPACE, STEPS)

    def _require_project_access(self, actor: Actor, project_id: str) -> None:
        """Enforce multi-user project ownership when Access or an ownership guard is bound."""
        if self._access is not None:
            hidden = lambda: denials.unknown("project", project_id)  # noqa: E731
            self._access.require_project(actor, project_id, hidden)
        if self._project_owner_check is not None:
            self._project_owner_check(actor, project_id)

    # --- queries ------------------------------------------------------------------------------

    def get(self, action_id: str) -> ModelActionRecord | None:
        row = self.db.one("SELECT * FROM model_actions WHERE action_id = ?", (action_id,))
        return None if row is None else _action_from_row(row)

    def events(self, action_id: str) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM model_action_events WHERE action_id = ? ORDER BY id",
            (action_id,),
        )
        return [
            {
                "id": int(row["id"]),
                "action_id": str(row["action_id"]),
                "at": float(row["at"]),
                "event": str(row["event"]),
                "actor": str(row["actor"]),
                "detail": json.loads(row["detail"]),
            }
            for row in rows
        ]

    def list_for_project(self, project_id: str) -> list[ModelActionRecord]:
        rows = self.db.query(
            "SELECT * FROM model_actions WHERE project_id = ? ORDER BY created_at, rowid",
            (project_id,),
        )
        return [_action_from_row(row) for row in rows]

    def unreviewed_out_of_scope(self, project_id: str) -> list[ModelActionRecord]:
        """Unreviewed out-of-scope edits counting toward the per-project cap of 8."""
        rows = self.db.query(
            "SELECT * FROM model_actions"
            " WHERE project_id = ? AND out_of_scope = 1 AND review_state = 'pending_review'"
            " AND state IN ('pending', 'applied', 'unknown')"
            " ORDER BY created_at, rowid",
            (project_id,),
        )
        return [_action_from_row(row) for row in rows]

    def unreviewed_out_of_scope_count(
        self, project_id: str, *, exclude_action_id: str | None = None
    ) -> int:
        if exclude_action_id is not None:
            row = self.db.one(
                "SELECT COUNT(*) AS n FROM model_actions"
                " WHERE project_id = ? AND out_of_scope = 1 AND review_state = 'pending_review'"
                " AND state IN ('pending', 'applied', 'unknown') AND action_id != ?",
                (project_id, exclude_action_id),
            )
        else:
            row = self.db.one(
                "SELECT COUNT(*) AS n FROM model_actions"
                " WHERE project_id = ? AND out_of_scope = 1 AND review_state = 'pending_review'"
                " AND state IN ('pending', 'applied', 'unknown')",
                (project_id,),
            )
        return int(row["n"]) if row is not None else 0

    def _check_out_of_scope_cap(
        self, project_id: str, *, exclude_action_id: str | None = None
    ) -> None:
        unreviewed = self.unreviewed_out_of_scope_count(
            project_id, exclude_action_id=exclude_action_id
        )
        if unreviewed >= self.max_unreviewed_out_of_scope:
            raise Denied(
                "quota",
                f"project {project_id} reached the limit of "
                f"{self.max_unreviewed_out_of_scope} unreviewed out-of-scope edits; "
                "further out-of-scope edits are paused until an operator reviews them",
                reason="quota_proposal_limit",
                params={"max_proposals": self.max_unreviewed_out_of_scope},
            )

    def out_of_scope_paused(self, project_id: str) -> bool:
        """True when the project reached its unreviewed out-of-scope cap (default 8)."""
        return self.unreviewed_out_of_scope_count(project_id) >= self.max_unreviewed_out_of_scope

    def highlighted_undo_queue(self, project_id: str) -> list[ModelActionRecord]:
        """Unreviewed out-of-scope actions still inside their 30-minute undo window."""
        now = self.clock.now()
        return [
            item
            for item in self.unreviewed_out_of_scope(project_id)
            if item.within_undo_window(now)
        ]

    def pending_actions(self) -> list[ModelActionRecord]:
        rows = self.db.query(
            "SELECT * FROM model_actions WHERE state = ? ORDER BY created_at, rowid",
            (ModelActionState.PENDING.value,),
        )
        return [_action_from_row(row) for row in rows]

    # --- deviations & exploratory downgrade ---------------------------------------------------

    def get_deviation(self, deviation_id: str) -> ProtocolDeviation | None:
        row = self.db.one(
            "SELECT * FROM protocol_deviations WHERE deviation_id = ?", (deviation_id,)
        )
        return None if row is None else _deviation_from_row(row)

    def deviations_for_round(self, round_id: str) -> list[ProtocolDeviation]:
        rows = self.db.query(
            "SELECT * FROM protocol_deviations WHERE round_id = ? ORDER BY created_at, rowid",
            (round_id,),
        )
        return [_deviation_from_row(row) for row in rows]

    def deviations_for_stage(self, stage_id: str) -> list[ProtocolDeviation]:
        rows = self.db.query(
            "SELECT * FROM protocol_deviations WHERE stage_id = ? ORDER BY created_at, rowid",
            (stage_id,),
        )
        return [_deviation_from_row(row) for row in rows]

    def deviations_for_project(self, project_id: str) -> list[ProtocolDeviation]:
        rows = self.db.query(
            "SELECT * FROM protocol_deviations WHERE project_id = ? ORDER BY created_at, rowid",
            (project_id,),
        )
        return [_deviation_from_row(row) for row in rows]

    def has_unapproved_deviation(
        self,
        *,
        round_id: str | None = None,
        stage_id: str | None = None,
        experiment_id: str | None = None,
    ) -> bool:
        if round_id is not None:
            row = self.db.one(
                "SELECT 1 FROM protocol_deviations"
                " WHERE round_id = ? AND approved_at IS NULL LIMIT 1",
                (round_id,),
            )
            if row is not None:
                return True
        if stage_id is not None:
            row = self.db.one(
                "SELECT 1 FROM protocol_deviations"
                " WHERE stage_id = ? AND approved_at IS NULL LIMIT 1",
                (stage_id,),
            )
            if row is not None:
                return True
        if experiment_id is not None:
            row = self.db.one(
                "SELECT 1 FROM protocol_deviations"
                " WHERE experiment_id = ? AND approved_at IS NULL LIMIT 1",
                (experiment_id,),
            )
            if row is not None:
                return True
        return False

    def round_conclusion_label(
        self,
        round_id: str,
        *,
        base_label: Label = "confirmatory",
        stage_id: str | None = None,
    ) -> Label:
        """Downgrade a round's conclusion to ``exploratory`` whenever any unapproved treatment
        factor deviation exists (D-sim-ai-setpoint-autonomy rule 5)."""
        if self.has_unapproved_deviation(round_id=round_id, stage_id=stage_id):
            return "exploratory"
        return base_label

    def approve_deviation(
        self, deviation_id: str, actor: Actor, *, note: str = ""
    ) -> ProtocolDeviation:
        """Project-owner sign-off on a treatment-factor protocol deviation (idempotent once
        approved; never appends bogus duplicate audit events)."""
        now = self.clock.now()
        require_operator(actor, now)
        existing = self.get_deviation(deviation_id)
        if existing is None:
            raise Denied(
                "state",
                f"unknown protocol deviation {deviation_id}",
                reason="record_not_found",
                params={"record_kind": "protocol_deviation", "record_id": deviation_id},
            )
        self._require_project_access(actor, existing.project_id)
        if existing.approved_at is not None:
            return existing
        with self.db.transaction():
            cursor = self.db.execute(
                "UPDATE protocol_deviations SET approved_by = ?, approved_at = ?, approval_note = ?"
                " WHERE deviation_id = ? AND approved_at IS NULL",
                (actor.id, now, note.strip(), deviation_id),
            )
            if cursor.rowcount > 0:
                self._append_event(
                    existing.action_id,
                    now,
                    "deviation_approved",
                    actor.id,
                    {"deviation_id": deviation_id, "note": note.strip()},
                )
        updated = self.get_deviation(deviation_id)
        assert updated is not None
        return updated

    # --- Step 1: Write-ahead pending intent ---------------------------------------------------

    def record_pending_intent(
        self,
        *,
        project_id: str,
        role: str,
        task_id: str,
        run_id: str,
        device_id: str,
        variable: str,
        previous_value: float | None,
        target_value: float,
        reason: str,
        authority_level: AuthorityLevel,
        out_of_scope: bool,
        is_treatment_factor: bool,
        treatment_factor_name: str | None = None,
        right_number: int | None = None,
        control_request_id: str | None = None,
        round_id: str | None = None,
        experiment_id: str | None = None,
        stage_id: str | None = None,
        team_spec: str = "",
    ) -> ModelActionRecord:
        """Persist a ``pending`` intent row atomically (checking autonomy and the 8-item
        unreviewed out-of-scope cap inside the same transaction)."""
        if not reason.strip():
            raise Denied(
                "param",
                "reason is required before recording a model setpoint action",
                reason="param_required",
                params={"field": "reason"},
            )
        now = self.clock.now()
        action_id = new_id("mact")
        req_id = control_request_id or new_id("areq")
        review_state: ReviewState = "pending_review" if out_of_scope else "not_required"
        undo_until = now + self.undo_window_seconds if out_of_scope else None

        with self.db.transaction():
            if self._autonomy_check is not None:
                try:
                    enabled = bool(self._autonomy_check(project_id))
                except Exception:
                    enabled = False
                if not enabled:
                    raise Denied(
                        "state",
                        f"autonomy is off for project {project_id}",
                        reason="autonomy_off",
                        params={"project_id": project_id},
                    )
            if out_of_scope:
                self._check_out_of_scope_cap(project_id)
            self.db.execute(
                "INSERT INTO model_actions("
                " action_id, created_at, project_id, round_id, experiment_id, stage_id,"
                " role, task_id, run_id, team_spec, kind, device_id, target_key,"
                " previous_value, target_value, applied_value, reason, authority_level,"
                " out_of_scope, is_treatment_factor, treatment_factor_name, protocol_deviation_id,"
                " state, review_state, undo_window_until, control_request_id, right_number,"
                " signed_by_operator, reverts_action_id, reverted_by_action_id,"
                " reviewed_by, reviewed_at, review_note, receipt_error, settled_at"
                ") VALUES ("
                " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL,"
                " ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL"
                ")",
                (
                    action_id,
                    now,
                    project_id,
                    round_id,
                    experiment_id,
                    stage_id,
                    role,
                    task_id,
                    run_id,
                    team_spec,
                    "setpoint",
                    device_id,
                    variable,
                    previous_value,
                    float(target_value),
                    reason.strip(),
                    authority_level.value,
                    int(out_of_scope),
                    int(is_treatment_factor),
                    treatment_factor_name,
                    ModelActionState.PENDING.value,
                    review_state,
                    undo_until,
                    req_id,
                    right_number,
                ),
            )
            self._append_event(
                action_id,
                now,
                "intent_recorded",
                role,
                {
                    "device_id": device_id,
                    "variable": variable,
                    "previous_value": previous_value,
                    "target_value": float(target_value),
                    "out_of_scope": out_of_scope,
                    "is_treatment_factor": is_treatment_factor,
                    "control_request_id": req_id,
                },
            )
        stored = self.get(action_id)
        assert stored is not None
        return stored

    # --- Step 3: Finalize receipt (monotonic PENDING -> terminal) & protocol deviation --------

    def finalize_receipt(
        self,
        action_id: str,
        *,
        state: Literal["applied", "rejected", "unknown"] | ModelActionState,
        applied_value: float | None = None,
        actual_previous_value: float | None = None,
        actual_out_of_scope: bool | None = None,
        error: str | None = None,
        actor_label: str = "system",
        event_name: str | None = None,
    ) -> tuple[ModelActionRecord, ProtocolDeviation | None]:
        """Record the device write receipt for a ``PENDING`` model action.

        Terminal rows are immutable: calling ``finalize_receipt`` on an already-settled action is
        refused. Syncs actual inside-gate ``previous_value`` and ``out_of_scope`` before settling,
        and creates a ``ProtocolDeviation`` when an applied/unknown edit touched a treatment factor.
        """
        existing = self.get(action_id)
        if existing is None:
            raise Denied(
                "state",
                f"unknown model action {action_id}",
                reason="record_not_found",
                params={"record_kind": "model_action", "record_id": action_id},
            )
        if existing.state is not ModelActionState.PENDING:
            raise Denied(
                "state",
                f"model action {action_id} is already finalized ({existing.state.value})",
                reason="stage_changed_concurrently",
                params={"stage_id": action_id},
            )

        final_state = ModelActionState(state)
        now = self.clock.now()
        deviation: ProtocolDeviation | None = None

        effective_out_of_scope = (
            bool(actual_out_of_scope) if actual_out_of_scope is not None else existing.out_of_scope
        )
        effective_previous = (
            actual_previous_value if actual_previous_value is not None else existing.previous_value
        )
        review_state = existing.review_state
        undo_until = existing.undo_window_until
        if final_state is ModelActionState.REJECTED:
            review_state = "not_required"
        elif effective_out_of_scope and existing.kind == "setpoint":
            review_state = "pending_review"
            if undo_until is None:
                undo_until = now + self.undo_window_seconds

        with self.db.transaction():
            deviation_id = existing.protocol_deviation_id
            if (
                existing.is_treatment_factor
                and final_state in (ModelActionState.APPLIED, ModelActionState.UNKNOWN)
                and deviation_id is None
                and existing.device_id is not None
            ):
                deviation_id = new_id("pdev")
                new_val = (
                    float(applied_value)
                    if applied_value is not None
                    else float(existing.target_value or 0.0)
                )
                factor_name = existing.treatment_factor_name or existing.target_key
                self.db.execute(
                    "INSERT INTO protocol_deviations("
                    " deviation_id, project_id, round_id, experiment_id, stage_id,"
                    " device_id, action_id, variable, factor_name, previous_value,"
                    " new_value, reason, actor_role, created_at, conclusion_label"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'exploratory')",
                    (
                        deviation_id,
                        existing.project_id,
                        existing.round_id,
                        existing.experiment_id,
                        existing.stage_id,
                        existing.device_id,
                        existing.action_id,
                        existing.target_key,
                        factor_name,
                        effective_previous,
                        new_val,
                        existing.reason,
                        existing.role,
                        now,
                    ),
                )
            cursor = self.db.execute(
                "UPDATE model_actions SET state = ?,"
                " previous_value = ?,"
                " applied_value = COALESCE(?, applied_value),"
                " out_of_scope = ?,"
                " review_state = ?,"
                " undo_window_until = ?,"
                " protocol_deviation_id = COALESCE(?, protocol_deviation_id),"
                " receipt_error = ?, settled_at = ?"
                " WHERE action_id = ? AND state = ?",
                (
                    final_state.value,
                    effective_previous,
                    applied_value,
                    int(effective_out_of_scope),
                    review_state,
                    undo_until,
                    deviation_id,
                    error,
                    now,
                    action_id,
                    ModelActionState.PENDING.value,
                ),
            )
            if cursor.rowcount == 0:
                raise Denied(
                    "state",
                    f"model action {action_id} was already finalized concurrently",
                    reason="stage_changed_concurrently",
                    params={"stage_id": action_id},
                )
            self._append_event(
                action_id,
                now,
                event_name or f"receipt_{final_state.value}",
                actor_label,
                {
                    "state": final_state.value,
                    "previous_value": effective_previous,
                    "applied_value": applied_value,
                    "out_of_scope": effective_out_of_scope,
                    "error": error,
                    "protocol_deviation_id": deviation_id,
                },
            )
            # If a pending undo action settled to APPLIED (e.g., via crash reconciliation),
            # also mark the original AI action as reverted without mutating its history.
            if (
                existing.kind == "undo"
                and final_state is ModelActionState.APPLIED
                and existing.reverts_action_id is not None
            ):
                self._mark_original_reverted(
                    original_action_id=existing.reverts_action_id,
                    undo_action_id=existing.action_id,
                    operator=existing.signed_by_operator or actor_label,
                    reason=existing.reason,
                    at=now,
                    within_window=False,
                )
        updated = self.get(action_id)
        assert updated is not None
        if updated.protocol_deviation_id is not None:
            deviation = self.get_deviation(updated.protocol_deviation_id)
        return updated, deviation

    def _mark_original_reverted(
        self,
        *,
        original_action_id: str,
        undo_action_id: str,
        operator: str,
        reason: str,
        at: float,
        within_window: bool,
    ) -> None:
        self.db.execute(
            "UPDATE model_actions SET review_state = 'reverted',"
            " reverted_by_action_id = ?, reviewed_by = ?, reviewed_at = ?,"
            " review_note = ? WHERE action_id = ? AND reverted_by_action_id IS NULL",
            (undo_action_id, operator, at, reason, original_action_id),
        )
        self._append_event(
            original_action_id,
            at,
            "reverted_by_operator",
            operator,
            {
                "undo_action_id": undo_action_id,
                "within_undo_window": within_window,
                "reason": reason,
            },
        )

    # --- End-to-end 3-phase write-ahead AI setpoint execution ---------------------------------

    async def execute_agent_setpoint(
        self,
        *,
        authority: AgentAuthorityService,
        right_number: int,
        driver: ChamberDriver,
        target: SetpointTarget,
        actor: Actor,
        task_id: str,
        run_id: str,
        team_spec: str = "",
        round_id: str | None = None,
        experiment_id: str | None = None,
        stage_id: str | None = None,
        protocol: ResearchProtocol | None = None,
        treatment_factors: Collection[str] | None = None,
    ) -> SetpointExecutionResult:
        """Execute one AI setpoint write using the 3-step write-ahead protocol:
        (1) persist ``pending`` intent in ``workflow`` DB;
        (2) submit through ``AgentAuthorityService`` with inside-gate TOCTOU cap guard;
        (3) sync actual inside-gate ``previous_value`` / ``out_of_scope`` and finalize receipt."""
        if not is_driver_simulated(driver):
            authority.evaluate_setpoint(
                right_number=right_number,
                driver=driver,
                target=target,
                actor=actor,
                current_value=None,
            )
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
        previous_value = readback.setpoints.get(target.variable)
        right, effective_level, out_of_scope = authority.evaluate_setpoint(
            right_number=right_number,
            driver=driver,
            target=target,
            actor=actor,
            current_value=previous_value,
        )

        spec = driver.capabilities().variable(target.variable)
        matched_factor = match_treatment_factor(
            target.variable,
            protocol=protocol,
            treatment_factors=treatment_factors,
            variable_catalog_key=spec.catalog_key if spec is not None else None,
        )
        is_treatment_factor = matched_factor is not None

        # Step 1: persist PENDING intent BEFORE calling the device driver.
        pending = self.record_pending_intent(
            project_id=right.project_id,
            role=actor.id,
            task_id=task_id,
            run_id=run_id,
            device_id=right.device_id,
            variable=target.variable,
            previous_value=previous_value,
            target_value=target.value,
            reason=target.reason,
            authority_level=effective_level,
            out_of_scope=out_of_scope,
            is_treatment_factor=is_treatment_factor,
            treatment_factor_name=matched_factor,
            right_number=right.number,
            round_id=round_id,
            experiment_id=experiment_id,
            stage_id=stage_id,
            team_spec=team_spec,
        )

        def inside_gate_cap_guard(project_id: str) -> None:
            with self.db.transaction():
                self._check_out_of_scope_cap(project_id, exclude_action_id=pending.action_id)

        # Step 2: execute via control authority layer (re-checks cap inside gate).
        try:
            receipt = await authority.submit_agent_setpoint(
                right_number=right.number,
                driver=driver,
                target=target,
                actor=actor,
                request_id=pending.control_request_id,
                model_action_id=pending.action_id,
                out_of_scope_guard=inside_gate_cap_guard,
            )
        except (Denied, DriverValidationError) as error:
            self.finalize_receipt(
                pending.action_id,
                state=ModelActionState.REJECTED,
                error=str(error),
                actor_label=actor.id,
            )
            raise
        except BaseException as error:
            ctrl = (
                authority.ledger.agent_write(pending.control_request_id)
                if pending.control_request_id
                else None
            )
            settled = (
                ModelActionState.UNKNOWN
                if ctrl is not None and ctrl.state in (ActionState.MAYBE_SENT, ActionState.UNKNOWN)
                else ModelActionState.REJECTED
            )
            self.finalize_receipt(
                pending.action_id,
                state=settled,
                error=f"{type(error).__name__}: {error}",
                actor_label=actor.id,
            )
            raise

        # Step 3: translate control ActionState -> workflow receipt and sync inside-gate facts.
        if receipt.state is ActionState.CONFIRMED:
            wf_state = ModelActionState.APPLIED
        elif receipt.state is ActionState.UNKNOWN:
            wf_state = ModelActionState.UNKNOWN
        else:
            wf_state = ModelActionState.REJECTED

        final_action, deviation = self.finalize_receipt(
            pending.action_id,
            state=wf_state,
            applied_value=receipt.applied_value,
            actual_previous_value=receipt.previous_value,
            actual_out_of_scope=receipt.out_of_scope,
            error=receipt.error,
            actor_label=actor.id,
        )
        warnings: list[str] = []
        if is_treatment_factor and deviation is not None:
            warnings.append(
                f"variable {target.variable!r} is treatment factor {matched_factor!r}; "
                f"recorded as protocol deviation {deviation.deviation_id} and round downgraded "
                "to exploratory until approved by project owner"
            )
        if final_action.out_of_scope:
            warnings.append(
                f"out-of-scope L2 edit queued for post-hoc review with "
                f"{int(self.undo_window_seconds // 60)}-minute undo window"
            )
        return SetpointExecutionResult(
            action=final_action,
            receipt=receipt,
            deviation=deviation,
            within_undo_window=final_action.within_undo_window(self.clock.now()),
            warnings=tuple(warnings),
        )

    # --- Startup / crash reconciliation -------------------------------------------------------

    def reconcile_pending(
        self, control_ledger: ControlLedger
    ) -> list[tuple[ModelActionRecord, ProtocolDeviation | None]]:
        """Reconcile any ``pending`` workflow intents (both AI edits and operator undos) against
        ``control_agent_writes`` after a restart or crash (D-sim-ai-setpoint-autonomy rule 6).

        - Control ``CONFIRMED`` -> workflow ``APPLIED`` (+ deviation or original-undo link).
        - Control ``MAYBE_SENT`` -> control ``UNKNOWN`` (never replayed!), workflow ``UNKNOWN``.
        - Control ``UNKNOWN`` -> workflow ``UNKNOWN``.
        - Control ``FAILED`` / ``VOID`` / absent -> workflow ``REJECTED`` (not applied).
        """
        reconciled: list[tuple[ModelActionRecord, ProtocolDeviation | None]] = []
        now = self.clock.now()
        for pending in self.pending_actions():
            ctrl = (
                control_ledger.agent_write(pending.control_request_id)
                if pending.control_request_id
                else None
            )
            if ctrl is None:
                ctrl = control_ledger.agent_write_by_action(pending.action_id)

            if ctrl is None:
                outcome = self.finalize_receipt(
                    pending.action_id,
                    state=ModelActionState.REJECTED,
                    error="reconciled after restart: no control write was dispatched",
                    actor_label="system:reconcile",
                    event_name="reconciled_rejected",
                )
                reconciled.append(outcome)
                continue

            ctrl_state = ctrl.state
            if ctrl_state is ActionState.CONFIRMED:
                outcome = self.finalize_receipt(
                    pending.action_id,
                    state=ModelActionState.APPLIED,
                    applied_value=ctrl.applied_value,
                    actual_previous_value=ctrl.previous_value,
                    actual_out_of_scope=ctrl.out_of_scope,
                    actor_label="system:reconcile",
                    event_name="reconciled_applied",
                )
            elif ctrl_state is ActionState.MAYBE_SENT:
                with control_ledger.transaction():
                    control_ledger.update_agent_write(
                        ctrl.request_id,
                        state=ActionState.UNKNOWN,
                        settled_at=now,
                        error="process stopped before receipt was stored; not replayed",
                        error_code="lost_receipt",
                    )
                outcome = self.finalize_receipt(
                    pending.action_id,
                    state=ModelActionState.UNKNOWN,
                    actual_previous_value=ctrl.previous_value,
                    actual_out_of_scope=ctrl.out_of_scope,
                    error="reconciled after restart: control write was maybe_sent (not replayed)",
                    actor_label="system:reconcile",
                    event_name="reconciled_unknown",
                )
            elif ctrl_state is ActionState.UNKNOWN:
                outcome = self.finalize_receipt(
                    pending.action_id,
                    state=ModelActionState.UNKNOWN,
                    actual_previous_value=ctrl.previous_value,
                    actual_out_of_scope=ctrl.out_of_scope,
                    error=ctrl.error or "reconciled after restart: control result unknown",
                    actor_label="system:reconcile",
                    event_name="reconciled_unknown",
                )
            else:
                if ctrl_state is ActionState.PENDING:
                    with control_ledger.transaction():
                        control_ledger.update_agent_write(
                            ctrl.request_id,
                            state=ActionState.VOID,
                            settled_at=now,
                            error="process stopped before action was sent",
                            error_code="void_restart",
                        )
                outcome = self.finalize_receipt(
                    pending.action_id,
                    state=ModelActionState.REJECTED,
                    error=ctrl.error or "reconciled after restart: control write not applied",
                    actor_label="system:reconcile",
                    event_name="reconciled_rejected",
                )
            reconciled.append(outcome)
        return reconciled

    # --- Post-hoc review & serialized operator-signed one-click undo --------------------------

    def review_action(
        self,
        action_id: str,
        actor: Actor,
        decision: Literal["approve", "veto"],
        *,
        note: str = "",
    ) -> ModelActionRecord:
        """Operator review (approve or veto) of a ``pending_review`` out-of-scope action.

        Terminal review states are immutable: already reviewed/reverted actions cannot be
        overwritten. Neither approving nor vetoing stops a stage or deletes any record.
        """
        now = self.clock.now()
        require_operator(actor, now)
        if decision not in ("approve", "veto"):
            raise Denied(
                "param",
                f"review decision must be 'approve' or 'veto', got {decision!r}",
                reason="param_not_in_choices",
                params={"field": "decision", "choices": ["approve", "veto"]},
            )
        existing = self.get(action_id)
        if existing is None:
            raise Denied(
                "state",
                f"unknown model action {action_id}",
                reason="record_not_found",
                params={"record_kind": "model_action", "record_id": action_id},
            )
        self._require_project_access(actor, existing.project_id)
        if (
            existing.state not in (ModelActionState.APPLIED, ModelActionState.UNKNOWN)
            or existing.review_state != "pending_review"
        ):
            raise Denied(
                "state",
                f"action {action_id} is not awaiting review "
                f"(state={existing.state.value}, review_state={existing.review_state})",
                reason="stage_changed_concurrently",
                params={"stage_id": action_id},
            )

        new_review_state: ReviewState = "approved" if decision == "approve" else "vetoed"
        with self.db.transaction():
            cursor = self.db.execute(
                "UPDATE model_actions SET review_state = ?, reviewed_by = ?, reviewed_at = ?,"
                " review_note = ? WHERE action_id = ? AND review_state = 'pending_review'",
                (new_review_state, actor.id, now, note.strip(), action_id),
            )
            if cursor.rowcount == 0:
                raise Denied(
                    "state",
                    f"action {action_id} review state changed concurrently",
                    reason="stage_changed_concurrently",
                    params={"stage_id": action_id},
                )
            self._append_event(
                action_id,
                now,
                f"reviewed_{new_review_state}",
                actor.id,
                {"decision": decision, "note": note.strip()},
            )
        updated = self.get(action_id)
        assert updated is not None
        return updated

    async def undo_action(
        self,
        action_id: str,
        actor: Actor,
        driver: ChamberDriver,
        *,
        authority: AgentAuthorityService,
        reason: str = "",
        force: bool = False,
    ) -> UndoResult:
        """One-click operator-signed undo of an AI setpoint edit on a simulated chamber.

        Serialized through ``authority.submit_operator_undo`` (checking ``is_driver_simulated``,
        acquiring the shared ``PriorityGate(URGENT)``, and writing to ``control_agent_writes``).
        Records a BRAND NEW action row signed by ``actor.id``, preserves original history
        immutably, forbids re-undoing an already-reverted action, and never stops a stage or
        deletes data.
        """
        now = self.clock.now()
        require_operator(actor, now)

        original = self.get(action_id)
        if original is None:
            raise Denied(
                "state",
                f"unknown model action {action_id}",
                reason="record_not_found",
                params={"record_kind": "model_action", "record_id": action_id},
            )
        self._require_project_access(actor, original.project_id)

        if (
            original.kind != "setpoint"
            or original.state is not ModelActionState.APPLIED
            or original.previous_value is None
        ):
            raise Denied(
                "param",
                f"action {action_id} cannot be undone"
                f" (kind={original.kind}, state={original.state.value})",
                reason="param_wrong_type",
                params={"field": "action_id", "expected_kind": "applied setpoint action"},
            )
        if original.reverted_by_action_id is not None or original.review_state == "reverted":
            raise Denied(
                "state",
                f"action {action_id} was already reverted by {original.reverted_by_action_id}",
                reason="stage_changed_concurrently",
                params={"stage_id": action_id},
            )
        if original.device_id != driver.driver_id:
            raise Denied(
                "scope",
                f"driver {driver.driver_id} does not match action device {original.device_id}",
                reason="unknown_device",
                params={"device_id": driver.driver_id},
            )
        if not is_driver_simulated(driver):
            raise Denied(
                "model_role",
                "real hardware undo must go through ControlService, not ModelActionLedger",
                reason="model_no_controls",
                params={"role": actor.id},
            )

        within_window = original.within_undo_window(now)
        undo_reason = reason.strip() or f"operator undo of {original.action_id}"
        undo_action_id = new_id("mact")
        undo_req_id = new_id("undo")
        expected_value = (
            original.applied_value if original.applied_value is not None else original.target_value
        )

        # Write-ahead: persist the NEW operator-signed undo row with control_request_id first.
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO model_actions("
                " action_id, created_at, project_id, round_id, experiment_id, stage_id,"
                " role, task_id, run_id, team_spec, kind, device_id, target_key,"
                " previous_value, target_value, applied_value, reason, authority_level,"
                " out_of_scope, is_treatment_factor, treatment_factor_name, protocol_deviation_id,"
                " state, review_state, undo_window_until, control_request_id, right_number,"
                " signed_by_operator, reverts_action_id, reverted_by_action_id,"
                " reviewed_by, reviewed_at, review_note, receipt_error, settled_at"
                ") VALUES ("
                " ?, ?, ?, ?, ?, ?, ?, '', '', '', 'undo', ?, ?, ?, ?, NULL, ?, NULL,"
                " 0, 0, NULL, NULL, ?, 'not_required', NULL, ?, 0,"
                " ?, ?, NULL, NULL, NULL, NULL, NULL, NULL"
                ")",
                (
                    undo_action_id,
                    now,
                    original.project_id,
                    original.round_id,
                    original.experiment_id,
                    original.stage_id,
                    f"operator:{actor.id}",
                    original.device_id,
                    original.target_key,
                    expected_value,
                    float(original.previous_value),
                    undo_reason,
                    ModelActionState.PENDING.value,
                    undo_req_id,
                    actor.id,
                    original.action_id,
                ),
            )
            self._append_event(
                undo_action_id,
                now,
                "undo_intent_recorded",
                actor.id,
                {
                    "reverts_action_id": original.action_id,
                    "variable": original.target_key,
                    "target_value": float(original.previous_value),
                    "control_request_id": undo_req_id,
                    "within_undo_window": within_window,
                },
            )

        try:
            dispatched = await authority.submit_operator_undo(
                driver=driver,
                project_id=original.project_id,
                variable=original.target_key,
                target_value=float(original.previous_value),
                expected_current=float(expected_value) if expected_value is not None else None,
                actor=actor,
                reason=undo_reason,
                request_id=undo_req_id,
                model_action_id=undo_action_id,
                force=force,
            )
        except UndoMismatchError as mismatch:
            self.finalize_receipt(
                undo_action_id,
                state=ModelActionState.REJECTED,
                actual_previous_value=mismatch.current_value,
                error=str(mismatch),
                actor_label=actor.id,
            )
            raise UndoConflictError(
                action_id=original.action_id,
                variable=mismatch.variable,
                expected_value=mismatch.expected_value,
                current_value=mismatch.current_value,
                previous_value=mismatch.previous_value,
            ) from mismatch
        except (Denied, DriverValidationError) as error:
            self.finalize_receipt(
                undo_action_id,
                state=ModelActionState.REJECTED,
                error=str(error),
                actor_label=actor.id,
            )
            raise
        except BaseException as error:
            ctrl = authority.ledger.agent_write(undo_req_id)
            settled = (
                ModelActionState.UNKNOWN
                if ctrl is not None and ctrl.state in (ActionState.MAYBE_SENT, ActionState.UNKNOWN)
                else ModelActionState.REJECTED
            )
            self.finalize_receipt(
                undo_action_id,
                state=settled,
                error=f"{type(error).__name__}: {error}",
                actor_label=actor.id,
            )
            raise

        driver_receipt = dispatched.driver_receipt
        settled_at = self.clock.now()
        if driver_receipt.state is ActionState.CONFIRMED:
            undo_state = ModelActionState.APPLIED
        elif driver_receipt.state is ActionState.UNKNOWN:
            undo_state = ModelActionState.UNKNOWN
        else:
            undo_state = ModelActionState.REJECTED

        with self.db.transaction():
            self.db.execute(
                "UPDATE model_actions SET state = ?, previous_value = ?, applied_value = ?,"
                " receipt_error = ?, settled_at = ? WHERE action_id = ? AND state = ?",
                (
                    undo_state.value,
                    dispatched.observed_previous_value,
                    driver_receipt.applied_value,
                    driver_receipt.error,
                    settled_at,
                    undo_action_id,
                    ModelActionState.PENDING.value,
                ),
            )
            self._append_event(
                undo_action_id,
                settled_at,
                f"undo_{undo_state.value}",
                actor.id,
                {
                    "reverts_action_id": original.action_id,
                    "applied_value": driver_receipt.applied_value,
                    "error": driver_receipt.error,
                },
            )
            if undo_state is ModelActionState.APPLIED:
                self._mark_original_reverted(
                    original_action_id=original.action_id,
                    undo_action_id=undo_action_id,
                    operator=actor.id,
                    reason=undo_reason,
                    at=settled_at,
                    within_window=within_window,
                )

        updated_original = self.get(original.action_id)
        updated_undo = self.get(undo_action_id)
        assert updated_original is not None and updated_undo is not None
        return UndoResult(
            original_action=updated_original,
            undo_action=updated_undo,
            driver_receipt=driver_receipt,
            within_undo_window=within_window,
        )

    # --- internal helpers ---------------------------------------------------------------------

    def _append_event(
        self, action_id: str, at: float, event: str, actor: str, detail: dict[str, Any]
    ) -> None:
        self.db.execute(
            "INSERT INTO model_action_events(action_id, at, event, actor, detail)"
            " VALUES (?, ?, ?, ?, ?)",
            (action_id, at, event, actor, json.dumps(detail, sort_keys=True, default=str)),
        )


def _action_from_row(row: Any) -> ModelActionRecord:
    raw_level = row["authority_level"]
    return ModelActionRecord(
        action_id=str(row["action_id"]),
        created_at=float(row["created_at"]),
        project_id=str(row["project_id"]),
        round_id=row["round_id"],
        experiment_id=row["experiment_id"],
        stage_id=row["stage_id"],
        role=str(row["role"]),
        task_id=str(row["task_id"]),
        run_id=str(row["run_id"]),
        team_spec=str(row["team_spec"]),
        kind=row["kind"],
        device_id=row["device_id"],
        target_key=str(row["target_key"]),
        previous_value=row["previous_value"],
        target_value=row["target_value"],
        applied_value=row["applied_value"],
        reason=str(row["reason"]),
        authority_level=AuthorityLevel(raw_level) if raw_level else None,
        out_of_scope=bool(row["out_of_scope"]),
        is_treatment_factor=bool(row["is_treatment_factor"]),
        treatment_factor_name=row["treatment_factor_name"],
        protocol_deviation_id=row["protocol_deviation_id"],
        state=ModelActionState(row["state"]),
        review_state=row["review_state"],
        undo_window_until=row["undo_window_until"],
        control_request_id=row["control_request_id"],
        right_number=row["right_number"],
        signed_by_operator=row["signed_by_operator"],
        reverts_action_id=row["reverts_action_id"],
        reverted_by_action_id=row["reverted_by_action_id"],
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        review_note=row["review_note"],
        receipt_error=row["receipt_error"],
        settled_at=row["settled_at"],
    )


def _deviation_from_row(row: Any) -> ProtocolDeviation:
    return ProtocolDeviation(
        deviation_id=str(row["deviation_id"]),
        project_id=str(row["project_id"]),
        round_id=row["round_id"],
        experiment_id=row["experiment_id"],
        stage_id=row["stage_id"],
        device_id=str(row["device_id"]),
        action_id=str(row["action_id"]),
        variable=str(row["variable"]),
        factor_name=str(row["factor_name"]),
        previous_value=row["previous_value"],
        new_value=float(row["new_value"]),
        reason=str(row["reason"]),
        actor_role=str(row["actor_role"]),
        created_at=float(row["created_at"]),
        conclusion_label=row["conclusion_label"],
        approved_by=row["approved_by"],
        approved_at=row["approved_at"],
        approval_note=row["approval_note"],
    )
