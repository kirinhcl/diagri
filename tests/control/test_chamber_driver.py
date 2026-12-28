"""Tests for ChamberDriver core contract, anti-tamper is_simulated guard, and AC5ChamberDriver."""

from __future__ import annotations

import asyncio
import math
from typing import ClassVar

import pytest

from growbridge.archive.models import LEVEL_RANGES, ActionState, Channel
from growbridge.control.ac5_driver import (
    AC5_CHANNEL_TO_VARIABLE,
    AC5_SENSOR_TO_VARIABLE,
    AC5_VARIABLE_TO_CHANNEL,
    AC5ChamberDriver,
    channel_to_variable,
    variable_to_channel,
)
from growbridge.control.device import DeviceIO
from growbridge.control.driver import (
    ApplyReceipt,
    BaseChamberDriver,
    ChamberDriver,
    DriverCapabilities,
    DriverReadback,
    DriverValidationError,
    RollingRateTracker,
    SetpointTarget,
    VariableSpec,
    is_driver_simulated,
    is_finite_number,
    validate_target,
)
from growbridge.service import Bridge
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport


async def _make_ac5(
    settings,
    *,
    clock: FakeClock | None = None,
    pass_clock: bool = True,
    rate_limits: dict[str, float] | None = None,
):
    sim = SimulatedTransport()
    clk = clock if clock is not None else FakeClock()
    bridge = Bridge(settings, lambda _: sim, clock=clk)
    bridge.request_timeout = 0.2
    bridge.readback_interval = 0.01
    await bridge.start()
    for _ in range(100):
        if bridge.identity:
            break
        await asyncio.sleep(0.01)
    driver = AC5ChamberDriver(
        bridge,
        clock=clk if pass_clock else None,
        rate_limits=rate_limits,
    )
    return driver, bridge, sim, clk


# --- VariableSpec, SetpointTarget, validate_target, RollingRateTracker -------------------------


def test_variable_spec_validation_and_aliases() -> None:
    sp = VariableSpec(
        key="air.temperature",
        unit="°C",
        kind="setpoint",
        hard_min=-5.0,
        hard_max=45.0,
        max_step=5.0,
        max_change_per_hour=5.0,
        catalog_key="air_temperature",
    )
    assert sp.name == "air.temperature"
    assert sp.supports_setpoint is True
    assert sp.writable is True
    assert sp.max_rate_per_hour == 5.0

    # Infer kind from supports_setpoint=True when kind omitted
    inferred = VariableSpec(
        key="air.co2",
        unit="ppm",
        hard_min=200.0,
        hard_max=2000.0,
        supports_setpoint=True,
    )
    assert inferred.kind == "setpoint"
    assert inferred.supports_setpoint is True

    # Non-bool supports_setpoint rejected strictly
    for bad_flag in ("false", 1, 0):
        with pytest.raises(ValueError):
            VariableSpec(
                key="air.co2",
                unit="ppm",
                hard_min=200.0,
                hard_max=2000.0,
                supports_setpoint=bad_flag,  # type: ignore[arg-type]
            )

    # Sensors cannot support setpoints
    with pytest.raises(ValueError):
        VariableSpec(key="air.vpd", unit="kPa", kind="sensor", supports_setpoint=True)

    # Writable variables must declare both hard_min and hard_max
    with pytest.raises(ValueError):
        VariableSpec(key="air.temperature", unit="°C", kind="setpoint", hard_min=-5.0)
    with pytest.raises(ValueError):
        VariableSpec(key="actuator.light", unit="%", kind="actuator", hard_max=100.0)

    # Reversed bounds, non-positive steps, or non-finite/oversized bounds rejected
    with pytest.raises(ValueError):
        VariableSpec(key="x", unit="u", kind="setpoint", hard_min=10.0, hard_max=5.0)
    with pytest.raises(ValueError):
        VariableSpec(
            key="x",
            unit="u",
            kind="setpoint",
            hard_min=0.0,
            hard_max=10.0,
            max_change_per_hour=0.0,
        )
    for bad in (math.nan, math.inf, -math.inf, True, 10**400):
        with pytest.raises(ValueError):
            VariableSpec(key="x", unit="u", kind="setpoint", hard_min=bad, hard_max=10.0)


@pytest.mark.parametrize(
    "bad_value", [math.nan, math.inf, -math.inf, True, False, "22.0", None, 10**400, -(10**400)]
)
def test_setpoint_target_and_validate_target_reject_non_finite_and_oversized_int(
    bad_value,
) -> None:
    assert is_finite_number(bad_value) is False
    spec = VariableSpec(
        key="air.temperature",
        unit="°C",
        kind="setpoint",
        hard_min=-5.0,
        hard_max=45.0,
        max_change_per_hour=5.0,
    )
    with pytest.raises(DriverValidationError) as exc_target:
        SetpointTarget("air.temperature", bad_value)
    assert exc_target.value.code == "non_finite_value"

    with pytest.raises(DriverValidationError) as exc_val:
        validate_target(spec, bad_value, current_value=22.0)
    assert exc_val.value.code == "non_finite_value"


def test_validate_target_fail_closed_on_bad_current_value_and_rolling_delta() -> None:
    rate_spec = VariableSpec(
        key="air.temperature",
        unit="°C",
        kind="setpoint",
        hard_min=-5.0,
        hard_max=45.0,
        max_step=3.0,
        max_change_per_hour=5.0,
    )
    plain_spec = VariableSpec(
        key="actuator.light",
        unit="%",
        kind="actuator",
        hard_min=0.0,
        hard_max=100.0,
        step=1.0,
    )

    # Non-finite current_value MUST fail closed (never silently skip max_step/rate checks)
    for bad_cur in (math.nan, math.inf, -math.inf, True, 10**400):
        with pytest.raises(DriverValidationError) as exc:
            validate_target(rate_spec, 22.0, current_value=bad_cur)
        assert exc.value.code == "non_finite_value"

    # Missing current_value when max_step or max_change_per_hour is set MUST fail closed
    with pytest.raises(DriverValidationError) as missing_err:
        validate_target(rate_spec, 22.0, current_value=None)
    assert missing_err.value.code == "unknown_current_state"

    # Negative or non-finite rolling_hour_delta MUST fail even when current_value is None
    with pytest.raises(DriverValidationError) as neg_err:
        validate_target(plain_spec, 50.0, current_value=None, rolling_hour_delta=-1.0)
    assert neg_err.value.code == "invalid_rolling_delta"

    for bad_roll in (math.nan, math.inf, -math.inf, True, 10**400):
        with pytest.raises(DriverValidationError) as roll_err:
            validate_target(plain_spec, 50.0, current_value=None, rolling_hour_delta=bad_roll)
        assert roll_err.value.code == "non_finite_value"


def test_driver_readback_and_apply_receipt_reject_non_finite_fields() -> None:
    for bad in (math.nan, math.inf, True, 10**400):
        with pytest.raises(ValueError):
            DriverReadback(
                driver_id="d1", at=bad, mono=1.0, connected=True, values={}, setpoints={}
            )
        with pytest.raises(ValueError):
            DriverReadback(
                driver_id="d1", at=1.0, mono=bad, connected=True, values={}, setpoints={}
            )
        with pytest.raises(ValueError):
            ApplyReceipt(
                variable="x",
                requested_value=bad,
                applied_value=1.0,
                previous_value=0.0,
                state=ActionState.CONFIRMED,
                at=1.0,
            )
        with pytest.raises(ValueError):
            ApplyReceipt(
                variable="x",
                requested_value=1.0,
                applied_value=bad,
                previous_value=0.0,
                state=ActionState.CONFIRMED,
                at=1.0,
            )
        with pytest.raises(ValueError):
            ApplyReceipt(
                variable="x",
                requested_value=1.0,
                applied_value=1.0,
                previous_value=bad,
                state=ActionState.CONFIRMED,
                at=1.0,
            )
        with pytest.raises(ValueError):
            ApplyReceipt(
                variable="x",
                requested_value=1.0,
                applied_value=1.0,
                previous_value=0.0,
                state=ActionState.CONFIRMED,
                at=bad,
            )


def test_validate_target_hard_bounds_step_and_rolling_rate_limit() -> None:
    spec = VariableSpec(
        key="air.temperature",
        unit="°C",
        kind="setpoint",
        hard_min=-5.0,
        hard_max=45.0,
        step=0.5,
        max_step=3.0,
        max_change_per_hour=5.0,
    )
    assert (
        validate_target(spec, SetpointTarget("air.temperature", 24.5), current_value=22.0) == 24.5
    )

    # Hard min / max
    with pytest.raises(DriverValidationError) as low:
        validate_target(spec, -5.5, current_value=0.0)
    assert low.value.code == "hard_min"

    with pytest.raises(DriverValidationError) as high:
        validate_target(spec, 45.5, current_value=44.0)
    assert high.value.code == "hard_max"

    # Step granularity
    with pytest.raises(DriverValidationError) as bad_step:
        validate_target(spec, 22.25, current_value=22.0)
    assert bad_step.value.code == "step_mismatch"

    # Single-step cap
    with pytest.raises(DriverValidationError) as big_step:
        validate_target(spec, 25.5, current_value=22.0)
    assert big_step.value.code == "max_step_exceeded"

    # Multi-step splitting cannot bypass hourly rate limit (PR #246 §7)
    tracker = RollingRateTracker(window_seconds=3600.0)
    t0 = 1000.0
    # Step 1: 22 -> 24 (+2)
    validate_target(
        spec, 24.0, current_value=22.0, rolling_hour_delta=tracker.rolling_delta(spec.key, t0)
    )
    tracker.record(spec.key, 2.0, t0)
    # Step 2 at t0+600: 24 -> 26 (+2, total 4)
    validate_target(
        spec, 26.0, current_value=24.0, rolling_hour_delta=tracker.rolling_delta(spec.key, t0 + 600)
    )
    tracker.record(spec.key, 2.0, t0 + 600)
    # Step 3 at t0+1200: 26 -> 28 (+2, total 6 > 5) -> blocked!
    with pytest.raises(DriverValidationError) as rate_err:
        validate_target(
            spec,
            28.0,
            current_value=26.0,
            rolling_hour_delta=tracker.rolling_delta(spec.key, t0 + 1200),
        )
    assert rate_err.value.code == "rate_limit_exceeded"

    # After step 1 rolls out (>3600s after t0), remaining rolling delta is 2.0, so +2.0 is allowed
    validate_target(
        spec,
        28.0,
        current_value=26.0,
        rolling_hour_delta=tracker.rolling_delta(spec.key, t0 + 3601),
    )


def test_read_only_sensor_variable_rejected_by_validate_target() -> None:
    sensor = VariableSpec(key="air.vpd", unit="kPa", kind="sensor", hard_min=0.0)
    with pytest.raises(DriverValidationError) as exc:
        validate_target(sensor, 1.0)
    assert exc.value.code == "read_only_variable"


# --- Class-level immutable is_simulated anti-tampering tests ----------------------------------


async def test_is_simulated_immutable_and_anti_tamper_on_ac5(settings, monkeypatch) -> None:
    monkeypatch.setenv("DIAGRI_SIMULATED", "1")
    monkeypatch.setenv("GROWBRIDGE_SIMULATED", "true")
    monkeypatch.setenv("IS_SIMULATED", "true")

    driver, bridge, _sim, _clk = await _make_ac5(settings)
    try:
        assert BaseChamberDriver.is_simulated is False
        assert AC5ChamberDriver.is_simulated is False
        assert driver.is_simulated is False
        assert is_driver_simulated(AC5ChamberDriver) is False
        assert is_driver_simulated(driver) is False
        assert driver.capabilities().is_simulated is False
        assert driver.capabilities().simulated is False

        # Runtime instance/class mutation, __class__ reassignment, and deletion are blocked
        with pytest.raises(AttributeError):
            driver.is_simulated = True  # type: ignore[misc]
        with pytest.raises(AttributeError):
            driver.__class__ = SimulatedChamberDriver  # type: ignore[assignment]
        with pytest.raises(AttributeError):
            AC5ChamberDriver.is_simulated = True  # type: ignore[misc]
        with pytest.raises(AttributeError):
            del driver.is_simulated  # type: ignore[misc]
        with pytest.raises(AttributeError):
            del driver.__class__  # type: ignore[misc]
        with pytest.raises(AttributeError):
            del AC5ChamberDriver.is_simulated  # type: ignore[misc]

        # Direct instance __dict__ injection cannot fool attribute, helper, or capabilities
        object.__setattr__(driver, "is_simulated", True)
        driver.__dict__["is_simulated"] = True
        assert driver.is_simulated is False
        assert is_driver_simulated(driver) is False
        assert driver.capabilities().is_simulated is False

        # Low-level object.__setattr__ __class__ hijack fails closed via birth-time registry!
        try:
            object.__setattr__(driver, "__class__", SimulatedChamberDriver)
            assert is_driver_simulated(driver) is False
            assert driver.is_simulated is False
        finally:
            object.__setattr__(driver, "__class__", AC5ChamberDriver)

        # Low-level metaclass bypass via type.__setattr__ fails closed on class AND instance!
        try:
            type.__setattr__(AC5ChamberDriver, "is_simulated", True)
            assert AC5ChamberDriver.is_simulated is False
            assert is_driver_simulated(AC5ChamberDriver) is False
            assert is_driver_simulated(driver) is False
            assert driver.is_simulated is False
        finally:
            type.__setattr__(AC5ChamberDriver, "is_simulated", False)
    finally:
        await bridge.stop()


def test_subclassing_and_duck_typing_cannot_spoof_is_simulated() -> None:
    # Cannot subclass AC5ChamberDriver to flip is_simulated=True
    with pytest.raises(TypeError):

        class SpoofedAC5(AC5ChamberDriver):
            is_simulated: ClassVar[bool] = True

    # ANY non-simulated BaseChamberDriver subclass is sealed by default (no opt-in needed)
    class CustomRealDriver(BaseChamberDriver):
        pass

    assert CustomRealDriver.is_simulated is False
    with pytest.raises(TypeError):

        class SpoofedCustomReal(CustomRealDriver):
            is_simulated: ClassVar[bool] = True

    # Multiple inheritance combining SimulatedChamberDriver with AC5ChamberDriver is rejected
    with pytest.raises(TypeError):

        class HybridSpoof(SimulatedChamberDriver, AC5ChamberDriver):
            pass

    # Non-bool or property declaration on BaseChamberDriver subclass is rejected at class creation
    with pytest.raises(TypeError):

        class PropertySpoof(BaseChamberDriver):
            @property
            def is_simulated(self) -> bool:  # type: ignore[override]
                return True

    with pytest.raises(TypeError):

        class IntSpoof(BaseChamberDriver):
            is_simulated: ClassVar[bool] = 1  # type: ignore[assignment]

    # Unregistered duck-typed classes (even with literal is_simulated=True) fail closed to False
    class FakeDuck:
        is_simulated: ClassVar[bool] = True

    class ThirdPartyReal:
        is_simulated: ClassVar[bool] = False

    ThirdPartyReal.is_simulated = True  # type: ignore[misc]

    class DuckPropertyDriver:
        @property
        def is_simulated(self) -> bool:
            return True

    class DuckInstanceDriver:
        def __init__(self) -> None:
            self.is_simulated = True

    # Bypassing BaseChamberDriver.__new__ via object.__new__ also fails closed to False
    unborn_sim = object.__new__(SimulatedChamberDriver)

    assert is_driver_simulated(FakeDuck) is False
    assert is_driver_simulated(FakeDuck()) is False
    assert is_driver_simulated(ThirdPartyReal) is False
    assert is_driver_simulated(ThirdPartyReal()) is False
    assert is_driver_simulated(DuckPropertyDriver()) is False
    assert is_driver_simulated(DuckInstanceDriver()) is False
    assert is_driver_simulated(unborn_sim) is False
    assert unborn_sim.is_simulated is False
    assert is_driver_simulated(object()) is False


# --- AC5ChamberDriver adapter, byte-for-byte equivalence & preserved semantics ----------------


async def test_ac5_driver_protocol_capabilities_and_channel_mapping(settings) -> None:
    driver, bridge, _sim, _clk = await _make_ac5(settings)
    try:
        assert isinstance(driver, ChamberDriver)
        caps = driver.capabilities()
        assert isinstance(caps, DriverCapabilities)
        assert caps.is_simulated is False
        assert caps.legacy_capabilities == driver.device_io.capabilities()

        for ch in Channel:
            var_key = channel_to_variable(ch)
            assert AC5_VARIABLE_TO_CHANNEL[var_key] is ch
            assert variable_to_channel(var_key) is ch
            spec = caps.require_variable(var_key)
            low, high = LEVEL_RANGES[ch]
            assert spec.kind == "actuator"
            assert spec.supports_setpoint is False
            assert spec.writable is True
            assert spec.hard_min == float(low)
            assert spec.hard_max == float(high)
            assert spec.step == 1.0

        for sensor_key in AC5_SENSOR_TO_VARIABLE.values():
            spec = caps.require_variable(sensor_key)
            assert spec.kind == "sensor"
            assert spec.writable is False
    finally:
        await bridge.stop()


async def test_ac5_driver_inherits_bridge_clock_by_default(settings) -> None:
    """When no explicit clock is passed, AC5ChamberDriver must share bridge.clock."""
    clk = FakeClock(now=1_900_000_000.0)
    driver, bridge, sim, _ = await _make_ac5(
        settings,
        clock=clk,
        pass_clock=False,
        rate_limits={"actuator.light": 30.0},
    )
    try:
        r1 = await driver.apply_setpoint(SetpointTarget("actuator.light", 50.0))
        assert r1.state is ActionState.CONFIRMED
        assert r1.at == pytest.approx(clk.now())

        # Rolling rate window follows bridge.clock (FakeClock), not SystemClock
        with pytest.raises(DriverValidationError) as blocked:
            await driver.apply_setpoint(SetpointTarget("actuator.light", 60.0))
        assert blocked.value.code == "rate_limit_exceeded"

        clk.advance(3601.0)
        r2 = await driver.apply_setpoint(SetpointTarget("actuator.light", 60.0))
        assert r2.state is ActionState.CONFIRMED
        assert r2.at == pytest.approx(clk.now())

        # Disconnected read() also uses bridge.clock
        sim.drop(refuse_connect=True)
        rb = await driver.read()
        assert rb.connected is False
        assert rb.at == pytest.approx(clk.now())
        assert rb.mono == pytest.approx(clk.monotonic())
    finally:
        await bridge.stop()


async def test_ac5_driver_commands_are_byte_for_byte_identical_to_device_io(settings) -> None:
    """PR #246 §6: AC5ChamberDriver must emit the exact same BLE setConfigField payloads."""
    driver, bridge_a, sim_a, _clk_a = await _make_ac5(settings)
    sim_b = SimulatedTransport()
    bridge_b = Bridge(settings, lambda _: sim_b, clock=FakeClock())
    bridge_b.request_timeout = 0.2
    bridge_b.readback_interval = 0.01
    await bridge_b.start()
    for _ in range(100):
        if bridge_b.identity:
            break
        await asyncio.sleep(0.01)
    device_io = DeviceIO(bridge_b)
    try:
        for ch, level in (
            (Channel.LIGHT, 65),
            (Channel.EXHAUST, 40),
            (Channel.FAN, 7),
            (Channel.PUMP, 0),
        ):
            start_a = len(sim_a.commands)
            start_b = len(sim_b.commands)
            receipt = await driver.apply_setpoint(
                SetpointTarget(AC5_CHANNEL_TO_VARIABLE[ch], float(level))
            )
            outcome = await device_io.write(ch, level)
            assert receipt.state is ActionState.CONFIRMED
            assert outcome.state is ActionState.CONFIRMED

            writes_a = [
                c["params"] for c in sim_a.commands[start_a:] if c["method"] == "setConfigField"
            ]
            writes_b = [
                c["params"] for c in sim_b.commands[start_b:] if c["method"] == "setConfigField"
            ]
            assert writes_a == writes_b
            assert len(writes_a) == 1
    finally:
        await bridge_a.stop()
        await bridge_b.stop()


async def test_ac5_driver_readback_consistency_and_switched_light(settings) -> None:
    switched = settings.model_copy(update={"switch_light_outlet": True})
    driver, bridge, sim, _clk = await _make_ac5(switched)
    try:
        sim.external_change("outlet", "O1", mOnOff=0)
        sim.set_sensor("temp", 23.4)
        sim.set_sensor("humi", 61.5)
        sim.set_sensor("co2", 720)

        # Turn light on: dims first, then powers outlet O1
        start = len(sim.commands)
        receipt = await driver.apply_setpoint(SetpointTarget("actuator.light", 55.0))
        assert receipt.state is ActionState.CONFIRMED
        assert receipt.applied_value == 55.0
        paths = [
            c["params"]["keyPath"] for c in sim.commands[start:] if c["method"] == "setConfigField"
        ]
        assert paths == [["device", "light"], ["outlet", "O1"]]

        readback = await driver.read()
        assert isinstance(readback, DriverReadback)
        assert readback.connected is True
        assert readback.values["actuator.light"] == 55.0
        assert readback.setpoints["actuator.light"] == 55.0
        assert readback.modes["actuator.light"] == 0
        assert readback.values["air.temperature"] == pytest.approx(23.4)
        assert readback.values["air.humidity"] == pytest.approx(61.5)
        assert readback.values["air.co2"] == pytest.approx(720.0)
        assert readback.quality["air.temperature"] == "ok"
        assert "light.ppfd" in readback.offline_variables

        # Turn light off: cuts outlet power first, then dims
        start_off = len(sim.commands)
        receipt_off = await driver.apply_setpoint(SetpointTarget("actuator.light", 0.0))
        assert receipt_off.state is ActionState.CONFIRMED
        paths_off = [
            c["params"]["keyPath"]
            for c in sim.commands[start_off:]
            if c["method"] == "setConfigField"
        ]
        assert paths_off == [["outlet", "O1"], ["device", "light"]]
    finally:
        await bridge.stop()


async def test_ac5_driver_validation_pump_safety_min_running_and_rate_limits(settings) -> None:
    min_settings = settings.model_copy(update={"exhaust_min_level": 25})
    driver, bridge, sim, clk = await _make_ac5(
        min_settings,
        rate_limits={"actuator.light": 40.0},
    )
    try:
        # Pump cannot be rate-limited (pump-off must never be throttled)
        with pytest.raises(ValueError, match="actuator.pump"):
            AC5ChamberDriver(bridge, rate_limits={"actuator.pump": 1.0})

        # Pump ON via setpoint is forbidden; pump OFF is allowed
        with pytest.raises(DriverValidationError) as pump_err:
            await driver.apply_setpoint(SetpointTarget("actuator.pump", 1.0))
        assert pump_err.value.code == "pump_on_forbidden"

        # Exhaust below minimum running level refused; 0 (off) and >= 25 allowed
        with pytest.raises(DriverValidationError) as min_err:
            await driver.apply_setpoint(SetpointTarget("actuator.exhaust", 10.0))
        assert min_err.value.code == "below_min_running_level"
        assert (await driver.apply_setpoint(SetpointTarget("actuator.exhaust", 0.0))).state is (
            ActionState.CONFIRMED
        )
        assert (await driver.apply_setpoint(SetpointTarget("actuator.exhaust", 30.0))).state is (
            ActionState.CONFIRMED
        )

        # Non-integer step refused
        with pytest.raises(DriverValidationError) as step_err:
            await driver.apply_setpoint(SetpointTarget("actuator.fan", 2.5))
        assert step_err.value.code == "step_mismatch"

        # Optional hourly rate limit blocks split-step bypass on AC5 actuator
        # Initial light is 20: +20 -> 40 ok, +20 -> 60 ok (40 total), +10 -> 70 blocked (50 > 40)
        await driver.apply_setpoint(SetpointTarget("actuator.light", 40.0))
        await driver.apply_setpoint(SetpointTarget("actuator.light", 60.0))
        with pytest.raises(DriverValidationError) as rate_err:
            await driver.apply_setpoint(SetpointTarget("actuator.light", 70.0))
        assert rate_err.value.code == "rate_limit_exceeded"

        clk.advance(3601.0)
        assert (await driver.apply_setpoint(SetpointTarget("actuator.light", 70.0))).state is (
            ActionState.CONFIRMED
        )

        # Batch pre-validation prevents partial writes if a later target is invalid
        writes_before = len([c for c in sim.commands if c["method"] == "setConfigField"])
        with pytest.raises(DriverValidationError):
            await driver.apply_setpoints(
                (
                    SetpointTarget("actuator.fan", 4.0),
                    SetpointTarget("actuator.pump", 1.0),
                )
            )
        writes_after = len([c for c in sim.commands if c["method"] == "setConfigField"])
        assert writes_after == writes_before
    finally:
        await bridge.stop()


async def test_ac5_driver_rate_limit_fails_closed_when_cache_missing_or_stale(settings) -> None:
    """Rate-limited AC5 writes must fail closed when no fresh status reading backs bridge.data."""
    driver, bridge, sim, _clk = await _make_ac5(
        settings,
        rate_limits={"actuator.light": 20.0},
    )
    try:
        writes_before = len([c for c in sim.commands if c["method"] == "setConfigField"])

        # Case 1: reconnect cleared received_monotonic while stale bridge.data remains
        saved_mono = bridge.received_monotonic
        bridge.received_monotonic = 0.0
        with pytest.raises(DriverValidationError) as stale_err:
            await driver.apply_setpoint(SetpointTarget("actuator.light", 90.0))
        assert stale_err.value.code == "unknown_current_state"
        bridge.received_monotonic = saved_mono

        # Case 2: fresh telemetry arrived but channel block is missing from bridge.data
        saved_data = dict(bridge.data)
        bridge.data = {k: v for k, v in saved_data.items() if k != "light"}
        with pytest.raises(DriverValidationError) as missing_err:
            await driver.apply_setpoint(SetpointTarget("actuator.light", 90.0))
        assert missing_err.value.code == "unknown_current_state"
        bridge.data = saved_data

        writes_after = len([c for c in sim.commands if c["method"] == "setConfigField"])
        assert writes_after == writes_before
    finally:
        await bridge.stop()


async def test_ac5_driver_preserves_snapshot_restore_and_safe_pump_off(settings) -> None:
    switched = settings.model_copy(update={"switch_light_outlet": True})
    driver, bridge, sim, _clk = await _make_ac5(switched)
    try:
        # Snapshot & restore non-manual light with switched power outlet
        sim.external_change("device", "light", modeType=2)
        sim.external_change("outlet", "O1", mOnOff=0)
        snap = await driver.snapshot_channel(Channel.LIGHT)
        assert snap.power_block == sim.config["outlet"]["O1"]
        assert snap.mode == 2

        await driver.apply_setpoint(SetpointTarget("actuator.light", 80.0))
        assert sim.config["device"]["light"]["modeType"] == 0
        assert sim.config["outlet"]["O1"]["mOnOff"] == 1

        # Tampered snapshot is refused
        forged = snap.model_copy(update={"block": {**snap.block, "mLevel": 99}})
        with pytest.raises(DriverValidationError) as tamper:
            await driver.restore_channel(forged)
        assert tamper.value.code == "snapshot_tampered"

        restored = await driver.restore_channel(snap)
        assert restored.state is ActionState.CONFIRMED
        assert sim.config["device"]["light"] == snap.block
        assert sim.config["outlet"]["O1"] == snap.power_block

        # Safe pump-off switches O4 off and confirms
        sim.external_change("outlet", "O4", mOnOff=1, modeType=1)
        pump_off_outcome = await driver.safe_pump_off()
        assert pump_off_outcome.state is ActionState.CONFIRMED
        assert sim.config["outlet"]["O4"]["mOnOff"] == 0
        assert sim.config["outlet"]["O4"]["modeType"] == 0
    finally:
        await bridge.stop()


async def test_ac5_driver_handles_rejection_unknown_and_disconnect_receipts(settings) -> None:
    driver, bridge, sim, clk = await _make_ac5(
        settings,
        rate_limits={"actuator.fan": 5.0},
    )
    try:
        # Device rejected -> changed nothing -> applied_value equals previous_value
        sim.reject_keys = {"fan"}
        rejected = await driver.apply_setpoint(SetpointTarget("actuator.fan", 3.0))
        assert rejected.state is ActionState.FAILED
        assert rejected.error_code == "device_rejected"
        assert rejected.applied_value == rejected.previous_value == 1.0
        sim.reject_keys.clear()

        # Ignored write (readback mismatch) -> uncertain state -> applied_value is None
        sim.ignore_writes = True
        mismatch = await driver.apply_setpoint(SetpointTarget("actuator.fan", 3.0))
        assert mismatch.state is ActionState.FAILED
        assert mismatch.error_code == "readback_level"
        assert mismatch.applied_value is None
        sim.ignore_writes = False

        # Lost reply -> ActionState.UNKNOWN -> applied_value MUST be None (not stale cached level)
        sim.lose_replies = True
        unknown = await driver.apply_setpoint(SetpointTarget("actuator.fan", 3.0))
        assert unknown.state is ActionState.UNKNOWN
        assert unknown.applied_value is None
        sim.lose_replies = False

        # Confirm post-write monotonic timestamp is used when recording rate deltas
        original_write = driver.device_io.write

        async def slow_write(channel: Channel, level: int):
            clk.advance(100.0)
            return await original_write(channel, level)

        driver.device_io.write = slow_write  # type: ignore[method-assign]
        t_before = clk.monotonic()
        confirmed = await driver.apply_setpoint(SetpointTarget("actuator.fan", 5.0))
        assert confirmed.state is ActionState.CONFIRMED
        # 3550s after t_before is only 3450s after confirmation, so delta still in 3600s window
        assert driver._rate_tracker.rolling_delta("actuator.fan", t_before + 3550.0) > 0.0
        driver.device_io.write = original_write  # type: ignore[method-assign]

        # Disconnect cleanly reported in read() and apply_setpoint()
        sim.drop(refuse_connect=True)
        rb = await driver.read()
        assert rb.connected is False
        assert all(v is None for v in rb.values.values())
    finally:
        await bridge.stop()
