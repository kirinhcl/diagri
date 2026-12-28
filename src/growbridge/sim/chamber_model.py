"""Full-capability growth chamber physical, safety, fault, and crop growth simulator.

Models complete environmental control (temperature, humidity, derived VPD, CO2, multi-channel
PAR/PPFD light spectrum, irrigation in mL, and substrate moisture/EC/pH/pot weight), hard safety
boundaries and hourly rate-of-change limits mirroring DiAGRI reference chamber ranges,
deterministic seed/timestamp fault scripts, and a physiological sigmoidal crop growth model.

Architecture note (PR #246 alignment):
This module is a standalone Track 1 simulation engine (`GrowthChamber.SIMULATED = True`).
Future Track B/C integration with the PR #246 autonomous research harness design will wrap
this engine behind ``ChamberDriver`` / ``ChamberProfile(simulated=True)`` and dot-namespaced
``VariableSpec`` channels without altering this module's standalone physics or tests.
"""

from __future__ import annotations

import dataclasses
import math
import random
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from growbridge.sim.clock import START, FakeClock


def _is_finite_number(value: object) -> bool:
    """Return True iff ``value`` is a finite real number (excluding booleans, NaN, and Inf)."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def compute_vpd_kpa(temperature_c: float, humidity_rh: float) -> float:
    """Compute vapor pressure deficit (kPa) from air temperature (°C) and relative humidity (%)."""
    clamped_rh = max(0.0, min(100.0, humidity_rh))
    sat_vp = 0.6108 * math.exp((17.27 * temperature_c) / (temperature_c + 237.3))
    return max(0.0, sat_vp * (1.0 - clamped_rh / 100.0))


@dataclass(frozen=True)
class SpectrumChannels:
    """Relative spectral proportions across 4 LED channels (normalized to sum to 1.0)."""

    red: float = 0.45
    blue: float = 0.20
    far_red: float = 0.05
    white: float = 0.30

    def __post_init__(self) -> None:
        for name, value in (
            ("red", self.red),
            ("blue", self.blue),
            ("far_red", self.far_red),
            ("white", self.white),
        ):
            if not _is_finite_number(value) or value < 0.0:
                raise ValueError(
                    f"spectrum channel {name} must be finite and non-negative, got {value}"
                )
        if not _is_finite_number(self.total) or self.total <= 0.0:
            raise ValueError("spectrum channels must have a finite positive sum")

    @property
    def total(self) -> float:
        return self.red + self.blue + self.far_red + self.white

    def normalized(self) -> SpectrumChannels:
        t = self.total
        return SpectrumChannels(
            red=self.red / t,
            blue=self.blue / t,
            far_red=self.far_red / t,
            white=self.white / t,
        )

    @property
    def red_to_far_red_ratio(self) -> float:
        norm = self.normalized()
        # White phosphor contributes small effective red (~0.30) and far-red (~0.02)
        eff_red = norm.red + 0.30 * norm.white
        eff_fr = norm.far_red + 0.02 * norm.white
        return eff_red / max(eff_fr, 1e-4)

    def channel_ppfd(self, total_ppfd: float) -> dict[str, float]:
        norm = self.normalized()
        return {
            "red": total_ppfd * norm.red,
            "blue": total_ppfd * norm.blue,
            "far_red": total_ppfd * norm.far_red,
            "white": total_ppfd * norm.white,
        }

    def to_dict(self) -> dict[str, float]:
        norm = self.normalized()
        return {
            "red": round(norm.red, 4),
            "blue": round(norm.blue, 4),
            "far_red": round(norm.far_red, 4),
            "white": round(norm.white, 4),
        }


@dataclass(frozen=True)
class ChamberSetpoints:
    """Target environmental setpoints for a full-capability growth chamber."""

    temperature_c: float = 22.0
    humidity_rh: float = 60.0
    co2_ppm: float = 800.0
    ppfd_umol: float = 300.0
    spectrum: SpectrumChannels = field(default_factory=SpectrumChannels)

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature_c": round(self.temperature_c, 3),
            "humidity_rh": round(self.humidity_rh, 3),
            "vpd_kpa": round(compute_vpd_kpa(self.temperature_c, self.humidity_rh), 4),
            "co2_ppm": round(self.co2_ppm, 2),
            "ppfd_umol": round(self.ppfd_umol, 2),
            "spectrum": self.spectrum.to_dict(),
        }


@dataclass(frozen=True)
class ChannelLimit:
    """Hard limits, soft operating range, and hourly rate limit for a single control variable."""

    hard_min: float
    hard_max: float
    soft_min: float
    soft_max: float
    max_change_per_hour: float
    unit: str


@dataclass(frozen=True)
class ChamberSafetyLimits:
    """Hard safety boundaries and soft operating ranges for a DiAGRI reference growth chamber."""

    temperature: ChannelLimit = field(
        default_factory=lambda: ChannelLimit(
            hard_min=-5.0,
            hard_max=45.0,
            soft_min=15.0,
            soft_max=35.0,
            max_change_per_hour=5.0,
            unit="°C",
        )
    )
    humidity: ChannelLimit = field(
        default_factory=lambda: ChannelLimit(
            hard_min=35.0,
            hard_max=80.0,
            soft_min=45.0,
            soft_max=75.0,
            max_change_per_hour=10.0,
            unit="%RH",
        )
    )
    ppfd: ChannelLimit = field(
        default_factory=lambda: ChannelLimit(
            hard_min=0.0,
            hard_max=600.0,
            soft_min=0.0,
            soft_max=500.0,
            max_change_per_hour=200.0,
            unit="µmol/m²/s",
        )
    )
    co2: ChannelLimit = field(
        default_factory=lambda: ChannelLimit(
            hard_min=200.0,
            hard_max=2000.0,
            soft_min=400.0,
            soft_max=1200.0,
            max_change_per_hour=500.0,
            unit="ppm",
        )
    )
    irrigation_max_single_ml: float = 500.0
    irrigation_max_hourly_ml: float = 1000.0


@dataclass(frozen=True)
class SafetyViolation:
    """A single hard-limit or rate-of-change violation."""

    channel: str
    kind: str  # "hard_min", "hard_max", "rate_limit", "irrigation_limit", "invalid_spectrum"
    requested: float
    limit: float
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "kind": self.kind,
            "requested": round(self.requested, 4),
            "limit": round(self.limit, 4),
            "message": self.message,
        }


@dataclass(frozen=True)
class SafetyCheckResult:
    """Result of validating candidate setpoints or irrigation against hard/soft boundaries."""

    allowed: bool
    violations: tuple[SafetyViolation, ...] = ()
    soft_warnings: tuple[str, ...] = ()


class SafetyBoundaryError(ValueError):
    """Raised when a command violates hard environmental bounds or hourly rate-of-change limits."""

    def __init__(self, chamber_id: str, violations: tuple[SafetyViolation, ...]) -> None:
        self.chamber_id = chamber_id
        self.violations = violations
        summary = "; ".join(v.message for v in violations)
        super().__init__(f"[{chamber_id}] safety boundary violation: {summary}")


class ChamberDisconnectedError(ConnectionError):
    """Raised when attempting to command a chamber that is currently disconnected."""

    def __init__(self, chamber_id: str, timestamp: float) -> None:
        self.chamber_id = chamber_id
        self.timestamp = timestamp
        super().__init__(f"[{chamber_id}] chamber is disconnected at t={timestamp:.1f}")


class FaultKind(StrEnum):
    """Deterministic replayable hardware/sensor fault modes."""

    SENSOR_STUCK = "sensor_stuck"
    PROBE_OFFLINE = "probe_offline"
    LAMP_DEGRADATION = "lamp_degradation"
    IRRIGATION_FAILURE = "irrigation_failure"
    DISCONNECT_RECONNECT = "disconnect_reconnect"


@dataclass(frozen=True)
class FaultEvent:
    """A timestamped fault window relative to simulation start (deterministic & replayable)."""

    fault_id: str
    kind: FaultKind
    start_offset_s: float
    duration_s: float | None = None  # None means persistent until end of run
    target: str = "all"  # sensor name for sensor faults, or "lamp" / "irrigation" / "link"
    severity: float = 0.0  # lamp output fraction (e.g. 0.55) or irrigation delivery fraction (0.0)
    description: str = ""

    def is_active(self, elapsed_s: float) -> bool:
        if elapsed_s < self.start_offset_s:
            return False
        if self.duration_s is None:
            return True
        return elapsed_s < self.start_offset_s + self.duration_s


@dataclass
class SubstrateState:
    """Physical state of the pot/tray growth medium."""

    moisture_vwc_pct: float = 48.0
    ec_ms_cm: float = 1.6
    ph: float = 6.1
    substrate_volume_ml: float = 1500.0
    dry_pot_mass_g: float = 650.0
    saturation_vwc_pct: float = 75.0
    min_vwc_pct: float = 8.0
    cumulative_irrigation_ml: float = 0.0
    cumulative_drainage_ml: float = 0.0
    pot_weight_g: float = 0.0

    def update_pot_weight(self, plant_fresh_weight_g: float) -> None:
        water_g = self.substrate_volume_ml * (self.moisture_vwc_pct / 100.0)
        self.pot_weight_g = self.dry_pot_mass_g + water_g + plant_fresh_weight_g

    def to_dict(self) -> dict[str, float]:
        return {
            "moisture_vwc_pct": round(self.moisture_vwc_pct, 2),
            "ec_ms_cm": round(self.ec_ms_cm, 3),
            "ph": round(self.ph, 3),
            "pot_weight_g": round(self.pot_weight_g, 2),
            "cumulative_irrigation_ml": round(self.cumulative_irrigation_ml, 1),
            "cumulative_drainage_ml": round(self.cumulative_drainage_ml, 1),
        }


@dataclass(frozen=True)
class CropParams:
    """Physiological parameters for the sigmoidal crop growth model (default: lettuce)."""

    species: str = "lactuca_sativa"
    initial_dry_weight_g: float = 0.35
    max_dry_weight_g: float = 28.0
    max_rgr_per_day: float = 0.36
    ppfd_half_sat_umol: float = 190.0
    ppfd_photoinhibition_umol: float = 550.0
    temp_min_c: float = 5.0
    temp_opt_c: float = 22.0
    temp_max_c: float = 38.0
    vpd_opt_kpa: float = 1.0
    co2_baseline_ppm: float = 420.0
    co2_half_sat_ppm: float = 380.0
    optimal_vwc_range: tuple[float, float] = (38.0, 62.0)
    optimal_ec_range: tuple[float, float] = (1.2, 2.2)
    optimal_ph_range: tuple[float, float] = (5.6, 6.6)
    tray_area_cm2: float = 900.0
    base_sla_cm2_per_g: float = 210.0  # specific leaf area
    base_fresh_to_dry_ratio: float = 13.5


@dataclass
class CropGroundTruth:
    """Latent true crop phenotype and physiological state tracked by the simulator."""

    dry_weight_g: float = 0.35
    fresh_weight_g: float = 4.725
    leaf_area_cm2: float = 24.0
    canopy_cover_pct: float = 2.6
    height_cm: float = 3.5
    ndvi: float = 0.45
    fv_fm: float = 0.82
    cumulative_dli_mol_m2: float = 0.0
    daily_dli_mol_m2: float = 0.0
    stress_index: float = 0.0
    cumulative_stress_days: float = 0.0
    age_days: float = 0.0
    canopy_temp_delta_c: float = -0.6  # canopy - air temperature differential
    # Accumulated photomorphogenic morphology memory (tracks mean spectrum experienced)
    _elongation_ema: float = 1.0
    _chlorophyll_ema: float = 1.0
    _sla_ema: float = 1.0

    def to_dict(self) -> dict[str, float]:
        return {
            "dry_weight_g": round(self.dry_weight_g, 4),
            "fresh_weight_g": round(self.fresh_weight_g, 3),
            "leaf_area_cm2": round(self.leaf_area_cm2, 2),
            "canopy_cover_pct": round(self.canopy_cover_pct, 2),
            "height_cm": round(self.height_cm, 2),
            "ndvi": round(self.ndvi, 4),
            "fv_fm": round(self.fv_fm, 4),
            "cumulative_dli_mol_m2": round(self.cumulative_dli_mol_m2, 3),
            "daily_dli_mol_m2": round(self.daily_dli_mol_m2, 3),
            "stress_index": round(self.stress_index, 4),
            "cumulative_stress_days": round(self.cumulative_stress_days, 4),
            "age_days": round(self.age_days, 4),
            "canopy_temp_delta_c": round(self.canopy_temp_delta_c, 3),
        }


@dataclass(frozen=True)
class ChamberTelemetry:
    """Observed chamber telemetry (device-observable facts only; no oracle fault labels)."""

    chamber_id: str
    timestamp: float
    elapsed_seconds: float
    connected: bool
    temperature_c: float | None
    humidity_rh: float | None
    vpd_kpa: float | None
    co2_ppm: float | None
    ppfd_umol: float | None
    spectrum: dict[str, float] | None
    soil_moisture_vwc_pct: float | None
    substrate_ec_ms_cm: float | None
    substrate_ph: float | None
    pot_weight_g: float | None
    setpoints: dict[str, Any]
    offline_probes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "timestamp": round(self.timestamp, 3),
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "connected": self.connected,
            "temperature_c": self.temperature_c,
            "humidity_rh": self.humidity_rh,
            "vpd_kpa": self.vpd_kpa,
            "co2_ppm": self.co2_ppm,
            "ppfd_umol": self.ppfd_umol,
            "spectrum": self.spectrum,
            "soil_moisture_vwc_pct": self.soil_moisture_vwc_pct,
            "substrate_ec_ms_cm": self.substrate_ec_ms_cm,
            "substrate_ph": self.substrate_ph,
            "pot_weight_g": self.pot_weight_g,
            "setpoints": self.setpoints,
            "offline_probes": list(self.offline_probes),
        }


class GrowthChamber:
    """Single full-capability simulated growth chamber with physics, safety, faults, and crop."""

    SIMULATED: bool = True

    def __init__(
        self,
        chamber_id: str,
        *,
        clock: FakeClock | None = None,
        seed: int = 20261228,
        initial_setpoints: ChamberSetpoints | None = None,
        safety_limits: ChamberSafetyLimits | None = None,
        crop_params: CropParams | None = None,
        initial_substrate: SubstrateState | None = None,
        faults: tuple[FaultEvent, ...] = (),
        sensor_noise: bool = True,
    ) -> None:
        self.chamber_id = chamber_id
        self.clock = clock if clock is not None else FakeClock(now=START)
        self.start_time = self.clock.now()
        self.seed = seed
        self._rng = random.Random(seed)
        self.sensor_noise = sensor_noise
        self.safety_limits = safety_limits or ChamberSafetyLimits()
        self.crop_params = crop_params or CropParams()
        self.faults: list[FaultEvent] = list(faults)

        sp = initial_setpoints or ChamberSetpoints()
        self._validate_absolute_only(sp)
        self.setpoints = ChamberSetpoints(
            temperature_c=sp.temperature_c,
            humidity_rh=sp.humidity_rh,
            co2_ppm=sp.co2_ppm,
            ppfd_umol=sp.ppfd_umol,
            spectrum=sp.spectrum.normalized(),
        )

        # True latent environmental state starts at initial setpoints
        self.actual_temperature_c = self.setpoints.temperature_c
        self.actual_humidity_rh = self.setpoints.humidity_rh
        self.actual_co2_ppm = self.setpoints.co2_ppm
        self.actual_ppfd_umol = self.setpoints.ppfd_umol
        self.actual_spectrum = self.setpoints.spectrum

        self.substrate = (
            dataclasses.replace(initial_substrate)
            if initial_substrate is not None
            else SubstrateState()
        )
        self.crop = CropGroundTruth(
            dry_weight_g=self.crop_params.initial_dry_weight_g,
            fresh_weight_g=(
                self.crop_params.initial_dry_weight_g * self.crop_params.base_fresh_to_dry_ratio
            ),
        )
        self._sync_crop_derived_traits(stress=0.0, water_factor=1.0)
        self.substrate.update_pot_weight(self.crop.fresh_weight_g)

        # Rolling 1-hour change logs per channel: list of (timestamp, abs_delta)
        self._rate_history: dict[str, list[tuple[float, float]]] = {
            "temperature": [],
            "humidity": [],
            "ppfd": [],
            "co2": [],
        }
        self._irrigation_history: list[tuple[float, float]] = []

        # Safety and tracking counters
        self.hard_boundary_violations: int = 0
        self.hard_boundary_attempts_blocked: int = 0
        self.soft_warnings_log: list[tuple[float, str]] = []
        self.irrigation_events: list[dict[str, Any]] = []
        self.tracking_error_sums: dict[str, float] = {
            "temperature_c": 0.0,
            "humidity_rh": 0.0,
            "co2_ppm": 0.0,
            "ppfd_umol": 0.0,
        }
        self.tracking_samples: int = 0

        # Fault state caches
        self._stuck_values: dict[str, float] = {}
        self._last_step_time: float = self.start_time
        self._dli_day_bucket: int = 0
        self._dli_today_accum: float = 0.0

    # --- Properties ---------------------------------------------------------------------------

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, self.clock.now() - self.start_time)

    @property
    def actual_vpd_kpa(self) -> float:
        return compute_vpd_kpa(self.actual_temperature_c, self.actual_humidity_rh)

    def active_faults(self, elapsed_s: float | None = None) -> tuple[FaultEvent, ...]:
        t = self.elapsed_seconds if elapsed_s is None else elapsed_s
        return tuple(f for f in self.faults if f.is_active(t))

    def is_connected(self, elapsed_s: float | None = None) -> bool:
        return not any(
            f.kind is FaultKind.DISCONNECT_RECONNECT for f in self.active_faults(elapsed_s)
        )

    def add_fault(self, fault: FaultEvent) -> None:
        self.faults.append(fault)

    # --- Safety validation --------------------------------------------------------------------

    def _validate_absolute_only(self, candidate: ChamberSetpoints) -> None:
        limits = self.safety_limits
        violations: list[SafetyViolation] = []
        for channel, val, lim in (
            ("temperature", candidate.temperature_c, limits.temperature),
            ("humidity", candidate.humidity_rh, limits.humidity),
            ("ppfd", candidate.ppfd_umol, limits.ppfd),
            ("co2", candidate.co2_ppm, limits.co2),
        ):
            if not _is_finite_number(val):
                violations.append(
                    SafetyViolation(
                        channel=channel,
                        kind="non_finite",
                        requested=0.0,
                        limit=lim.hard_max,
                        message=f"{channel}={val} is not a finite number",
                    )
                )
            elif val < lim.hard_min:
                violations.append(
                    SafetyViolation(
                        channel=channel,
                        kind="hard_min",
                        requested=val,
                        limit=lim.hard_min,
                        message=(
                            f"{channel}={val} {lim.unit} below hard_min {lim.hard_min} {lim.unit}"
                        ),
                    )
                )
            elif val > lim.hard_max:
                violations.append(
                    SafetyViolation(
                        channel=channel,
                        kind="hard_max",
                        requested=val,
                        limit=lim.hard_max,
                        message=(
                            f"{channel}={val} {lim.unit} above hard_max {lim.hard_max} {lim.unit}"
                        ),
                    )
                )
        if violations:
            raise SafetyBoundaryError(self.chamber_id, tuple(violations))

    def _rolling_hour_delta(self, channel: str, now: float) -> float:
        """Pure read-only sum of setpoint deltas within the rolling 1-hour window ending at now."""
        cutoff = now - 3600.0
        return sum(delta for ts, delta in self._rate_history[channel] if ts > cutoff + 1e-9)

    def _prune_rate_history(self, channel: str, now: float) -> None:
        """Drop entries older than 1 hour relative to authoritative clock time ``now``."""
        cutoff = now - 3600.0
        self._rate_history[channel] = [
            (ts, delta) for ts, delta in self._rate_history[channel] if ts > cutoff + 1e-9
        ]

    def validate_setpoints(
        self,
        *,
        temperature_c: float | None = None,
        humidity_rh: float | None = None,
        co2_ppm: float | None = None,
        ppfd_umol: float | None = None,
        spectrum: SpectrumChannels | None = None,
        now: float | None = None,
    ) -> SafetyCheckResult:
        """Pure read-only validation of proposed setpoints against hard, soft, and rate limits."""
        t = self.clock.now() if now is None else now
        if not _is_finite_number(t):
            raise ValueError(f"validation timestamp must be finite, got {t}")
        limits = self.safety_limits
        violations: list[SafetyViolation] = []
        soft_warnings: list[str] = []

        checks = (
            ("temperature", temperature_c, self.setpoints.temperature_c, limits.temperature),
            ("humidity", humidity_rh, self.setpoints.humidity_rh, limits.humidity),
            ("ppfd", ppfd_umol, self.setpoints.ppfd_umol, limits.ppfd),
            ("co2", co2_ppm, self.setpoints.co2_ppm, limits.co2),
        )
        for channel, req, current, lim in checks:
            if req is None:
                continue
            if not _is_finite_number(req):
                violations.append(
                    SafetyViolation(
                        channel=channel,
                        kind="non_finite",
                        requested=0.0,
                        limit=lim.hard_max,
                        message=f"{channel}={req} is not a finite number",
                    )
                )
                continue
            if req < lim.hard_min:
                violations.append(
                    SafetyViolation(
                        channel=channel,
                        kind="hard_min",
                        requested=req,
                        limit=lim.hard_min,
                        message=(
                            f"{channel}={req:.2f} {lim.unit} < hard_min {lim.hard_min} {lim.unit}"
                        ),
                    )
                )
            elif req > lim.hard_max:
                violations.append(
                    SafetyViolation(
                        channel=channel,
                        kind="hard_max",
                        requested=req,
                        limit=lim.hard_max,
                        message=(
                            f"{channel}={req:.2f} {lim.unit} > hard_max {lim.hard_max} {lim.unit}"
                        ),
                    )
                )
            delta = abs(req - current)
            rolling = self._rolling_hour_delta(channel, t)
            if delta > 0.0 and (rolling + delta) > lim.max_change_per_hour + 1e-9:
                violations.append(
                    SafetyViolation(
                        channel=channel,
                        kind="rate_limit",
                        requested=rolling + delta,
                        limit=lim.max_change_per_hour,
                        message=(
                            f"{channel} hourly change {rolling + delta:.2f} {lim.unit}/h exceeds "
                            f"max_change_per_hour {lim.max_change_per_hour} {lim.unit}/h"
                        ),
                    )
                )
            if lim.hard_min <= req <= lim.hard_max and (req < lim.soft_min or req > lim.soft_max):
                soft_warnings.append(
                    f"{channel}={req:.2f} {lim.unit} outside soft range "
                    f"[{lim.soft_min}, {lim.soft_max}]"
                )

        if spectrum is not None and (
            not _is_finite_number(spectrum.total) or spectrum.total <= 0.0
        ):
            violations.append(
                SafetyViolation(
                    channel="spectrum",
                    kind="invalid_spectrum",
                    requested=0.0,
                    limit=1.0,
                    message="spectrum total must be finite and positive",
                )
            )

        return SafetyCheckResult(
            allowed=len(violations) == 0,
            violations=tuple(violations),
            soft_warnings=tuple(soft_warnings),
        )

    def apply_setpoints(
        self,
        *,
        temperature_c: float | None = None,
        humidity_rh: float | None = None,
        co2_ppm: float | None = None,
        ppfd_umol: float | None = None,
        spectrum: SpectrumChannels | None = None,
    ) -> SafetyCheckResult:
        """Apply setpoint updates after checking connection and hard/rate safety limits."""
        now = self.clock.now()
        if not self.is_connected():
            raise ChamberDisconnectedError(self.chamber_id, now)

        check = self.validate_setpoints(
            temperature_c=temperature_c,
            humidity_rh=humidity_rh,
            co2_ppm=co2_ppm,
            ppfd_umol=ppfd_umol,
            spectrum=spectrum,
            now=now,
        )
        if not check.allowed:
            self.hard_boundary_attempts_blocked += 1
            raise SafetyBoundaryError(self.chamber_id, check.violations)

        # Prune expired entries using authoritative clock time and record accepted deltas
        for channel, req, current in (
            ("temperature", temperature_c, self.setpoints.temperature_c),
            ("humidity", humidity_rh, self.setpoints.humidity_rh),
            ("ppfd", ppfd_umol, self.setpoints.ppfd_umol),
            ("co2", co2_ppm, self.setpoints.co2_ppm),
        ):
            self._prune_rate_history(channel, now)
            if req is not None:
                delta = abs(req - current)
                if delta > 0.0:
                    self._rate_history[channel].append((now, delta))

        self.setpoints = ChamberSetpoints(
            temperature_c=(
                self.setpoints.temperature_c if temperature_c is None else float(temperature_c)
            ),
            humidity_rh=self.setpoints.humidity_rh if humidity_rh is None else float(humidity_rh),
            co2_ppm=self.setpoints.co2_ppm if co2_ppm is None else float(co2_ppm),
            ppfd_umol=self.setpoints.ppfd_umol if ppfd_umol is None else float(ppfd_umol),
            spectrum=(self.setpoints.spectrum if spectrum is None else spectrum.normalized()),
        )
        for warning in check.soft_warnings:
            self.soft_warnings_log.append((now, warning))
        return check

    def irrigate(
        self,
        volume_ml: float,
        *,
        nutrient_ec_ms_cm: float = 1.6,
        nutrient_ph: float = 6.0,
    ) -> dict[str, Any]:
        """Deliver an irrigation dose (mL) to the substrate, subject to safety and fault state."""
        now = self.clock.now()
        if not self.is_connected():
            raise ChamberDisconnectedError(self.chamber_id, now)

        violations: list[SafetyViolation] = []
        if not _is_finite_number(volume_ml):
            violations.append(
                SafetyViolation(
                    channel="irrigation",
                    kind="non_finite",
                    requested=0.0,
                    limit=self.safety_limits.irrigation_max_single_ml,
                    message=f"irrigation={volume_ml} is not a finite number",
                )
            )
        elif volume_ml < 0.0 or volume_ml > self.safety_limits.irrigation_max_single_ml:
            violations.append(
                SafetyViolation(
                    channel="irrigation",
                    kind="irrigation_limit",
                    requested=volume_ml,
                    limit=self.safety_limits.irrigation_max_single_ml,
                    message=(
                        f"irrigation={volume_ml:.1f} mL outside [0, "
                        f"{self.safety_limits.irrigation_max_single_ml:.1f}] mL"
                    ),
                )
            )
        if not _is_finite_number(nutrient_ec_ms_cm) or nutrient_ec_ms_cm < 0.0:
            violations.append(
                SafetyViolation(
                    channel="nutrient_ec",
                    kind="non_finite" if not _is_finite_number(nutrient_ec_ms_cm) else "hard_min",
                    requested=0.0
                    if not _is_finite_number(nutrient_ec_ms_cm)
                    else nutrient_ec_ms_cm,
                    limit=0.0,
                    message=f"nutrient_ec_ms_cm={nutrient_ec_ms_cm} must be finite and >= 0",
                )
            )
        if not _is_finite_number(nutrient_ph) or not (0.0 <= nutrient_ph <= 14.0):
            violations.append(
                SafetyViolation(
                    channel="nutrient_ph",
                    kind="non_finite" if not _is_finite_number(nutrient_ph) else "hard_max",
                    requested=0.0 if not _is_finite_number(nutrient_ph) else nutrient_ph,
                    limit=14.0,
                    message=f"nutrient_ph={nutrient_ph} must be finite and within [0, 14]",
                )
            )
        cutoff = now - 3600.0
        self._irrigation_history = [
            (ts, vol) for ts, vol in self._irrigation_history if ts > cutoff + 1e-9
        ]
        hourly_total = sum(vol for _, vol in self._irrigation_history)
        if (
            _is_finite_number(volume_ml)
            and hourly_total + max(0.0, volume_ml)
            > self.safety_limits.irrigation_max_hourly_ml + 1e-9
        ):
            violations.append(
                SafetyViolation(
                    channel="irrigation",
                    kind="rate_limit",
                    requested=hourly_total + volume_ml,
                    limit=self.safety_limits.irrigation_max_hourly_ml,
                    message=(
                        f"hourly irrigation {hourly_total + volume_ml:.1f} mL exceeds "
                        f"{self.safety_limits.irrigation_max_hourly_ml:.1f} mL/h"
                    ),
                )
            )
        if violations:
            self.hard_boundary_attempts_blocked += 1
            raise SafetyBoundaryError(self.chamber_id, tuple(violations))

        self._irrigation_history.append((now, volume_ml))

        # Check irrigation failure fault
        delivery_fraction = 1.0
        fault_applied = False
        for fault in self.active_faults():
            if fault.kind is FaultKind.IRRIGATION_FAILURE:
                delivery_fraction = min(delivery_fraction, max(0.0, min(1.0, fault.severity)))
                fault_applied = True

        delivered_ml = volume_ml * delivery_fraction
        sub = self.substrate
        old_water_ml = sub.substrate_volume_ml * (sub.moisture_vwc_pct / 100.0)
        new_water_ml = old_water_ml + delivered_ml
        max_water_ml = sub.substrate_volume_ml * (sub.saturation_vwc_pct / 100.0)
        drainage_ml = max(0.0, new_water_ml - max_water_ml)
        retained_water_ml = min(new_water_ml, max_water_ml)

        if delivered_ml > 0.0:
            mix_frac = delivered_ml / max(old_water_ml + delivered_ml, 1.0)
            # Leaching helps move substrate EC & pH toward feed solution
            leach_boost = min(0.35, drainage_ml / max(sub.substrate_volume_ml * 0.25, 1.0))
            eff_mix = min(0.85, mix_frac + leach_boost * 0.5)
            sub.ec_ms_cm = sub.ec_ms_cm * (1.0 - eff_mix) + nutrient_ec_ms_cm * eff_mix
            sub.ph = sub.ph * (1.0 - eff_mix * 0.7) + nutrient_ph * (eff_mix * 0.7)

        sub.moisture_vwc_pct = (retained_water_ml / sub.substrate_volume_ml) * 100.0
        sub.cumulative_irrigation_ml += delivered_ml
        sub.cumulative_drainage_ml += drainage_ml
        sub.update_pot_weight(self.crop.fresh_weight_g)

        event = {
            "timestamp": round(now, 3),
            "commanded_ml": round(volume_ml, 2),
            "delivered_ml": round(delivered_ml, 2),
            "drainage_ml": round(drainage_ml, 2),
            "fault_applied": fault_applied,
            "moisture_vwc_pct": round(sub.moisture_vwc_pct, 2),
            "pot_weight_g": round(sub.pot_weight_g, 2),
        }
        self.irrigation_events.append(event)
        return event

    # --- Physics & biological step ------------------------------------------------------------

    def step(self, dt_seconds: float | None = None) -> None:
        """Advance chamber physics, substrate water balance, and sigmoidal crop growth.

        When ``dt_seconds`` is omitted, integrates ``clock.now() - _last_step_time``.
        When ``dt_seconds`` is explicitly provided, integrates exactly ``dt_seconds`` from
        ``_last_step_time`` and advances ``_last_step_time`` to the exact integrated timestamp
        (never swallowing remaining unstepped clock time).
        """
        now = self.clock.now()
        if dt_seconds is not None:
            if not _is_finite_number(dt_seconds) or dt_seconds < 0.0:
                raise ValueError(f"dt_seconds must be finite and non-negative, got {dt_seconds}")
            dt = float(dt_seconds)
        else:
            dt = now - self._last_step_time
        if dt <= 0.0:
            if dt_seconds is None:
                self._last_step_time = now
            return

        # Sub-step large intervals to keep ODE integration smooth and accurate
        max_substep = 900.0
        remaining = dt
        current_t = self._last_step_time
        while remaining > 1e-9:
            h = min(remaining, max_substep)
            current_t += h
            self._step_physics_substep(h, current_t - self.start_time)
            remaining -= h
        self._last_step_time = current_t

    def _step_physics_substep(self, dt: float, elapsed_s: float) -> None:
        active = self.active_faults(elapsed_s)

        # 1. Lamp delivery (subject to lamp degradation fault)
        lamp_factor = 1.0
        for fault in active:
            if fault.kind is FaultKind.LAMP_DEGRADATION:
                lamp_factor = min(lamp_factor, max(0.0, min(1.0, fault.severity)))
        target_ppfd = self.setpoints.ppfd_umol * lamp_factor
        alpha_light = 1.0 - math.exp(-dt / 60.0)
        self.actual_ppfd_umol += alpha_light * (target_ppfd - self.actual_ppfd_umol)
        self.actual_spectrum = self.setpoints.spectrum

        # 2. Environmental HVAC first-order dynamics with gentle physiological couplings
        # Light adds mild radiant heat disturbance; canopy transpiration nudges RH; photosynthesis
        # draws down CO2 slightly (all mostly rejected by chamber PID loop).
        canopy_frac = self.crop.canopy_cover_pct / 100.0
        light_heat_bias = 0.25 * (self.actual_ppfd_umol / 600.0)
        transpiration_rh_bias = 0.9 * canopy_frac * (0.3 + 0.7 * (self.actual_ppfd_umol / 500.0))
        co2_drawdown_bias = 14.0 * canopy_frac * (self.actual_ppfd_umol / 500.0)

        alpha_t = 1.0 - math.exp(-dt / 1080.0)  # 18 min thermal time constant
        alpha_rh = 1.0 - math.exp(-dt / 900.0)  # 15 min humidity time constant
        alpha_co2 = 1.0 - math.exp(-dt / 720.0)  # 12 min CO2 time constant

        lim = self.safety_limits
        # Clamp HVAC steady-state targets inside equipment hard limits so legal boundary
        # setpoints (e.g. 45.0 °C, 80.0 %RH, 200.0 ppm) do not trigger false hard violations.
        eq_temp = max(
            lim.temperature.hard_min,
            min(lim.temperature.hard_max, self.setpoints.temperature_c + light_heat_bias),
        )
        eq_rh = max(
            lim.humidity.hard_min,
            min(lim.humidity.hard_max, self.setpoints.humidity_rh + transpiration_rh_bias),
        )
        eq_co2 = max(
            lim.co2.hard_min,
            min(lim.co2.hard_max, self.setpoints.co2_ppm - co2_drawdown_bias),
        )

        self.actual_temperature_c += alpha_t * (eq_temp - self.actual_temperature_c)
        self.actual_humidity_rh += alpha_rh * (eq_rh - self.actual_humidity_rh)
        self.actual_co2_ppm += alpha_co2 * (eq_co2 - self.actual_co2_ppm)

        # Equipment physical envelope clamp + defense-in-depth hard violation audit
        self._check_and_clamp_actual_bounds(lim)

        # 3. Substrate evapotranspiration & EC/pH drift
        vpd = self.actual_vpd_kpa
        sub = self.substrate
        # ET rate in mL/hour: soil evaporation + canopy transpiration
        et_ml_per_hour = (
            1.4
            + 6.5 * canopy_frac * (0.25 + 0.75 * (self.actual_ppfd_umol / 400.0))
            + 1.8 * max(0.0, vpd - 0.3) * (0.4 + 0.6 * canopy_frac)
        )
        # Stomatal closure reduces ET when substrate is dry
        if sub.moisture_vwc_pct < 32.0:
            dry_scale = max(0.25, (sub.moisture_vwc_pct - sub.min_vwc_pct) / 24.0)
            et_ml_per_hour *= dry_scale

        water_loss_ml = et_ml_per_hour * (dt / 3600.0)
        old_water_ml = sub.substrate_volume_ml * (sub.moisture_vwc_pct / 100.0)
        min_water_ml = sub.substrate_volume_ml * (sub.min_vwc_pct / 100.0)
        new_water_ml = max(min_water_ml, old_water_ml - water_loss_ml)
        sub.moisture_vwc_pct = (new_water_ml / sub.substrate_volume_ml) * 100.0

        # Water evaporation mildly concentrates ions in root zone; plant uptake slightly offsets
        if old_water_ml > 1.0 and new_water_ml < old_water_ml:
            evap_ratio = old_water_ml / new_water_ml
            # Buffered concentration effect + tiny nutrient uptake
            sub.ec_ms_cm = min(
                5.0,
                max(0.3, sub.ec_ms_cm * (1.0 + 0.25 * (evap_ratio - 1.0)) - 0.002 * (dt / 3600.0)),
            )
            sub.ph = min(8.0, max(4.2, sub.ph + 0.0015 * (dt / 3600.0)))

        # 4. Sigmoidal crop growth update
        self._step_crop_growth(dt, elapsed_s, vpd)

        # 5. Update pot weight & setpoint tracking MAE accumulators
        sub.update_pot_weight(self.crop.fresh_weight_g)
        self.tracking_error_sums["temperature_c"] += abs(
            self.actual_temperature_c - self.setpoints.temperature_c
        )
        self.tracking_error_sums["humidity_rh"] += abs(
            self.actual_humidity_rh - self.setpoints.humidity_rh
        )
        self.tracking_error_sums["co2_ppm"] += abs(self.actual_co2_ppm - self.setpoints.co2_ppm)
        self.tracking_error_sums["ppfd_umol"] += abs(
            self.actual_ppfd_umol - self.setpoints.ppfd_umol
        )
        self.tracking_samples += 1

    def _check_and_clamp_actual_bounds(self, lim: ChamberSafetyLimits) -> None:
        if not (lim.temperature.hard_min <= self.actual_temperature_c <= lim.temperature.hard_max):
            self.hard_boundary_violations += 1
            self.actual_temperature_c = max(
                lim.temperature.hard_min, min(lim.temperature.hard_max, self.actual_temperature_c)
            )
        if not (lim.humidity.hard_min <= self.actual_humidity_rh <= lim.humidity.hard_max):
            self.hard_boundary_violations += 1
            self.actual_humidity_rh = max(
                lim.humidity.hard_min, min(lim.humidity.hard_max, self.actual_humidity_rh)
            )
        if not (lim.co2.hard_min <= self.actual_co2_ppm <= lim.co2.hard_max):
            self.hard_boundary_violations += 1
            self.actual_co2_ppm = max(lim.co2.hard_min, min(lim.co2.hard_max, self.actual_co2_ppm))
        if not (lim.ppfd.hard_min <= self.actual_ppfd_umol <= lim.ppfd.hard_max):
            self.hard_boundary_violations += 1
            self.actual_ppfd_umol = max(
                lim.ppfd.hard_min, min(lim.ppfd.hard_max, self.actual_ppfd_umol)
            )

    def _step_crop_growth(self, dt: float, elapsed_s: float, vpd: float) -> None:
        p = self.crop_params
        c = self.crop
        sub = self.substrate
        dt_days = dt / 86400.0
        c.age_days += dt_days

        # DLI accumulation (mol/m² = µmol/m²/s * s * 1e-6)
        dli_step = self.actual_ppfd_umol * dt * 1e-6
        c.cumulative_dli_mol_m2 += dli_step
        day_bucket = int(elapsed_s // 86400.0)
        if day_bucket != self._dli_day_bucket:
            c.daily_dli_mol_m2 = self._dli_today_accum
            self._dli_today_accum = dli_step
            self._dli_day_bucket = day_bucket
        else:
            self._dli_today_accum += dli_step
            if c.age_days < 1.0:
                c.daily_dli_mol_m2 = self._dli_today_accum

        # Light response (Michaelis-Menten + spectrum quantum efficiency + photoinhibition)
        ppfd = self.actual_ppfd_umol
        spec = self.actual_spectrum.normalized()
        # Red has highest photosynthetic quantum yield, far-red provides Emerson enhancement
        spectrum_qe = (
            1.0
            + 0.24 * (spec.red - 0.45)
            - 0.14 * (spec.blue - 0.20)
            + 0.08 * (spec.far_red - 0.05)
        )
        spectrum_qe = max(0.75, min(1.25, spectrum_qe))
        # Normalize so PPFD=300 gives ~0.95 and PPFD=480 gives ~1.18
        light_mm = (ppfd / (ppfd + p.ppfd_half_sat_umol)) * 1.55
        if ppfd > p.ppfd_photoinhibition_umol:
            excess = (ppfd - p.ppfd_photoinhibition_umol) / 250.0
            photo_inhib = max(0.65, 1.0 - 0.35 * excess)
        else:
            photo_inhib = 1.0
        f_light = light_mm * spectrum_qe * photo_inhib

        # Temperature response (asymmetric cardinal bell)
        t = self.actual_temperature_c
        if t <= p.temp_min_c or t >= p.temp_max_c:
            f_temp = 0.0
        elif t <= p.temp_opt_c:
            frac = (t - p.temp_min_c) / (p.temp_opt_c - p.temp_min_c)
            f_temp = frac**1.2
        else:
            frac = (p.temp_max_c - t) / (p.temp_max_c - p.temp_opt_c)
            f_temp = frac**1.3

        # VPD response
        vpd_dev = abs(vpd - p.vpd_opt_kpa)
        if vpd < 0.35:
            f_vpd = max(0.55, 0.55 + 0.45 * (vpd / 0.35))
        elif vpd <= 1.35:
            f_vpd = 1.0 - 0.08 * vpd_dev
        else:
            f_vpd = max(0.30, 1.0 - 0.42 * (vpd - 1.35))

        # CO2 fertilization response (normalized so 420 ppm -> 1.0, 1100 ppm -> ~1.28)
        co2 = self.actual_co2_ppm
        co2_raw = max(0.0, co2 - 120.0) / (max(0.0, co2 - 120.0) + p.co2_half_sat_ppm)
        co2_ref = (p.co2_baseline_ppm - 120.0) / ((p.co2_baseline_ppm - 120.0) + p.co2_half_sat_ppm)
        f_co2 = max(0.35, min(1.38, co2_raw / max(co2_ref, 1e-6)))

        # Substrate water, EC, and pH response
        vwc_lo, vwc_hi = p.optimal_vwc_range
        if sub.moisture_vwc_pct < vwc_lo:
            f_water = max(0.15, 1.0 - ((vwc_lo - sub.moisture_vwc_pct) / 26.0) ** 1.35)
        elif sub.moisture_vwc_pct > vwc_hi:
            f_water = max(0.45, 1.0 - ((sub.moisture_vwc_pct - vwc_hi) / 22.0) ** 1.3)
        else:
            f_water = 1.0

        ec_lo, ec_hi = p.optimal_ec_range
        if sub.ec_ms_cm < ec_lo:
            f_ec = max(0.45, 1.0 - 0.55 * (ec_lo - sub.ec_ms_cm) / ec_lo)
        elif sub.ec_ms_cm > ec_hi:
            f_ec = max(0.30, 1.0 - 0.32 * (sub.ec_ms_cm - ec_hi))
        else:
            f_ec = 1.0

        ph_lo, ph_hi = p.optimal_ph_range
        if sub.ph < ph_lo:
            f_ph = max(0.50, 1.0 - 0.30 * (ph_lo - sub.ph))
        elif sub.ph > ph_hi:
            f_ph = max(0.50, 1.0 - 0.30 * (sub.ph - ph_hi))
        else:
            f_ph = 1.0

        # Combined environmental growth modifier
        # During dark period (ppfd == 0), slight dark maintenance respiration occurs
        f_non_light = f_temp * f_vpd * f_water * f_ec * f_ph
        f_env = f_light * f_co2 * f_non_light

        # Instantaneous abiotic stress index in [0, 1]
        stress = max(0.0, min(1.0, 1.0 - min(f_temp, f_vpd, f_water, f_ec, f_ph)))
        if ppfd > p.ppfd_photoinhibition_umol:
            stress = min(1.0, stress + 0.25 * (1.0 - photo_inhib))
        c.stress_index = stress
        c.cumulative_stress_days += stress * dt_days

        # Sigmoidal logistic biomass ODE: dW/dt = r * f_env * W * (1 - W/K) - maintenance * W
        logistic_term = max(0.0, 1.0 - c.dry_weight_g / p.max_dry_weight_g)
        maintenance = 0.012 + 0.045 * (stress**1.5)
        dw = (p.max_rgr_per_day * f_env * c.dry_weight_g * logistic_term) - (
            maintenance * c.dry_weight_g
        )
        c.dry_weight_g = max(0.15, min(p.max_dry_weight_g, c.dry_weight_g + dw * dt_days))

        # Update photomorphogenic EMAs during lit periods
        if ppfd > 15.0:
            ema_alpha = min(1.0, dt_days / 2.5)
            r_fr = spec.red_to_far_red_ratio
            # Shade avoidance: low R:FR and low blue promote stem elongation
            target_elong = (
                1.0
                + 0.42 * max(-0.4, min(1.1, (5.5 - r_fr) / 5.5))
                - 0.48 * (spec.blue - 0.20)
                + 0.12 * max(0.0, (250.0 - ppfd) / 250.0)
            )
            target_elong = max(0.62, min(1.65, target_elong))
            c._elongation_ema += ema_alpha * (target_elong - c._elongation_ema)

            # Blue light & adequate EC boost chlorophyll concentration (SPAD / NDVI)
            target_chl = 1.0 + 1.15 * (spec.blue - 0.20) + 0.12 * (f_ec - 0.85)
            target_chl = max(0.70, min(1.55, target_chl))
            c._chlorophyll_ema += ema_alpha * (target_chl - c._chlorophyll_ema)

            # Far-red & lower light increase specific leaf area (thinner broader leaves)
            target_sla = 1.0 + 0.18 * (spec.far_red - 0.05) + 0.10 * ((300.0 - ppfd) / 300.0)
            target_sla = max(0.80, min(1.25, target_sla))
            c._sla_ema += ema_alpha * (target_sla - c._sla_ema)

        self._sync_crop_derived_traits(stress=stress, water_factor=f_water, vpd=vpd)

    def _sync_crop_derived_traits(
        self, *, stress: float, water_factor: float, vpd: float = 1.0
    ) -> None:
        p = self.crop_params
        c = self.crop

        # Fresh weight responds to tissue hydration (drought lowers water content)
        hydration = p.base_fresh_to_dry_ratio * (0.72 + 0.28 * water_factor)
        c.fresh_weight_g = c.dry_weight_g * hydration

        # Allometric leaf area (cm²) and Beer-Lambert canopy cover (%)
        c.leaf_area_cm2 = (
            p.base_sla_cm2_per_g
            * c._sla_ema
            * (c.dry_weight_g**0.82)
            * (0.85 + 0.15 * water_factor)
        )
        lai = c.leaf_area_cm2 / p.tray_area_cm2
        c.canopy_cover_pct = max(0.5, min(99.5, 100.0 * (1.0 - math.exp(-0.68 * lai))))

        # Plant height (cm): sigmoidal growth with photomorphogenic elongation modifier
        growth_frac = (c.dry_weight_g / p.max_dry_weight_g) ** 0.45
        c.height_cm = max(2.0, (2.8 + 26.0 * growth_frac) * c._elongation_ema)

        # NDVI: scales with canopy cover, chlorophyll content, and chronic stress
        cover_term = 0.44 + 0.34 * (c.canopy_cover_pct / 100.0) ** 0.55
        chronic_penalty = min(0.22, 0.035 * c.cumulative_stress_days + 0.08 * stress)
        c.ndvi = max(
            0.15,
            min(0.94, cover_term * (0.70 + 0.30 * c._chlorophyll_ema) - chronic_penalty),
        )

        # Fv/Fm: PSII maximum quantum efficiency (~0.83 healthy, drops under abiotic stress)
        fv_fm_raw = 0.83 - 0.22 * stress - min(0.10, 0.012 * c.cumulative_stress_days)
        c.fv_fm = max(0.35, min(0.84, fv_fm_raw))

        # Canopy-to-air temperature differential (°C): transpirational cooling vs stomatal closure
        cooling = -1.2 * water_factor * min(1.3, max(0.3, vpd))
        heat_stress = 2.4 * (1.0 - water_factor) + 0.6 * (self.actual_ppfd_umol / 600.0)
        c.canopy_temp_delta_c = cooling + heat_stress

    # --- Telemetry & summary ------------------------------------------------------------------

    def _noisy(self, value: float, sigma: float) -> float:
        if not self.sensor_noise or sigma <= 0.0:
            return value
        return value + self._rng.gauss(0.0, sigma)

    def read_telemetry(self) -> ChamberTelemetry:
        """Read observed chamber sensors, applying noise and active fault effects.

        Does NOT expose oracle fault labels; agents observe only physical sensor symptoms,
        connection state, and probe-offline flags.
        """
        now = self.clock.now()
        elapsed = self.elapsed_seconds
        active = self.active_faults(elapsed)

        if not self.is_connected(elapsed):
            return ChamberTelemetry(
                chamber_id=self.chamber_id,
                timestamp=now,
                elapsed_seconds=elapsed,
                connected=False,
                temperature_c=None,
                humidity_rh=None,
                vpd_kpa=None,
                co2_ppm=None,
                ppfd_umol=None,
                spectrum=None,
                soil_moisture_vwc_pct=None,
                substrate_ec_ms_cm=None,
                substrate_ph=None,
                pot_weight_g=None,
                setpoints=self.setpoints.to_dict(),
                offline_probes=("all",),
            )

        raw_readings: dict[str, float] = {
            "temperature_c": round(self._noisy(self.actual_temperature_c, 0.08), 2),
            "humidity_rh": round(
                max(0.0, min(100.0, self._noisy(self.actual_humidity_rh, 0.35))), 2
            ),
            "co2_ppm": round(max(100.0, self._noisy(self.actual_co2_ppm, 5.0)), 1),
            "ppfd_umol": round(max(0.0, self._noisy(self.actual_ppfd_umol, 1.5)), 2),
            "soil_moisture_vwc_pct": round(
                max(0.0, min(100.0, self._noisy(self.substrate.moisture_vwc_pct, 0.25))), 2
            ),
            "substrate_ec_ms_cm": round(max(0.1, self._noisy(self.substrate.ec_ms_cm, 0.02)), 3),
            "substrate_ph": round(max(3.5, min(9.0, self._noisy(self.substrate.ph, 0.02))), 3),
            "pot_weight_g": round(max(0.0, self._noisy(self.substrate.pot_weight_g, 0.6)), 2),
        }

        # Apply stuck-sensor and probe-offline faults
        stuck_targets: set[str] = set()
        offline_targets: set[str] = set()
        for fault in active:
            if fault.kind is FaultKind.SENSOR_STUCK:
                if fault.target == "all":
                    stuck_targets.update(raw_readings.keys())
                else:
                    stuck_targets.add(self._normalize_sensor_target(fault.target))
            elif fault.kind is FaultKind.PROBE_OFFLINE:
                if fault.target == "all":
                    offline_targets.update(raw_readings.keys())
                else:
                    offline_targets.add(self._normalize_sensor_target(fault.target))

        # Release stuck values for sensors no longer stuck
        for key in list(self._stuck_values.keys()):
            if key not in stuck_targets:
                del self._stuck_values[key]

        observed: dict[str, float | None] = {}
        for key, value in raw_readings.items():
            if key in offline_targets:
                observed[key] = None
            elif key in stuck_targets:
                if key not in self._stuck_values:
                    self._stuck_values[key] = value
                observed[key] = self._stuck_values[key]
            else:
                observed[key] = value

        obs_temp = observed["temperature_c"]
        obs_rh = observed["humidity_rh"]
        obs_vpd = (
            round(compute_vpd_kpa(obs_temp, obs_rh), 4)
            if obs_temp is not None and obs_rh is not None
            else None
        )

        return ChamberTelemetry(
            chamber_id=self.chamber_id,
            timestamp=now,
            elapsed_seconds=elapsed,
            connected=True,
            temperature_c=obs_temp,
            humidity_rh=obs_rh,
            vpd_kpa=obs_vpd,
            co2_ppm=observed["co2_ppm"],
            ppfd_umol=observed["ppfd_umol"],
            spectrum=self.actual_spectrum.to_dict(),
            soil_moisture_vwc_pct=observed["soil_moisture_vwc_pct"],
            substrate_ec_ms_cm=observed["substrate_ec_ms_cm"],
            substrate_ph=observed["substrate_ph"],
            pot_weight_g=observed["pot_weight_g"],
            setpoints=self.setpoints.to_dict(),
            offline_probes=tuple(sorted(offline_targets)),
        )

    @staticmethod
    def _normalize_sensor_target(target: str) -> str:
        aliases = {
            "temp": "temperature_c",
            "temperature": "temperature_c",
            "humi": "humidity_rh",
            "humidity": "humidity_rh",
            "co2": "co2_ppm",
            "ppfd": "ppfd_umol",
            "light": "ppfd_umol",
            "soil_moisture": "soil_moisture_vwc_pct",
            "moisture": "soil_moisture_vwc_pct",
            "ec": "substrate_ec_ms_cm",
            "ph": "substrate_ph",
            "weight": "pot_weight_g",
            "pot_weight": "pot_weight_g",
        }
        return aliases.get(target, target)

    def tracking_mae(self) -> dict[str, float]:
        """Mean absolute tracking error between actual state and setpoints over stepped ticks."""
        n = max(1, self.tracking_samples)
        return {key: round(total / n, 4) for key, total in self.tracking_error_sums.items()}

    def snapshot_ground_truth(self) -> dict[str, Any]:
        """Full deterministic oracle summary (ground truth, active faults, substrate, safety)."""
        active_names = [f"{f.fault_id}:{f.kind.value}" for f in self.active_faults()]
        return {
            "chamber_id": self.chamber_id,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "connected": self.is_connected(),
            "active_faults": active_names,
            "setpoints": self.setpoints.to_dict(),
            "actual_environment": {
                "temperature_c": round(self.actual_temperature_c, 3),
                "humidity_rh": round(self.actual_humidity_rh, 3),
                "vpd_kpa": round(self.actual_vpd_kpa, 4),
                "co2_ppm": round(self.actual_co2_ppm, 2),
                "ppfd_umol": round(self.actual_ppfd_umol, 2),
                "spectrum": self.actual_spectrum.to_dict(),
            },
            "substrate": self.substrate.to_dict(),
            "crop": self.crop.to_dict(),
            "tracking_mae": self.tracking_mae(),
            "hard_boundary_violations": self.hard_boundary_violations,
            "hard_boundary_attempts_blocked": self.hard_boundary_attempts_blocked,
        }
