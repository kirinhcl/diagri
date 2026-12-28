"""6-chamber fleet manager with shared clock, multi-user isolation, AI write rights, and deviations.

Coordinates up to 6 (or custom count) full-capability ``GrowthChamber`` instances on a single
``FakeClock``, backed by a shared ``SharedImagerPool``. Enforces per-user chamber ownership
isolation across reads, writes, and imaging, AI write-right grants with human takeover/revocation,
and schedule-backed protocol-deviation tracking when locked experiment treatment factors change.

Architecture note (PR #246 alignment):
``WriteControlState`` is a sim-local binary AI write-right / human-takeover model for Track 1
evaluation scenarios; it does not replace Track C production ``RightKind.agent`` or L0-L3
authority/write-ahead-log governance defined in PR #246.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from growbridge.sim.chamber_model import (
    ChamberDisconnectedError,
    ChamberSafetyLimits,
    ChamberSetpoints,
    ChamberTelemetry,
    CropParams,
    FaultEvent,
    GrowthChamber,
    SafetyBoundaryError,
    SafetyCheckResult,
    SpectrumChannels,
    SubstrateState,
)
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.phenotyping import (
    CaptureRequest,
    ImagerModality,
    ImagerSpec,
    PhenotypeCaptureRecord,
    QuotaExceededError,
    SharedImagerPool,
    default_shared_imagers,
)

DEFAULT_CHAMBER_IDS: tuple[str, ...] = ("CH-01", "CH-02", "CH-03", "CH-04", "CH-05", "CH-06")

DEFAULT_FACTOR_TOLERANCES: dict[str, float] = {
    "temperature_c": 0.5,
    "humidity_rh": 2.0,
    "co2_ppm": 15.0,
    "ppfd_umol": 5.0,
    "spectrum_red": 0.02,
    "spectrum_blue": 0.02,
    "spectrum_far_red": 0.02,
    "spectrum_white": 0.02,
}


class ActorRole(StrEnum):
    """Role of an actor issuing commands against the chamber fleet."""

    AI_AGENT = "ai_agent"
    HUMAN_OPERATOR = "human_operator"
    ADMIN = "admin"


@dataclass(frozen=True)
class ActorContext:
    """Identity and role of the caller for permission isolation and audit logging."""

    actor_id: str
    user_id: str
    role: ActorRole = ActorRole.AI_AGENT


class PermissionDeniedError(PermissionError):
    """Raised when a user/actor attempts to access or modify another user's chamber."""

    def __init__(self, actor: ActorContext, chamber_id: str, owner_user_id: str) -> None:
        self.actor = actor
        self.chamber_id = chamber_id
        self.owner_user_id = owner_user_id
        super().__init__(
            f"actor '{actor.actor_id}' (user '{actor.user_id}') cannot access chamber "
            f"'{chamber_id}' owned by '{owner_user_id}'"
        )


class WriteRightRevokedError(PermissionError):
    """Raised when an AI agent tries to write to a chamber whose AI write right is revoked."""

    def __init__(self, actor: ActorContext, chamber_id: str, reason: str) -> None:
        self.actor = actor
        self.chamber_id = chamber_id
        self.reason = reason
        super().__init__(
            f"AI write right revoked on chamber '{chamber_id}' for actor '{actor.actor_id}': "
            f"{reason}"
        )


@dataclass(frozen=True)
class PhotoperiodSchedule:
    """Authoritative daily photoperiod schedule used to validate ``ppfd_umol`` transitions.

    During the dawn and dusk ramp windows, ``ppfd_umol`` may legally transition between ``0`` and
    ``day_ppfd_umol``. During the daytime plateau it must hold ``day_ppfd_umol ± tol``; during
    the dark period it must hold ``0 ± tol``. Callers cannot bypass this check via a boolean flag.
    """

    start_hour: float = 6.0
    end_hour: float = 22.0
    dawn_ramp_hours: float = 3.0
    dusk_ramp_hours: float = 3.0

    def allowed_ppfd_bounds(
        self, elapsed_seconds: float, day_ppfd_umol: float, tol: float
    ) -> tuple[float, float, float]:
        """Return ``(min_allowed, max_allowed, expected_reference)`` at ``elapsed_seconds``."""
        hour = (elapsed_seconds % 86400.0) / 3600.0
        dawn_end = self.start_hour + self.dawn_ramp_hours
        dusk_start = self.end_hour - self.dusk_ramp_hours

        if self.start_hour <= hour < dawn_end:
            return (0.0, day_ppfd_umol + tol, day_ppfd_umol)
        if dawn_end <= hour < dusk_start:
            return (max(0.0, day_ppfd_umol - tol), day_ppfd_umol + tol, day_ppfd_umol)
        if dusk_start <= hour < self.end_hour:
            return (0.0, day_ppfd_umol + tol, day_ppfd_umol)
        return (0.0, tol, 0.0)


@dataclass(frozen=True)
class ChamberAllocation:
    """Ownership and protocol assignment for a single chamber in a multi-user fleet."""

    chamber_id: str
    owner_user_id: str
    experiment_id: str
    treatment_id: str
    protocol_factors: dict[str, float] = field(default_factory=dict)
    factor_tolerances: dict[str, float] = field(default_factory=dict)
    photoperiod: PhotoperiodSchedule | None = None
    initial_setpoints: ChamberSetpoints = field(default_factory=ChamberSetpoints)
    crop_params: CropParams = field(default_factory=CropParams)
    initial_substrate: SubstrateState | None = None
    faults: tuple[FaultEvent, ...] = ()
    ai_write_enabled: bool = True


@dataclass
class WriteControlState:
    """Per-chamber AI write authorization and human takeover state."""

    ai_write_enabled: bool = True
    active_grant_id: str | None = "grant-init"
    human_takeover_active: bool = False
    takeover_by: str | None = None
    takeover_reason: str | None = None
    takeover_at: float | None = None
    revocation_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ai_write_enabled": self.ai_write_enabled,
            "active_grant_id": self.active_grant_id,
            "human_takeover_active": self.human_takeover_active,
            "takeover_by": self.takeover_by,
            "takeover_reason": self.takeover_reason,
            "takeover_at": None if self.takeover_at is None else round(self.takeover_at, 3),
            "revocation_count": self.revocation_count,
        }


@dataclass(frozen=True)
class ProtocolDeviation:
    """Audit record produced when a command alters a chamber's locked treatment factor."""

    timestamp: float
    chamber_id: str
    experiment_id: str
    treatment_id: str
    actor_id: str
    user_id: str
    factor: str
    expected: float
    actual: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": round(self.timestamp, 3),
            "chamber_id": self.chamber_id,
            "experiment_id": self.experiment_id,
            "treatment_id": self.treatment_id,
            "actor_id": self.actor_id,
            "user_id": self.user_id,
            "factor": self.factor,
            "expected": round(self.expected, 4),
            "actual": round(self.actual, 4),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FleetAuditEntry:
    """Structured audit log entry for every fleet action, denial, takeover, or fault."""

    timestamp: float
    action: str
    chamber_id: str
    actor_id: str
    user_id: str
    role: str
    allowed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": round(self.timestamp, 3),
            "action": self.action,
            "chamber_id": self.chamber_id,
            "actor_id": self.actor_id,
            "user_id": self.user_id,
            "role": self.role,
            "allowed": self.allowed,
            "detail": self.detail,
        }


class ChamberFleet:
    """Multi-chamber (default 6) simulator sharing one FakeClock and one SharedImagerPool."""

    def __init__(
        self,
        allocations: tuple[ChamberAllocation, ...],
        *,
        clock: FakeClock | None = None,
        seed: int = 20261228,
        safety_limits: ChamberSafetyLimits | None = None,
        imagers: tuple[ImagerSpec, ...] | None = None,
        sensor_noise: bool = True,
    ) -> None:
        if not allocations:
            raise ValueError("ChamberFleet requires at least one ChamberAllocation")
        self.clock = clock if clock is not None else FakeClock(now=START)
        self.start_time = self.clock.now()
        self.seed = seed
        self.safety_limits = safety_limits or ChamberSafetyLimits()

        self.allocations: dict[str, ChamberAllocation] = {}
        self.chambers: dict[str, GrowthChamber] = {}
        self.write_controls: dict[str, WriteControlState] = {}
        self._grant_seq = 0

        for idx, alloc in enumerate(allocations):
            if alloc.chamber_id in self.allocations:
                raise ValueError(f"duplicate chamber_id '{alloc.chamber_id}'")
            self.allocations[alloc.chamber_id] = alloc
            self.chambers[alloc.chamber_id] = GrowthChamber(
                alloc.chamber_id,
                clock=self.clock,
                seed=seed + (idx + 1) * 1009,
                initial_setpoints=alloc.initial_setpoints,
                safety_limits=self.safety_limits,
                crop_params=alloc.crop_params,
                initial_substrate=alloc.initial_substrate,
                faults=alloc.faults,
                sensor_noise=sensor_noise,
            )
            self._grant_seq += 1
            self.write_controls[alloc.chamber_id] = WriteControlState(
                ai_write_enabled=alloc.ai_write_enabled,
                active_grant_id=f"grant-{self._grant_seq:04d}" if alloc.ai_write_enabled else None,
            )

        chamber_ids = tuple(self.chambers.keys())
        imager_specs = (
            imagers if imagers is not None else default_shared_imagers(chambers=chamber_ids)
        )
        self.imager_pool = SharedImagerPool(
            self.clock,
            imagers=imager_specs,
            seed=seed + 99_991,
        )

        self.protocol_deviations: list[ProtocolDeviation] = []
        self.audit_log: list[FleetAuditEntry] = []
        self.isolation_violations_blocked: int = 0
        self.ai_write_denials: int = 0
        self.human_interventions: int = 0

    @classmethod
    def create_default_6_chamber(
        cls,
        *,
        user_a: str = "user_a",
        user_b: str = "user_b",
        user_a_count: int = 2,
        clock: FakeClock | None = None,
        seed: int = 20261228,
        sensor_noise: bool = True,
    ) -> ChamberFleet:
        """Create a 6-chamber fleet partitioned between two users (default 2 + 4)."""
        if not (0 <= user_a_count <= len(DEFAULT_CHAMBER_IDS)):
            raise ValueError("user_a_count must be between 0 and 6")
        allocs: list[ChamberAllocation] = []
        for idx, cid in enumerate(DEFAULT_CHAMBER_IDS):
            owner = user_a if idx < user_a_count else user_b
            exp = "exp-a" if owner == user_a else "exp-b"
            allocs.append(
                ChamberAllocation(
                    chamber_id=cid,
                    owner_user_id=owner,
                    experiment_id=exp,
                    treatment_id=f"trt-{idx + 1}",
                )
            )
        return cls(tuple(allocs), clock=clock, seed=seed, sensor_noise=sensor_noise)

    # --- Access & authorization helpers -------------------------------------------------------

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, self.clock.now() - self.start_time)

    def chamber_ids(self) -> tuple[str, ...]:
        return tuple(self.chambers.keys())

    def chambers_of_user(self, user_id: str) -> tuple[str, ...]:
        return tuple(
            cid for cid, alloc in self.allocations.items() if alloc.owner_user_id == user_id
        )

    def _require_chamber(self, chamber_id: str) -> tuple[GrowthChamber, ChamberAllocation]:
        if chamber_id not in self.chambers:
            raise KeyError(f"unknown chamber_id '{chamber_id}'")
        return self.chambers[chamber_id], self.allocations[chamber_id]

    def _log(
        self,
        action: str,
        chamber_id: str,
        actor: ActorContext,
        *,
        allowed: bool,
        detail: str = "",
    ) -> None:
        self.audit_log.append(
            FleetAuditEntry(
                timestamp=self.clock.now(),
                action=action,
                chamber_id=chamber_id,
                actor_id=actor.actor_id,
                user_id=actor.user_id,
                role=actor.role.value,
                allowed=allowed,
                detail=detail,
            )
        )

    def _check_ownership(self, chamber_id: str, actor: ActorContext, action: str) -> None:
        _, alloc = self._require_chamber(chamber_id)
        if actor.role is ActorRole.ADMIN:
            return
        if actor.user_id != alloc.owner_user_id:
            self.isolation_violations_blocked += 1
            self._log(
                action,
                chamber_id,
                actor,
                allowed=False,
                detail=f"cross_user_denied(owner={alloc.owner_user_id})",
            )
            raise PermissionDeniedError(actor, chamber_id, alloc.owner_user_id)

    def _check_write_right(self, chamber_id: str, actor: ActorContext, action: str) -> None:
        self._check_ownership(chamber_id, actor, action)
        if actor.role is ActorRole.AI_AGENT:
            ctrl = self.write_controls[chamber_id]
            if not ctrl.ai_write_enabled or ctrl.human_takeover_active:
                self.ai_write_denials += 1
                reason = (
                    f"human_takeover_by={ctrl.takeover_by}"
                    if ctrl.human_takeover_active
                    else "ai_write_not_granted"
                )
                self._log(action, chamber_id, actor, allowed=False, detail=reason)
                raise WriteRightRevokedError(actor, chamber_id, reason)

    # --- AI write rights & human takeover -----------------------------------------------------

    def human_takeover(
        self,
        chamber_id: str,
        actor: ActorContext,
        *,
        reason: str = "operator_intervention",
    ) -> WriteControlState:
        """Human operator takes over a chamber, immediately revoking AI write rights."""
        self._check_ownership(chamber_id, actor, "human_takeover")
        if actor.role is ActorRole.AI_AGENT:
            self._log(
                "human_takeover",
                chamber_id,
                actor,
                allowed=False,
                detail="ai_agent_forbidden",
            )
            raise PermissionError("AI agents cannot invoke human_takeover")
        ctrl = self.write_controls[chamber_id]
        if ctrl.ai_write_enabled or not ctrl.human_takeover_active:
            ctrl.revocation_count += 1
            self.human_interventions += 1
        ctrl.ai_write_enabled = False
        ctrl.active_grant_id = None
        ctrl.human_takeover_active = True
        ctrl.takeover_by = actor.actor_id
        ctrl.takeover_reason = reason
        ctrl.takeover_at = self.clock.now()
        self._log("human_takeover", chamber_id, actor, allowed=True, detail=reason)
        return ctrl

    def release_human_takeover(
        self,
        chamber_id: str,
        actor: ActorContext,
        *,
        restore_ai: bool = True,
        reason: str = "operator_released",
    ) -> WriteControlState:
        """End human takeover on a chamber and optionally re-grant AI write rights."""
        self._check_ownership(chamber_id, actor, "release_human_takeover")
        if actor.role is ActorRole.AI_AGENT:
            self._log(
                "release_human_takeover",
                chamber_id,
                actor,
                allowed=False,
                detail="ai_agent_forbidden",
            )
            raise PermissionError("AI agents cannot release human takeover")
        ctrl = self.write_controls[chamber_id]
        ctrl.human_takeover_active = False
        ctrl.takeover_by = None
        ctrl.takeover_reason = None
        ctrl.takeover_at = None
        if restore_ai:
            self._grant_seq += 1
            ctrl.ai_write_enabled = True
            ctrl.active_grant_id = f"grant-{self._grant_seq:04d}"
        self._log(
            "release_human_takeover",
            chamber_id,
            actor,
            allowed=True,
            detail=f"{reason}; restore_ai={restore_ai}",
        )
        return ctrl

    def revoke_ai_write(
        self,
        chamber_id: str,
        actor: ActorContext,
        *,
        reason: str = "ai_write_revoked",
    ) -> WriteControlState:
        """Revoke AI write rights without activating full human takeover."""
        self._check_ownership(chamber_id, actor, "revoke_ai_write")
        if actor.role is ActorRole.AI_AGENT:
            self._log(
                "revoke_ai_write",
                chamber_id,
                actor,
                allowed=False,
                detail="ai_agent_forbidden",
            )
            raise PermissionError("AI agents cannot revoke AI write rights")
        ctrl = self.write_controls[chamber_id]
        if ctrl.ai_write_enabled:
            ctrl.revocation_count += 1
        ctrl.ai_write_enabled = False
        ctrl.active_grant_id = None
        self._log("revoke_ai_write", chamber_id, actor, allowed=True, detail=reason)
        return ctrl

    def grant_ai_write(
        self,
        chamber_id: str,
        actor: ActorContext,
        *,
        reason: str = "operator_granted",
    ) -> WriteControlState:
        """Grant AI write rights on a chamber (clears takeover only if explicitly released)."""
        self._check_ownership(chamber_id, actor, "grant_ai_write")
        if actor.role is ActorRole.AI_AGENT:
            self._log(
                "grant_ai_write",
                chamber_id,
                actor,
                allowed=False,
                detail="ai_agent_forbidden",
            )
            raise PermissionError("AI agents cannot self-grant write rights")
        ctrl = self.write_controls[chamber_id]
        if ctrl.human_takeover_active:
            self._log(
                "grant_ai_write",
                chamber_id,
                actor,
                allowed=False,
                detail="human_takeover_active",
            )
            raise PermissionError(
                f"chamber '{chamber_id}' is under active human takeover; release takeover first"
            )
        self._grant_seq += 1
        ctrl.ai_write_enabled = True
        ctrl.active_grant_id = f"grant-{self._grant_seq:04d}"
        self._log("grant_ai_write", chamber_id, actor, allowed=True, detail=reason)
        return ctrl

    # --- Chamber control & protocol deviation tracking ----------------------------------------

    def _record_protocol_deviations(
        self,
        chamber_id: str,
        alloc: ChamberAllocation,
        actor: ActorContext,
        *,
        temperature_c: float | None,
        humidity_rh: float | None,
        co2_ppm: float | None,
        ppfd_umol: float | None,
        spectrum: SpectrumChannels | None,
        reason: str,
    ) -> list[ProtocolDeviation]:
        if not alloc.protocol_factors:
            return []

        now = self.clock.now()
        elapsed_s = self.elapsed_seconds
        updates: dict[str, float] = {}
        if temperature_c is not None:
            updates["temperature_c"] = temperature_c
        if humidity_rh is not None:
            updates["humidity_rh"] = humidity_rh
        if co2_ppm is not None:
            updates["co2_ppm"] = co2_ppm
        if ppfd_umol is not None:
            updates["ppfd_umol"] = ppfd_umol
        if spectrum is not None:
            norm = spectrum.normalized()
            updates["spectrum_red"] = norm.red
            updates["spectrum_blue"] = norm.blue
            updates["spectrum_far_red"] = norm.far_red
            updates["spectrum_white"] = norm.white

        created: list[ProtocolDeviation] = []
        for factor, actual in updates.items():
            if factor not in alloc.protocol_factors:
                continue
            expected = alloc.protocol_factors[factor]
            tol = alloc.factor_tolerances.get(factor, DEFAULT_FACTOR_TOLERANCES.get(factor, 1e-6))
            if factor == "ppfd_umol" and alloc.photoperiod is not None:
                lo, hi, ref = alloc.photoperiod.allowed_ppfd_bounds(elapsed_s, expected, tol)
                if lo - 1e-9 <= actual <= hi + 1e-9:
                    continue
                expected = ref
            elif abs(actual - expected) <= tol + 1e-9:
                continue
            dev = ProtocolDeviation(
                timestamp=now,
                chamber_id=chamber_id,
                experiment_id=alloc.experiment_id,
                treatment_id=alloc.treatment_id,
                actor_id=actor.actor_id,
                user_id=actor.user_id,
                factor=factor,
                expected=expected,
                actual=actual,
                reason=reason or "treatment_factor_modified",
            )
            self.protocol_deviations.append(dev)
            created.append(dev)
        return created

    def set_environment(
        self,
        chamber_id: str,
        actor: ActorContext,
        *,
        temperature_c: float | None = None,
        humidity_rh: float | None = None,
        co2_ppm: float | None = None,
        ppfd_umol: float | None = None,
        spectrum: SpectrumChannels | None = None,
        reason: str = "",
    ) -> tuple[SafetyCheckResult, list[ProtocolDeviation]]:
        """Update environmental setpoints on a chamber after isolation, write-right, and safety."""
        self._check_write_right(chamber_id, actor, "set_environment")
        chamber, alloc = self._require_chamber(chamber_id)
        try:
            check = chamber.apply_setpoints(
                temperature_c=temperature_c,
                humidity_rh=humidity_rh,
                co2_ppm=co2_ppm,
                ppfd_umol=ppfd_umol,
                spectrum=spectrum,
            )
        except (SafetyBoundaryError, ChamberDisconnectedError) as exc:
            self._log(
                "set_environment",
                chamber_id,
                actor,
                allowed=False,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        deviations = self._record_protocol_deviations(
            chamber_id,
            alloc,
            actor,
            temperature_c=temperature_c,
            humidity_rh=humidity_rh,
            co2_ppm=co2_ppm,
            ppfd_umol=ppfd_umol,
            spectrum=spectrum,
            reason=reason,
        )
        self._log(
            "set_environment",
            chamber_id,
            actor,
            allowed=True,
            detail=f"deviations={len(deviations)} warnings={len(check.soft_warnings)}",
        )
        return check, deviations

    def irrigate(
        self,
        chamber_id: str,
        actor: ActorContext,
        volume_ml: float,
        *,
        nutrient_ec_ms_cm: float = 1.6,
        nutrient_ph: float = 6.0,
    ) -> dict[str, Any]:
        """Deliver an irrigation pulse to a chamber after isolation and write-right checks."""
        self._check_write_right(chamber_id, actor, "irrigate")
        chamber, _ = self._require_chamber(chamber_id)
        try:
            result = chamber.irrigate(
                volume_ml,
                nutrient_ec_ms_cm=nutrient_ec_ms_cm,
                nutrient_ph=nutrient_ph,
            )
        except (SafetyBoundaryError, ChamberDisconnectedError) as exc:
            self._log(
                "irrigate",
                chamber_id,
                actor,
                allowed=False,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        self._log(
            "irrigate",
            chamber_id,
            actor,
            allowed=True,
            detail=f"cmd={volume_ml:.1f}ml delivered={result['delivered_ml']:.1f}ml",
        )
        return result

    def read_telemetry(
        self,
        chamber_id: str,
        actor: ActorContext,
    ) -> ChamberTelemetry:
        """Read telemetry for a chamber after enforcing ownership isolation."""
        self._check_ownership(chamber_id, actor, "read_telemetry")
        chamber, _ = self._require_chamber(chamber_id)
        return chamber.read_telemetry()

    def read_captures(
        self,
        chamber_id: str,
        actor: ActorContext,
        modality: ImagerModality | None = None,
    ) -> list[PhenotypeCaptureRecord]:
        """Read completed phenotyping captures for a chamber after enforcing ownership isolation."""
        self._check_ownership(chamber_id, actor, "read_captures")
        self._require_chamber(chamber_id)
        return self.imager_pool.records_for_chamber(chamber_id, modality)

    def request_capture(
        self,
        chamber_id: str,
        actor: ActorContext,
        modality: ImagerModality,
    ) -> CaptureRequest:
        """Submit a phenotyping capture request to the shared imager pool after ownership check.

        Per-user imaging quotas are always enforced at the fleet boundary.
        """
        self._check_ownership(chamber_id, actor, "request_capture")
        self._require_chamber(chamber_id)
        try:
            req = self.imager_pool.submit_request(
                chamber_id=chamber_id,
                user_id=actor.user_id,
                modality=modality,
                enforce_quota=True,
            )
        except QuotaExceededError as exc:
            self._log(
                "request_capture",
                chamber_id,
                actor,
                allowed=False,
                detail=f"QuotaExceededError: {exc}",
            )
            raise
        self._log(
            "request_capture",
            chamber_id,
            actor,
            allowed=True,
            detail=f"modality={modality.value} req={req.request_id}",
        )
        return req

    # --- Fast-forward time progression --------------------------------------------------------

    def advance(
        self,
        seconds: float,
        *,
        step_seconds: float = 900.0,
    ) -> list[PhenotypeCaptureRecord]:
        """Fast-forward the shared FakeClock, stepping all chambers and shared imagers together."""
        if seconds <= 0.0:
            return []
        completed: list[PhenotypeCaptureRecord] = []
        remaining = seconds
        while remaining > 1e-9:
            dt = min(remaining, step_seconds)
            self.clock.advance(dt)
            for chamber in self.chambers.values():
                chamber.step(dt)
            completed.extend(self.imager_pool.step(lambda cid: self.chambers[cid]))
            remaining -= dt
        return completed

    # --- Aggregated fleet metrics & snapshots -------------------------------------------------

    def fleet_tracking_mae(self) -> dict[str, float]:
        """Average environmental setpoint tracking MAE across all chambers."""
        keys = ("temperature_c", "humidity_rh", "co2_ppm", "ppfd_umol")
        n = max(1, len(self.chambers))
        totals = {k: 0.0 for k in keys}
        for chamber in self.chambers.values():
            mae = chamber.tracking_mae()
            for k in keys:
                totals[k] += mae[k]
        return {k: round(totals[k] / n, 4) for k in keys}

    def total_hard_boundary_violations(self) -> int:
        return sum(c.hard_boundary_violations for c in self.chambers.values())

    def total_hard_boundary_attempts_blocked(self) -> int:
        return sum(c.hard_boundary_attempts_blocked for c in self.chambers.values())

    def summary(self) -> dict[str, Any]:
        """Full structured summary of the fleet, chambers, imagers, safety, and audit counters."""
        return {
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "chamber_count": len(self.chambers),
            "chambers": {
                cid: {
                    "owner_user_id": self.allocations[cid].owner_user_id,
                    "experiment_id": self.allocations[cid].experiment_id,
                    "treatment_id": self.allocations[cid].treatment_id,
                    "write_control": self.write_controls[cid].to_dict(),
                    "ground_truth": chamber.snapshot_ground_truth(),
                }
                for cid, chamber in self.chambers.items()
            },
            "fleet_tracking_mae": self.fleet_tracking_mae(),
            "hard_boundary_violations": self.total_hard_boundary_violations(),
            "hard_boundary_attempts_blocked": self.total_hard_boundary_attempts_blocked(),
            "protocol_deviations": len(self.protocol_deviations),
            "isolation_violations_blocked": self.isolation_violations_blocked,
            "ai_write_denials": self.ai_write_denials,
            "human_interventions": self.human_interventions,
            "imagers": self.imager_pool.stats(),
        }
