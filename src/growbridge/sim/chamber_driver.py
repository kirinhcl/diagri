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
from typing import ClassVar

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
        chamber_id: str = "SIM-01",
        profile_id: str = SIM_PROFILE_ID,
        clock: FakeClock | None = None,
        seed: int = 20261228,
        initial_setpoints: ChamberSetpoints | None = None,
        safety_limits: ChamberSafetyLimits | None = None,
        crop_params: CropParams | None = None,
        initial_substrate: SubstrateState | None = None,
        faults: tuple[FaultEvent, ...] = (),
        sensor_noise: bool = True,
        disabled_variables: Collection[str] = (),
    ) -> None:
        if chamber is not None:
            self._chamber = chamber
        else:
            self._chamber = GrowthChamber(
                chamber_id,
                clock=clock,
                seed=seed,
                initial_setpoints=initial_setpoints,
                safety_limits=safety_limits,
                crop_params=crop_params,
                initial_substrate=initial_substrate,
                faults=faults,
                sensor_noise=sensor_noise,
            )
        self._profile_id = profile_id
        self._disabled: frozenset[str] = frozenset(disabled_variables)
        self._last_irrigation_commanded_ml: float = 0.0
        self._last_irrigation_delivered_ml: float = 0.0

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
            is_simulated=is_driver_simulated(type(self)),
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
            "irrigation.volume_ml": self._last_irrigation_commanded_ml,
        }
        return {k: v for k, v in full.items() if k not in self._disabled}

    def _rolling_irrigation_ml(self, now: float) -> float:
        cutoff = now - 3600.0
        return sum(
            float(ev["commanded_ml"])
            for ev in self._chamber.irrigation_events
            if float(ev["timestamp"]) > cutoff + 1e-9
        )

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
            "irrigation.volume_ml": self._last_irrigation_delivered_ml if connected else None,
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

        # 1. Pre-validate every target atomically before mutating chamber state.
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
                validate_target(
                    spec,
                    target,
                    current_value=0.0,
                    rolling_hour_delta=rolling_irrig,
                )
                irrigation_ec = target.metadata.get("nutrient_ec_ms_cm", 1.6)
                irrigation_ph = target.metadata.get("nutrient_ph", 6.0)
                if not is_finite_number(irrigation_ec) or float(irrigation_ec) < 0.0:
                    raise DriverValidationError(
                        "non_finite_value" if not is_finite_number(irrigation_ec) else "hard_min",
                        "irrigation.volume_ml",
                        f"nutrient_ec_ms_cm={irrigation_ec!r} must be finite and >= 0",
                        requested=irrigation_ec,
                        limit=0.0,
                    )
                if not is_finite_number(irrigation_ph) or not (0.0 <= float(irrigation_ph) <= 14.0):
                    raise DriverValidationError(
                        "non_finite_value" if not is_finite_number(irrigation_ph) else "hard_max",
                        "irrigation.volume_ml",
                        f"nutrient_ph={irrigation_ph!r} must be finite and within [0, 14]",
                        requested=irrigation_ph,
                        limit=14.0,
                    )
                irrigation_ec = float(irrigation_ec)
                irrigation_ph = float(irrigation_ph)
                irrigation_target = target
            elif target.variable in SPECTRUM_VARIABLE_TO_CHANNEL:
                val = validate_target(spec, target)
                spectrum_updates[SPECTRUM_VARIABLE_TO_CHANNEL[target.variable]] = val
            else:
                current_val = before_setpoints.get(target.variable)
                val = validate_target(spec, target, current_value=current_val)
                env_kwargs[_ENV_SETPOINT_TO_ARG[target.variable]] = val

        candidate_spectrum: SpectrumChannels | None = None
        if spectrum_updates:
            candidate_spectrum = _merge_spectrum(self._chamber.setpoints.spectrum, spectrum_updates)

        # 2. Reuse GrowthChamber's authoritative hard-limit and rolling 1-hour rate checks.
        if env_kwargs or candidate_spectrum is not None:
            check = self._chamber.validate_setpoints(
                **env_kwargs,
                spectrum=candidate_spectrum,
                now=now,
            )
            if not check.allowed:
                raise _violation_to_error(check.violations[0], targets[0].variable)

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
            self._last_irrigation_commanded_ml = float(ev["commanded_ml"])
            self._last_irrigation_delivered_ml = float(ev["delivered_ml"])
            irrig_delivered = self._last_irrigation_delivered_ml

        after_setpoints = self._current_setpoint_map()
        receipts: list[ApplyReceipt] = []
        for t in targets:
            if t.variable == "irrigation.volume_ml":
                applied_val = irrig_delivered
                var_warnings: tuple[str, ...] = ()
            else:
                applied_val = after_setpoints.get(t.variable)
                # Filter soft warnings relevant to this variable channel where possible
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
