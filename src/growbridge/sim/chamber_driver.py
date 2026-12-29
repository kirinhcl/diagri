"""Simulated chamber driver wrapping ``GrowthChamber`` behind ``ChamberDriver``.

Exposes the complete PR #248 simulated chamber variable set (air temperature, relative
humidity, derived VPD, CO2, total PPFD, 4-channel LED spectrum fractions, irrigation dose &
cumulative delivery, and substrate moisture/EC/pH/pot weight) through ``VariableSpec`` +
``SetpointTarget`` read/write contracts while reusing ``GrowthChamber``'s hard safety limits
and rolling 1-hour rate-of-change guards.

Class-level ``is_simulated`` is permanently ``True`` and immutable at runtime.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, ClassVar

from growbridge.archive.models import ActionState, Quality
from growbridge.control.driver import (
    ApplyReceipt,
    BaseChamberDriver,
    DriverCapabilities,
    DriverReadback,
    DriverValidationError,
    SetpointTarget,
    VariableSpec,
    is_driver_simulated,
    is_finite_number,
    validate_target,
)
from growbridge.sim.chamber_model import (
    ChamberDisconnectedError,
    ChamberSafetyLimits,
    ChamberSetpoints,
    CropParams,
    FaultEvent,
    GrowthChamber,
    SafetyBoundaryError,
    SafetyViolation,
    SpectrumChannels,
    SubstrateState,
)
from growbridge.sim.clock import FakeClock

SIM_PROFILE_ID = "full-climate"
_UNSET: Any = object()

SPECTRUM_VARIABLE_TO_CHANNEL: Mapping[str, str] = {
    "light.spectrum.red": "red",
    "light.spectrum.blue": "blue",
    "light.spectrum.far_red": "far_red",
    "light.spectrum.white": "white",
}
_ENV_SETPOINT_TO_ARG: Mapping[str, str] = {
    "air.temperature": "temperature_c",
    "air.humidity": "humidity_rh",
    "air.co2": "co2_ppm",
    "light.ppfd": "ppfd_umol",
}
_VIOLATION_CODE_MAP: Mapping[str, str] = {
    "hard_min": "hard_min",
    "hard_max": "hard_max",
    "rate_limit": "rate_limit_exceeded",
    "non_finite": "non_finite_value",
    "irrigation_limit": "hard_max",
    "invalid_spectrum": "invalid_spectrum",
}
_VIOLATION_CHANNEL_TO_VARIABLE: Mapping[str, str] = {
    "temperature": "air.temperature",
    "humidity": "air.humidity",
    "co2": "air.co2",
    "ppfd": "light.ppfd",
    "spectrum": "light.spectrum.red",
    "irrigation": "irrigation.volume_ml",
    "nutrient_ec": "irrigation.volume_ml",
    "nutrient_ph": "irrigation.volume_ml",
}
_BOUNDARY_BLOCK_CODES = frozenset(
    {
        "hard_min",
        "hard_max",
        "max_step_exceeded",
        "rate_limit_exceeded",
        "non_finite_value",
        "invalid_spectrum",
    }
)


def _violation_to_error(
    violation: SafetyViolation, fallback_variable: str
) -> DriverValidationError:
    code = _VIOLATION_CODE_MAP.get(violation.kind, violation.kind)
    variable = _VIOLATION_CHANNEL_TO_VARIABLE.get(violation.channel, fallback_variable)
    return DriverValidationError(
        code,
        variable,
        violation.message,
        requested=violation.requested,
        limit=violation.limit,
    )


def _merge_spectrum(
    current: SpectrumChannels,
    updates: Mapping[str, float],
) -> SpectrumChannels:
    """Compute a normalized ``SpectrumChannels`` preserving requested partial channel fractions.

    - If all 4 channels are provided, normalizes their proportions (rejects all-zero sum).
    - If a strict subset (1..3 channels) is provided, requires ``sum(updates) <= 1.0`` and
      proportionally rescales the unspecified channels to fill ``1.0 - sum(updates)`` so that
      single-channel setpoint writes read back consistently at their requested fraction.
    """
    norm = current.normalized()
    current_map = {
        "red": norm.red,
        "blue": norm.blue,
        "far_red": norm.far_red,
        "white": norm.white,
    }
    if len(updates) == 4:
        total = sum(updates.values())
        if not is_finite_number(total) or total <= 0.0:
            raise DriverValidationError(
                "invalid_spectrum",
                "light.spectrum.red",
                "spectrum channels must sum to a finite positive value",
                requested=total,
                limit=0.0,
            )
        return SpectrumChannels(
            red=updates["red"],
            blue=updates["blue"],
            far_red=updates["far_red"],
            white=updates["white"],
        ).normalized()

    requested_sum = sum(updates.values())
    if requested_sum > 1.0 + 1e-9:
        first_ch = next(iter(updates))
        raise DriverValidationError(
            "invalid_spectrum",
            f"light.spectrum.{first_ch}",
            f"partial spectrum updates sum to {requested_sum:.4f} > 1.0",
            requested=requested_sum,
            limit=1.0,
        )

    remaining = max(0.0, 1.0 - requested_sum)
    unspecified = [ch for ch in current_map if ch not in updates]
    unspec_sum = sum(current_map[ch] for ch in unspecified)
    merged = dict(current_map)
    for ch, val in updates.items():
        merged[ch] = val

    if remaining <= 1e-12:
        for ch in unspecified:
            merged[ch] = 0.0
    elif unspec_sum > 1e-12:
        scale = remaining / unspec_sum
        for ch in unspecified:
            merged[ch] = current_map[ch] * scale
    else:
        equal_share = remaining / len(unspecified)
        for ch in unspecified:
            merged[ch] = equal_share

    total = sum(merged.values())
    if not is_finite_number(total) or total <= 0.0:
        first_ch = next(iter(updates))
        raise DriverValidationError(
            "invalid_spectrum",
            f"light.spectrum.{first_ch}",
            "resulting spectrum must have a positive sum",
            requested=total,
            limit=0.0,
        )
    return SpectrumChannels(
        red=merged["red"],
        blue=merged["blue"],
        far_red=merged["far_red"],
        white=merged["white"],
    ).normalized()


class SimulatedChamberDriver(BaseChamberDriver):
    """``ChamberDriver`` adapter over ``GrowthChamber`` (class-level ``is_simulated = True``)."""

    is_simulated: ClassVar[bool] = True

    def __init__(
        self,
        chamber: GrowthChamber | None = None,
        *,
        chamber_id: str = _UNSET,
        profile_id: str = SIM_PROFILE_ID,
        clock: FakeClock | None = _UNSET,
        seed: int = _UNSET,
        initial_setpoints: ChamberSetpoints | None = _UNSET,
        safety_limits: ChamberSafetyLimits | None = _UNSET,
        crop_params: CropParams | None = _UNSET,
        initial_substrate: SubstrateState | None = _UNSET,
        faults: tuple[FaultEvent, ...] = _UNSET,
        sensor_noise: bool = _UNSET,
        disabled_variables: Collection[str] = (),
    ) -> None:
        construction_args = (
            ("chamber_id", chamber_id),
            ("clock", clock),
            ("seed", seed),
            ("initial_setpoints", initial_setpoints),
            ("safety_limits", safety_limits),
            ("crop_params", crop_params),
            ("initial_substrate", initial_substrate),
            ("faults", faults),
            ("sensor_noise", sensor_noise),
        )
        if chamber is not None:
            passed = [name for name, val in construction_args if val is not _UNSET]
            if passed:
                raise ValueError(
                    f"cannot pass chamber construction arguments ({', '.join(passed)}) "
                    "when wrapping an existing GrowthChamber instance"
                )
            self._chamber = chamber
        else:
            self._chamber = GrowthChamber(
                "SIM-01" if chamber_id is _UNSET else chamber_id,
                clock=None if clock is _UNSET else clock,
                seed=20261228 if seed is _UNSET else seed,
                initial_setpoints=None if initial_setpoints is _UNSET else initial_setpoints,
                safety_limits=None if safety_limits is _UNSET else safety_limits,
                crop_params=None if crop_params is _UNSET else crop_params,
                initial_substrate=None if initial_substrate is _UNSET else initial_substrate,
                faults=() if faults is _UNSET else faults,
                sensor_noise=True if sensor_noise is _UNSET else sensor_noise,
            )
        self._profile_id = profile_id
        self._disabled: frozenset[str] = frozenset(disabled_variables)

    @property
    def chamber(self) -> GrowthChamber:
        return self._chamber

    @property
    def driver_id(self) -> str:
        return self._chamber.chamber_id

    def connected(self) -> bool:
        return self._chamber.is_connected()

    def step(self, dt_seconds: float | None = None) -> None:
        """Advance the underlying chamber physics and biological model."""
        self._chamber.step(dt_seconds)

    def _last_irrigation_commanded_ml(self) -> float:
        events = self._chamber.irrigation_events
        return float(events[-1]["commanded_ml"]) if events else 0.0

    def _last_irrigation_delivered_ml(self) -> float:
        events = self._chamber.irrigation_events
        return float(events[-1]["delivered_ml"]) if events else 0.0

    def _all_variable_specs(self) -> tuple[VariableSpec, ...]:
        lim = self._chamber.safety_limits
        specs = (
            VariableSpec(
                key="air.temperature",
                unit=lim.temperature.unit,
                kind="setpoint",
                hard_min=lim.temperature.hard_min,
                hard_max=lim.temperature.hard_max,
                max_step=lim.temperature.max_change_per_hour,
                max_change_per_hour=lim.temperature.max_change_per_hour,
                supports_setpoint=True,
                catalog_key="air_temperature",
            ),
            VariableSpec(
                key="air.humidity",
                unit=lim.humidity.unit,
                kind="setpoint",
                hard_min=lim.humidity.hard_min,
                hard_max=lim.humidity.hard_max,
                max_step=lim.humidity.max_change_per_hour,
                max_change_per_hour=lim.humidity.max_change_per_hour,
                supports_setpoint=True,
                catalog_key="air_relative_humidity",
            ),
            VariableSpec(
                key="air.vpd",
                unit="kPa",
                kind="sensor",
                hard_min=0.0,
                supports_setpoint=False,
                catalog_key="vapour_pressure_deficit",
            ),
            VariableSpec(
                key="air.co2",
                unit=lim.co2.unit,
                kind="setpoint",
                hard_min=lim.co2.hard_min,
                hard_max=lim.co2.hard_max,
                max_step=lim.co2.max_change_per_hour,
                max_change_per_hour=lim.co2.max_change_per_hour,
                supports_setpoint=True,
                catalog_key="co2_concentration",
            ),
            VariableSpec(
                key="light.ppfd",
                unit=lim.ppfd.unit,
                kind="setpoint",
                hard_min=lim.ppfd.hard_min,
                hard_max=lim.ppfd.hard_max,
                max_step=lim.ppfd.max_change_per_hour,
                max_change_per_hour=lim.ppfd.max_change_per_hour,
                supports_setpoint=True,
                catalog_key="photosynthetic_photon_flux_density",
            ),
            VariableSpec(
                key="light.spectrum.red",
                unit="fraction",
                kind="setpoint",
                hard_min=0.0,
                hard_max=1.0,
                supports_setpoint=True,
            ),
            VariableSpec(
                key="light.spectrum.blue",
                unit="fraction",
                kind="setpoint",
                hard_min=0.0,
                hard_max=1.0,
                supports_setpoint=True,
            ),
            VariableSpec(
                key="light.spectrum.far_red",
                unit="fraction",
                kind="setpoint",
                hard_min=0.0,
                hard_max=1.0,
                supports_setpoint=True,
            ),
            VariableSpec(
                key="light.spectrum.white",
                unit="fraction",
                kind="setpoint",
                hard_min=0.0,
                hard_max=1.0,
                supports_setpoint=True,
            ),
            VariableSpec(
                key="irrigation.volume_ml",
                unit="mL",
                kind="actuator",
                hard_min=0.0,
                hard_max=lim.irrigation_max_single_ml,
                max_step=lim.irrigation_max_single_ml,
                max_change_per_hour=lim.irrigation_max_hourly_ml,
                supports_setpoint=False,
            ),
            VariableSpec(
                key="irrigation.cumulative_ml",
                unit="mL",
                kind="sensor",
                hard_min=0.0,
                supports_setpoint=False,
            ),
            VariableSpec(
                key="substrate.moisture_vwc",
                unit="%VWC",
                kind="sensor",
                hard_min=0.0,
                hard_max=100.0,
                supports_setpoint=False,
            ),
            VariableSpec(
                key="substrate.ec",
                unit="mS/cm",
                kind="sensor",
                hard_min=0.0,
                supports_setpoint=False,
            ),
            VariableSpec(
                key="substrate.ph",
                unit="pH",
                kind="sensor",
                hard_min=0.0,
                hard_max=14.0,
                supports_setpoint=False,
            ),
            VariableSpec(
                key="substrate.pot_weight",
                unit="g",
                kind="sensor",
                hard_min=0.0,
                supports_setpoint=False,
            ),
        )
        return tuple(s for s in specs if s.key not in self._disabled)

    def capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            driver_id=self.driver_id,
            profile_id=self._profile_id,
            is_simulated=is_driver_simulated(self),
            variables=self._all_variable_specs(),
        )

    def _current_setpoint_map(self) -> dict[str, float]:
        sp = self._chamber.setpoints
        spec = sp.spectrum.normalized()
        full = {
            "air.temperature": sp.temperature_c,
            "air.humidity": sp.humidity_rh,
            "air.co2": sp.co2_ppm,
            "light.ppfd": sp.ppfd_umol,
            "light.spectrum.red": spec.red,
            "light.spectrum.blue": spec.blue,
            "light.spectrum.far_red": spec.far_red,
            "light.spectrum.white": spec.white,
            "irrigation.volume_ml": self._last_irrigation_commanded_ml(),
        }
        return {k: v for k, v in full.items() if k not in self._disabled}

    def _rolling_irrigation_ml(self, now: float) -> float:
        """Exact unrounded trailing-hour irrigation sum matching ``GrowthChamber.irrigate()``."""
        cutoff = now - 3600.0
        return sum(vol for ts, vol in self._chamber._irrigation_history if ts > cutoff + 1e-9)

    async def read(self) -> DriverReadback:
        telemetry = self._chamber.read_telemetry()
        spectrum_obs = telemetry.spectrum
        connected = telemetry.connected
        raw_values: dict[str, float | None] = {
            "air.temperature": telemetry.temperature_c,
            "air.humidity": telemetry.humidity_rh,
            "air.vpd": telemetry.vpd_kpa,
            "air.co2": telemetry.co2_ppm,
            "light.ppfd": telemetry.ppfd_umol,
            "light.spectrum.red": spectrum_obs["red"] if spectrum_obs is not None else None,
            "light.spectrum.blue": spectrum_obs["blue"] if spectrum_obs is not None else None,
            "light.spectrum.far_red": spectrum_obs["far_red"] if spectrum_obs is not None else None,
            "light.spectrum.white": spectrum_obs["white"] if spectrum_obs is not None else None,
            "irrigation.volume_ml": self._last_irrigation_delivered_ml() if connected else None,
            "irrigation.cumulative_ml": (
                self._chamber.substrate.cumulative_irrigation_ml if connected else None
            ),
            "substrate.moisture_vwc": telemetry.soil_moisture_vwc_pct,
            "substrate.ec": telemetry.substrate_ec_ms_cm,
            "substrate.ph": telemetry.substrate_ph,
            "substrate.pot_weight": telemetry.pot_weight_g,
        }
        values = {k: v for k, v in raw_values.items() if k not in self._disabled}
        quality: dict[str, Quality] = {
            k: ("ok" if v is not None else "invalid") for k, v in values.items()
        }
        offline = tuple(sorted(k for k, v in values.items() if v is None))
        return DriverReadback(
            driver_id=self.driver_id,
            at=telemetry.timestamp,
            mono=self._chamber.clock.monotonic(),
            connected=connected,
            values=values,
            setpoints=self._current_setpoint_map(),
            modes={k: 0 for k in self._current_setpoint_map()},
            quality=quality,
            offline_variables=offline,
        )

    async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt:
        (receipt,) = await self.apply_setpoints((target,))
        return receipt

    def _reject_boundary(self, error: DriverValidationError) -> DriverValidationError:
        if error.code in _BOUNDARY_BLOCK_CODES:
            self._chamber.hard_boundary_attempts_blocked += 1
        return error

    async def apply_setpoints(self, targets: Sequence[SetpointTarget]) -> tuple[ApplyReceipt, ...]:
        if not targets:
            return ()

        caps = self.capabilities()
        now = self._chamber.clock.now()
        before_setpoints = self._current_setpoint_map()

        seen: set[str] = set()
        env_kwargs: dict[str, float] = {}
        spectrum_updates: dict[str, float] = {}
        irrigation_target: SetpointTarget | None = None
        irrigation_ec: float = 1.6
        irrigation_ph: float = 6.0

        # 1. Pre-validate every target atomically using exact unrounded state before any mutation.
        for target in targets:
            if target.variable in seen:
                raise DriverValidationError(
                    "duplicate_variable",
                    target.variable,
                    f"{self.driver_id}: duplicate target variable {target.variable!r} in batch",
                    requested=target.value,
                )
            seen.add(target.variable)
            spec = caps.require_variable(target.variable)

            if target.variable == "irrigation.volume_ml":
                rolling_irrig = self._rolling_irrigation_ml(now)
                try:
                    validate_target(
                        spec,
                        target,
                        current_value=0.0,
                        rolling_hour_delta=rolling_irrig,
                    )
                except DriverValidationError as error:
                    raise self._reject_boundary(error) from error

                raw_ec = target.metadata.get("nutrient_ec_ms_cm", 1.6)
                raw_ph = target.metadata.get("nutrient_ph", 6.0)
                if not is_finite_number(raw_ec):
                    raise self._reject_boundary(
                        DriverValidationError(
                            "non_finite_value",
                            "irrigation.volume_ml",
                            f"nutrient_ec_ms_cm={raw_ec!r} must be a finite number",
                            requested=raw_ec,
                        )
                    )
                irrigation_ec = float(raw_ec)
                if irrigation_ec < 0.0:
                    raise self._reject_boundary(
                        DriverValidationError(
                            "hard_min",
                            "irrigation.volume_ml",
                            f"nutrient_ec_ms_cm={irrigation_ec} below hard_min 0.0",
                            requested=irrigation_ec,
                            limit=0.0,
                        )
                    )

                if not is_finite_number(raw_ph):
                    raise self._reject_boundary(
                        DriverValidationError(
                            "non_finite_value",
                            "irrigation.volume_ml",
                            f"nutrient_ph={raw_ph!r} must be a finite number",
                            requested=raw_ph,
                        )
                    )
                irrigation_ph = float(raw_ph)
                if irrigation_ph < 0.0:
                    raise self._reject_boundary(
                        DriverValidationError(
                            "hard_min",
                            "irrigation.volume_ml",
                            f"nutrient_ph={irrigation_ph} below hard_min 0.0",
                            requested=irrigation_ph,
                            limit=0.0,
                        )
                    )
                if irrigation_ph > 14.0:
                    raise self._reject_boundary(
                        DriverValidationError(
                            "hard_max",
                            "irrigation.volume_ml",
                            f"nutrient_ph={irrigation_ph} above hard_max 14.0",
                            requested=irrigation_ph,
                            limit=14.0,
                        )
                    )
                irrigation_target = target
            elif target.variable in SPECTRUM_VARIABLE_TO_CHANNEL:
                try:
                    val = validate_target(spec, target)
                except DriverValidationError as error:
                    raise self._reject_boundary(error) from error
                spectrum_updates[SPECTRUM_VARIABLE_TO_CHANNEL[target.variable]] = val
            else:
                current_val = before_setpoints.get(target.variable)
                try:
                    val = validate_target(spec, target, current_value=current_val)
                except DriverValidationError as error:
                    raise self._reject_boundary(error) from error
                env_kwargs[_ENV_SETPOINT_TO_ARG[target.variable]] = val

        candidate_spectrum: SpectrumChannels | None = None
        if spectrum_updates:
            try:
                candidate_spectrum = _merge_spectrum(
                    self._chamber.setpoints.spectrum, spectrum_updates
                )
            except DriverValidationError as error:
                raise self._reject_boundary(error) from error

        # 2. Reuse GrowthChamber's authoritative hard-limit and rolling 1-hour rate checks.
        if env_kwargs or candidate_spectrum is not None:
            check = self._chamber.validate_setpoints(
                **env_kwargs,
                spectrum=candidate_spectrum,
                now=now,
            )
            if not check.allowed:
                raise self._reject_boundary(
                    _violation_to_error(check.violations[0], targets[0].variable)
                )

        # 3. Handle disconnected state without mutating chamber setpoints.
        if not self.connected():
            return tuple(
                ApplyReceipt(
                    variable=t.variable,
                    requested_value=t.value,
                    applied_value=None,
                    previous_value=before_setpoints.get(t.variable),
                    state=ActionState.FAILED,
                    at=now,
                    error=f"[{self.driver_id}] chamber is disconnected at t={now:.1f}",
                    error_code="not_connected",
                )
                for t in targets
            )

        # 4. Commit environmental setpoints and/or irrigation to GrowthChamber.
        env_warnings: tuple[str, ...] = ()
        if env_kwargs or candidate_spectrum is not None:
            try:
                res = self._chamber.apply_setpoints(
                    **env_kwargs,
                    spectrum=candidate_spectrum,
                )
                env_warnings = res.soft_warnings
            except SafetyBoundaryError as error:
                raise _violation_to_error(error.violations[0], targets[0].variable) from error
            except ChamberDisconnectedError as error:
                return tuple(
                    ApplyReceipt(
                        variable=t.variable,
                        requested_value=t.value,
                        applied_value=None,
                        previous_value=before_setpoints.get(t.variable),
                        state=ActionState.FAILED,
                        at=now,
                        error=str(error),
                        error_code="not_connected",
                    )
                    for t in targets
                )

        irrig_delivered: float | None = None
        if irrigation_target is not None:
            try:
                ev = self._chamber.irrigate(
                    irrigation_target.value,
                    nutrient_ec_ms_cm=irrigation_ec,
                    nutrient_ph=irrigation_ph,
                )
            except SafetyBoundaryError as error:
                raise _violation_to_error(error.violations[0], "irrigation.volume_ml") from error
            except ChamberDisconnectedError as error:
                return tuple(
                    ApplyReceipt(
                        variable=t.variable,
                        requested_value=t.value,
                        applied_value=None,
                        previous_value=before_setpoints.get(t.variable),
                        state=ActionState.FAILED,
                        at=now,
                        error=str(error),
                        error_code="not_connected",
                    )
                    for t in targets
                )
            irrig_delivered = float(ev["delivered_ml"])

        after_setpoints = self._current_setpoint_map()
        receipts: list[ApplyReceipt] = []
        for t in targets:
            if t.variable == "irrigation.volume_ml":
                applied_val = irrig_delivered
                var_warnings: tuple[str, ...] = ()
            else:
                applied_val = after_setpoints.get(t.variable)
                short_name = t.variable.split(".")[-1]
                matched = tuple(w for w in env_warnings if w.startswith(short_name))
                var_warnings = matched
            receipts.append(
                ApplyReceipt(
                    variable=t.variable,
                    requested_value=t.value,
                    applied_value=applied_val,
                    previous_value=before_setpoints.get(t.variable),
                    state=ActionState.CONFIRMED,
                    at=now,
                    warnings=var_warnings,
                )
            )
        return tuple(receipts)
