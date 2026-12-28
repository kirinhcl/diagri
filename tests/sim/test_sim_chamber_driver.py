"""Shared ChamberDriver contract tests and SimulatedChamberDriver unit tests."""

from __future__ import annotations

import asyncio
import math

import pytest

from growbridge.archive.models import ActionState
from growbridge.control.ac5_driver import AC5ChamberDriver
from growbridge.control.driver import (
    ChamberDriver,
    DriverCapabilities,
    DriverReadback,
    DriverValidationError,
    SetpointTarget,
    is_driver_simulated,
)
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.chamber_model import (
    ChamberSafetyLimits,
    ChamberSetpoints,
    FaultEvent,
    FaultKind,
    GrowthChamber,
    SpectrumChannels,
)
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport

# --- Shared contract harness covering BOTH AC5ChamberDriver and SimulatedChamberDriver --------


@pytest.fixture(params=["ac5", "simulated"])
async def driver_case(request, settings):
    """Yield (driver, meta) for both real AC5 adapter and simulated full-chamber driver."""
    if request.param == "ac5":
        clock = FakeClock()
        sim = SimulatedTransport()
        bridge = Bridge(settings, lambda _: sim, clock=clock)
        bridge.request_timeout = 0.2
        bridge.readback_interval = 0.01
        await bridge.start()
        for _ in range(100):
            if bridge.identity:
                break
            await asyncio.sleep(0.01)
        driver = AC5ChamberDriver(bridge, clock=clock)
        meta = {
            "kind": "ac5",
            "expected_simulated": False,
            "writable_var": "actuator.light",
            "valid_value": 45.0,
            "readonly_var": "air.temperature",
            "disconnect": lambda: sim.drop(refuse_connect=True),
        }
        try:
            yield driver, meta
        finally:
            await bridge.stop()
    else:
        clock = FakeClock()
        driver = SimulatedChamberDriver(
            chamber_id="SIM-CONTRACT",
            clock=clock,
            seed=123,
            sensor_noise=False,
        )

        def _disconnect() -> None:
            driver.chamber.add_fault(
                FaultEvent(
                    fault_id="contract-disc",
                    kind=FaultKind.DISCONNECT_RECONNECT,
                    start_offset_s=0.0,
                    duration_s=3600.0,
                    target="link",
                )
            )

        meta = {
            "kind": "simulated",
            "expected_simulated": True,
            "writable_var": "air.temperature",
            "valid_value": 24.5,
            "readonly_var": "air.vpd",
            "disconnect": _disconnect,
        }
        yield driver, meta


async def test_shared_contract_protocol_and_immutable_is_simulated(driver_case) -> None:
    driver, meta = driver_case
    expected = meta["expected_simulated"]

    assert isinstance(driver, ChamberDriver)
    assert type(driver).is_simulated is expected
    assert driver.is_simulated is expected
    assert is_driver_simulated(driver) is expected
    assert is_driver_simulated(type(driver)) is expected

    caps = driver.capabilities()
    assert isinstance(caps, DriverCapabilities)
    assert caps.is_simulated is expected
    assert caps.simulated is expected

    # Anti-tampering: cannot flip via setattr, __class__, delattr, or instance __dict__ injection
    flipped = not expected
    with pytest.raises(AttributeError):
        driver.is_simulated = flipped  # type: ignore[misc]
    with pytest.raises(AttributeError):
        type(driver).is_simulated = flipped  # type: ignore[misc]
    with pytest.raises(AttributeError):
        del driver.is_simulated  # type: ignore[misc]
    with pytest.raises(AttributeError):
        driver.__class__ = (  # type: ignore[assignment]
            AC5ChamberDriver if expected else SimulatedChamberDriver
        )

    object.__setattr__(driver, "is_simulated", flipped)
    driver.__dict__["is_simulated"] = flipped
    assert driver.is_simulated is expected
    assert is_driver_simulated(driver) is expected
    assert driver.capabilities().is_simulated is expected


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, False, 10**400])
async def test_shared_contract_blocks_non_finite_values(driver_case, bad_value) -> None:
    driver, meta = driver_case
    var = meta["writable_var"]
    with pytest.raises(DriverValidationError) as exc:
        await driver.apply_setpoint(SetpointTarget(var, bad_value))
    assert exc.value.code == "non_finite_value"


async def test_shared_contract_blocks_unknown_readonly_and_hard_bounds(driver_case) -> None:
    driver, meta = driver_case
    caps = driver.capabilities()
    spec = caps.require_variable(meta["writable_var"])
    assert spec.hard_min is not None and spec.hard_max is not None

    with pytest.raises(DriverValidationError) as unknown_err:
        await driver.apply_setpoint(SetpointTarget("nonexistent.channel", 1.0))
    assert unknown_err.value.code == "unknown_variable"

    with pytest.raises(DriverValidationError) as ro_err:
        await driver.apply_setpoint(SetpointTarget(meta["readonly_var"], 1.0))
    assert ro_err.value.code == "read_only_variable"

    with pytest.raises(DriverValidationError) as low_err:
        await driver.apply_setpoint(SetpointTarget(spec.key, spec.hard_min - 1.0))
    assert low_err.value.code == "hard_min"

    with pytest.raises(DriverValidationError) as high_err:
        await driver.apply_setpoint(SetpointTarget(spec.key, spec.hard_max + 1.0))
    assert high_err.value.code == "hard_max"

    # Duplicate variable in batch refused
    with pytest.raises(DriverValidationError) as dup_err:
        await driver.apply_setpoints(
            (
                SetpointTarget(spec.key, meta["valid_value"]),
                SetpointTarget(spec.key, meta["valid_value"]),
            )
        )
    assert dup_err.value.code == "duplicate_variable"


async def test_shared_contract_apply_and_readback_consistency(driver_case) -> None:
    driver, meta = driver_case
    var = meta["writable_var"]
    val = meta["valid_value"]

    receipt = await driver.apply_setpoint(SetpointTarget(var, val, reason="contract test"))
    assert receipt.state is ActionState.CONFIRMED
    assert receipt.applied_value == pytest.approx(val)

    rb = await driver.read()
    assert isinstance(rb, DriverReadback)
    assert rb.connected is True
    assert rb.setpoints[var] == pytest.approx(val)


async def test_shared_contract_disconnect_behavior(driver_case) -> None:
    driver, meta = driver_case
    meta["disconnect"]()

    assert driver.connected() is False
    rb = await driver.read()
    assert rb.connected is False
    assert all(v is None for v in rb.values.values())

    failed = await driver.apply_setpoint(SetpointTarget(meta["writable_var"], meta["valid_value"]))
    assert failed.state is ActionState.FAILED
    assert failed.error_code is not None


# --- SimulatedChamberDriver specific tests ----------------------------------------------------


async def test_simulated_driver_exposes_full_environment_spectrum_and_substrate_specs() -> None:
    clock = FakeClock()
    driver = SimulatedChamberDriver(chamber_id="SIM-01", clock=clock, seed=42, sensor_noise=False)

    assert driver.is_simulated is True
    assert is_driver_simulated(driver) is True
    caps = driver.capabilities()
    keys = set(caps.variable_keys())

    expected_setpoints = {
        "air.temperature",
        "air.humidity",
        "air.co2",
        "light.ppfd",
        "light.spectrum.red",
        "light.spectrum.blue",
        "light.spectrum.far_red",
        "light.spectrum.white",
    }
    expected_actuators = {"irrigation.volume_ml"}
    expected_sensors = {
        "air.vpd",
        "irrigation.cumulative_ml",
        "substrate.moisture_vwc",
        "substrate.ec",
        "substrate.ph",
        "substrate.pot_weight",
    }
    assert expected_setpoints | expected_actuators | expected_sensors == keys
    assert {v.key for v in caps.setpoint_variables()} == expected_setpoints
    assert {v.key for v in caps.sensor_variables()} == expected_sensors

    lim = ChamberSafetyLimits()
    temp_spec = caps.require_variable("air.temperature")
    assert temp_spec.hard_min == lim.temperature.hard_min
    assert temp_spec.hard_max == lim.temperature.hard_max
    assert temp_spec.max_change_per_hour == lim.temperature.max_change_per_hour


async def test_simulated_driver_reuses_hard_bounds_rate_limits_and_soft_warnings() -> None:
    clock = FakeClock()
    driver = SimulatedChamberDriver(
        chamber_id="SIM-RATE",
        clock=clock,
        seed=7,
        initial_setpoints=ChamberSetpoints(
            temperature_c=22.0, humidity_rh=60.0, co2_ppm=800.0, ppfd_umol=300.0
        ),
        sensor_noise=False,
    )

    # Hard bounds enforced and counted on underlying chamber
    with pytest.raises(DriverValidationError) as exc:
        await driver.apply_setpoint(SetpointTarget("air.temperature", 46.0))
    assert exc.value.code == "hard_max"

    with pytest.raises(DriverValidationError) as exc_co2:
        await driver.apply_setpoint(SetpointTarget("air.co2", 150.0))
    assert exc_co2.value.code == "hard_min"
    assert driver.chamber.hard_boundary_attempts_blocked == 2

    # Rolling 1-hour rate limit: +3 °C ok, +3 °C 30 min later -> 6 °C/h > 5 °C/h -> blocked
    r1 = await driver.apply_setpoint(SetpointTarget("air.temperature", 25.0))
    assert r1.state is ActionState.CONFIRMED
    assert r1.previous_value == pytest.approx(22.0)
    assert r1.applied_value == pytest.approx(25.0)

    clock.advance(1800.0)
    with pytest.raises(DriverValidationError) as rate_err:
        await driver.apply_setpoint(SetpointTarget("air.temperature", 28.0))
    assert rate_err.value.code == "rate_limit_exceeded"
    assert driver.chamber.hard_boundary_attempts_blocked == 3
    # Setpoint remains unchanged after rejection
    assert (await driver.read()).setpoints["air.temperature"] == pytest.approx(25.0)

    # +2 °C allowed (total 5 °C/h)
    r2 = await driver.apply_setpoint(SetpointTarget("air.temperature", 27.0))
    assert r2.state is ActionState.CONFIRMED

    # After 31 more minutes (61 min after first change), initial +3 °C rolls off -> +3 °C ok
    clock.advance(1860.0)
    r3 = await driver.apply_setpoint(SetpointTarget("air.temperature", 30.0))
    assert r3.state is ActionState.CONFIRMED

    # Soft range warning surfaced on receipt (36 °C inside [-5, 45] hard, outside [15, 35] soft)
    soft_driver = SimulatedChamberDriver(
        chamber_id="SIM-SOFT",
        clock=clock,
        initial_setpoints=ChamberSetpoints(temperature_c=33.0),
        sensor_noise=False,
    )
    r_soft = await soft_driver.apply_setpoint(SetpointTarget("air.temperature", 36.0))
    assert r_soft.state is ActionState.CONFIRMED
    assert len(r_soft.warnings) == 1


async def test_simulated_driver_multi_channel_spectrum_and_physics_convergence() -> None:
    clock = FakeClock()
    driver = SimulatedChamberDriver(
        chamber_id="SIM-SPEC",
        clock=clock,
        seed=99,
        initial_setpoints=ChamberSetpoints(
            temperature_c=20.0, humidity_rh=55.0, co2_ppm=600.0, ppfd_umol=150.0
        ),
        sensor_noise=False,
    )

    # Single-channel spectrum update preserves exact read-back fraction and sums to 1.0
    r_red = await driver.apply_setpoint(SetpointTarget("light.spectrum.red", 0.60))
    assert r_red.state is ActionState.CONFIRMED
    assert r_red.applied_value == pytest.approx(0.60, abs=1e-6)
    rb = await driver.read()
    assert rb.setpoints["light.spectrum.red"] == pytest.approx(0.60, abs=1e-6)
    spec_sum = sum(
        rb.setpoints[f"light.spectrum.{ch}"] for ch in ("red", "blue", "far_red", "white")
    )
    assert spec_sum == pytest.approx(1.0, abs=1e-6)

    # Full 4-channel batch update + environmental setpoints atomically
    receipts = await driver.apply_setpoints(
        (
            SetpointTarget("air.temperature", 24.0),
            SetpointTarget("air.humidity", 63.0),
            SetpointTarget("air.co2", 950.0),
            SetpointTarget("light.ppfd", 320.0),
            SetpointTarget("light.spectrum.red", 0.50),
            SetpointTarget("light.spectrum.blue", 0.25),
            SetpointTarget("light.spectrum.far_red", 0.10),
            SetpointTarget("light.spectrum.white", 0.15),
        )
    )
    assert all(r.state is ActionState.CONFIRMED for r in receipts)

    # Advance 2 hours and step physics: observed values converge toward setpoints
    clock.advance(7200.0)
    driver.step()
    rb2 = await driver.read()
    assert abs((rb2.values["air.temperature"] or 0.0) - 24.0) < 0.4
    assert abs((rb2.values["air.humidity"] or 0.0) - 63.0) < 1.2
    assert abs((rb2.values["air.co2"] or 0.0) - 950.0) < 25.0
    assert abs((rb2.values["light.ppfd"] or 0.0) - 320.0) < 2.0
    assert rb2.values["light.spectrum.blue"] == pytest.approx(0.25, abs=1e-4)
    assert rb2.values["air.vpd"] is not None and rb2.values["air.vpd"] > 0.0

    # Invalid spectrum combinations refused without changing current spectrum
    with pytest.raises(DriverValidationError) as bad_partial:
        await driver.apply_setpoints(
            (
                SetpointTarget("light.spectrum.red", 0.70),
                SetpointTarget("light.spectrum.blue", 0.50),
            )
        )
    assert bad_partial.value.code == "invalid_spectrum"

    with pytest.raises(DriverValidationError) as zero_spec:
        await driver.apply_setpoints(
            (
                SetpointTarget("light.spectrum.red", 0.0),
                SetpointTarget("light.spectrum.blue", 0.0),
                SetpointTarget("light.spectrum.far_red", 0.0),
                SetpointTarget("light.spectrum.white", 0.0),
            )
        )
    assert zero_spec.value.code == "invalid_spectrum"


async def test_simulated_driver_irrigation_bounds_atomicity_and_no_shadow_desync() -> None:
    clock = FakeClock()
    chamber = GrowthChamber("SIM-IRRIG", clock=clock, seed=5, sensor_noise=False)
    # Pre-irrigate directly on GrowthChamber before wrapping to verify zero shadow-state desync
    chamber.irrigate(120.0)
    driver = SimulatedChamberDriver(chamber=chamber)

    initial_rb = await driver.read()
    assert initial_rb.setpoints["irrigation.volume_ml"] == pytest.approx(120.0)
    assert initial_rb.values["irrigation.volume_ml"] == pytest.approx(120.0)
    assert initial_rb.values["irrigation.cumulative_ml"] == pytest.approx(120.0)

    # Direct chamber irrigation after wrapping is reflected immediately in driver.read()
    chamber.irrigate(80.0)
    synced_rb = await driver.read()
    assert synced_rb.setpoints["irrigation.volume_ml"] == pytest.approx(80.0)
    assert synced_rb.values["irrigation.volume_ml"] == pytest.approx(80.0)
    assert synced_rb.values["irrigation.cumulative_ml"] == pytest.approx(200.0)

    # Single-dose cap (500 mL)
    with pytest.raises(DriverValidationError) as single_err:
        await driver.apply_setpoint(SetpointTarget("irrigation.volume_ml", 550.0))
    assert single_err.value.code == "hard_max"

    # Negative nutrient_ph must report hard_min (limit 0.0), >14 must report hard_max (limit 14.0)
    with pytest.raises(DriverValidationError) as low_ph:
        await driver.apply_setpoint(
            SetpointTarget("irrigation.volume_ml", 10.0, metadata={"nutrient_ph": -1.0})
        )
    assert low_ph.value.code == "hard_min"
    assert low_ph.value.limit == 0.0

    with pytest.raises(DriverValidationError) as high_ph:
        await driver.apply_setpoint(
            SetpointTarget("irrigation.volume_ml", 10.0, metadata={"nutrient_ph": 15.0})
        )
    assert high_ph.value.code == "hard_max"
    assert high_ph.value.limit == 14.0

    with pytest.raises(DriverValidationError) as nan_ec:
        await driver.apply_setpoint(
            SetpointTarget("irrigation.volume_ml", 10.0, metadata={"nutrient_ec_ms_cm": math.nan})
        )
    assert nan_ec.value.code == "non_finite_value"

    # Unrounded history ensures mixed batch (env setpoint + irrigation) stays 100% atomic near
    # the 1000 mL/h cutoff where rounded irrigation_events would under-count.
    clock2 = FakeClock()
    atomic_driver = SimulatedChamberDriver(
        chamber_id="SIM-ATOMIC",
        clock=clock2,
        seed=9,
        initial_setpoints=ChamberSetpoints(temperature_c=22.0),
        sensor_noise=False,
    )
    await atomic_driver.apply_setpoint(SetpointTarget("irrigation.volume_ml", 333.334))
    await atomic_driver.apply_setpoint(SetpointTarget("irrigation.volume_ml", 333.334))
    # Rounded events show 666.66 mL, unrounded history holds 666.668 mL.
    # Adding 333.336 mL makes unrounded total 1000.004 > 1000.0 (would be 999.996 if rounded).
    with pytest.raises(DriverValidationError) as atomic_err:
        await atomic_driver.apply_setpoints(
            (
                SetpointTarget("air.temperature", 24.0),
                SetpointTarget("irrigation.volume_ml", 333.336),
            )
        )
    assert atomic_err.value.code == "rate_limit_exceeded"
    # Environmental setpoint MUST NOT have been partially mutated!
    assert atomic_driver.chamber.setpoints.temperature_c == pytest.approx(22.0)


async def test_simulated_driver_capability_profile_disabled_variables_and_offline_probe() -> None:
    clock = FakeClock()
    chamber = GrowthChamber(
        "SIM-02",
        clock=clock,
        seed=11,
        faults=(
            FaultEvent(
                fault_id="f-offline-rh",
                kind=FaultKind.PROBE_OFFLINE,
                start_offset_s=0.0,
                duration_s=1800.0,
                target="humidity_rh",
            ),
        ),
        sensor_noise=False,
    )
    # Passing conflicting chamber construction kwargs alongside chamber= raises ValueError
    with pytest.raises(ValueError, match="clock"):
        SimulatedChamberDriver(chamber=chamber, clock=FakeClock())

    driver = SimulatedChamberDriver(
        chamber=chamber,
        profile_id="climate-no-co2",
        disabled_variables=("air.co2",),
    )

    caps = driver.capabilities()
    assert caps.profile_id == "climate-no-co2"
    assert caps.variable("air.co2") is None

    with pytest.raises(DriverValidationError) as exc:
        await driver.apply_setpoint(SetpointTarget("air.co2", 900.0))
    assert exc.value.code == "unknown_variable"

    rb = await driver.read()
    assert "air.co2" not in rb.values
    assert "air.co2" not in rb.setpoints
    assert rb.values["air.humidity"] is None
    assert rb.quality["air.humidity"] == "invalid"
    assert "air.humidity" in rb.offline_variables
    assert "air.vpd" in rb.offline_variables

    # Wraps an existing GrowthChamber directly without altering its spectrum helper
    assert driver.chamber.setpoints.spectrum == SpectrumChannels().normalized()
