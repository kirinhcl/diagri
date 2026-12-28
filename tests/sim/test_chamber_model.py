"""Unit tests for full-capability GrowthChamber physics, safety limits, faults, and crop model."""

from __future__ import annotations

import pytest

from growbridge.sim.chamber_model import (
    ChamberDisconnectedError,
    ChamberSafetyLimits,
    ChamberSetpoints,
    FaultEvent,
    FaultKind,
    GrowthChamber,
    SafetyBoundaryError,
    SpectrumChannels,
    SubstrateState,
    compute_vpd_kpa,
)
from growbridge.sim.clock import FakeClock


def test_vpd_formula_matches_standard_psychrometrics() -> None:
    # At 22 °C, e_s ≈ 2.643 kPa; at 60% RH, VPD ≈ 1.057 kPa
    vpd = compute_vpd_kpa(22.0, 60.0)
    assert 1.04 < vpd < 1.08
    assert compute_vpd_kpa(22.0, 100.0) == pytest.approx(0.0, abs=1e-9)
    assert compute_vpd_kpa(30.0, 50.0) > compute_vpd_kpa(20.0, 50.0)


def test_spectrum_channels_validation_and_ratios() -> None:
    with pytest.raises(ValueError):
        SpectrumChannels(red=-0.1, blue=0.5, far_red=0.1, white=0.5)
    with pytest.raises(ValueError):
        SpectrumChannels(red=0.0, blue=0.0, far_red=0.0, white=0.0)

    high_fr = SpectrumChannels(red=0.40, blue=0.15, far_red=0.25, white=0.20)
    balanced = SpectrumChannels(red=0.45, blue=0.20, far_red=0.05, white=0.30)
    assert high_fr.red_to_far_red_ratio < balanced.red_to_far_red_ratio
    per_ch = balanced.channel_ppfd(400.0)
    assert sum(per_ch.values()) == pytest.approx(400.0)


def test_chamber_environment_dynamic_response_and_irrigation_mass_balance() -> None:
    clock = FakeClock()
    chamber = GrowthChamber(
        "CH-01",
        clock=clock,
        seed=42,
        initial_setpoints=ChamberSetpoints(
            temperature_c=20.0, humidity_rh=55.0, co2_ppm=600.0, ppfd_umol=100.0
        ),
        sensor_noise=False,
    )

    # Apply valid rate-compliant step changes
    check = chamber.apply_setpoints(
        temperature_c=24.0, humidity_rh=64.0, co2_ppm=1000.0, ppfd_umol=280.0
    )
    assert check.allowed
    assert check.soft_warnings == ()

    # Step 2 hours forward: actual values should converge close to new setpoints
    clock.advance(7200.0)
    chamber.step()
    assert abs(chamber.actual_temperature_c - 24.0) < 0.4
    assert abs(chamber.actual_humidity_rh - 64.0) < 1.2
    assert abs(chamber.actual_co2_ppm - 1000.0) < 25.0
    assert abs(chamber.actual_ppfd_umol - 280.0) < 2.0

    # Evapotranspiration dries substrate; irrigation replenishes moisture and pot weight
    vwc_before = chamber.substrate.moisture_vwc_pct
    weight_before = chamber.substrate.pot_weight_g
    ev = chamber.irrigate(150.0, nutrient_ec_ms_cm=1.8, nutrient_ph=5.9)
    assert ev["delivered_ml"] == pytest.approx(150.0)
    assert chamber.substrate.moisture_vwc_pct > vwc_before
    assert chamber.substrate.pot_weight_g == pytest.approx(weight_before + 150.0, abs=1.0)

    # Excess irrigation beyond saturation produces drainage
    ev_drain = chamber.irrigate(500.0)
    assert ev_drain["drainage_ml"] > 0.0
    assert chamber.substrate.moisture_vwc_pct <= chamber.substrate.saturation_vwc_pct + 1e-6


def test_hard_safety_limits_and_rolling_hourly_rate_limits() -> None:
    clock = FakeClock()
    chamber = GrowthChamber("CH-01", clock=clock, seed=7, sensor_noise=False)

    # Absolute hard bounds rejected
    with pytest.raises(SafetyBoundaryError) as exc_temp:
        chamber.apply_setpoints(temperature_c=46.0)
    assert any(v.kind == "hard_max" for v in exc_temp.value.violations)

    with pytest.raises(SafetyBoundaryError):
        chamber.apply_setpoints(temperature_c=-6.0)
    with pytest.raises(SafetyBoundaryError):
        chamber.apply_setpoints(humidity_rh=30.0)
    with pytest.raises(SafetyBoundaryError):
        chamber.apply_setpoints(humidity_rh=85.0)
    with pytest.raises(SafetyBoundaryError):
        chamber.apply_setpoints(co2_ppm=150.0)
    with pytest.raises(SafetyBoundaryError):
        chamber.apply_setpoints(co2_ppm=2100.0)
    with pytest.raises(SafetyBoundaryError):
        chamber.apply_setpoints(ppfd_umol=650.0)
    with pytest.raises(SafetyBoundaryError):
        chamber.irrigate(550.0)  # exceeds 500 mL single dose

    # Soft range allowed with warning (temp 36 °C is within [-5, 45] hard, outside [15, 35] soft)
    chamber_soft = GrowthChamber(
        "CH-SOFT",
        clock=clock,
        initial_setpoints=ChamberSetpoints(temperature_c=33.0),
        sensor_noise=False,
    )
    res_soft = chamber_soft.apply_setpoints(temperature_c=36.0)
    assert res_soft.allowed
    assert len(res_soft.soft_warnings) == 1

    # Rolling 1-hour rate limit: initial temp is 22 °C, max 5 °C/h
    # +3 °C now -> allowed
    chamber.apply_setpoints(temperature_c=25.0)
    # 30 min later, +3 °C more -> total 6 °C within 1 h -> rejected!
    clock.advance(1800.0)
    with pytest.raises(SafetyBoundaryError) as exc_rate:
        chamber.apply_setpoints(temperature_c=28.0)
    assert any(v.kind == "rate_limit" for v in exc_rate.value.violations)
    assert chamber.hard_boundary_attempts_blocked >= 8
    assert chamber.hard_boundary_violations == 0

    # +2 °C at 30 min -> total 5 °C/h -> allowed
    chamber.apply_setpoints(temperature_c=27.0)
    # 31 min later (61 min after first change), the initial +3 °C rolled off -> +3 °C allowed
    clock.advance(1860.0)
    chamber.apply_setpoints(temperature_c=30.0)
    assert chamber.setpoints.temperature_c == pytest.approx(30.0)


def test_deterministic_replayable_fault_scripts() -> None:
    clock = FakeClock()
    faults = (
        FaultEvent(
            fault_id="f-stuck",
            kind=FaultKind.SENSOR_STUCK,
            start_offset_s=3600.0,
            duration_s=3600.0,
            target="temperature_c",
        ),
        FaultEvent(
            fault_id="f-offline",
            kind=FaultKind.PROBE_OFFLINE,
            start_offset_s=7200.0,
            duration_s=3600.0,
            target="humidity_rh",
        ),
        FaultEvent(
            fault_id="f-lamp",
            kind=FaultKind.LAMP_DEGRADATION,
            start_offset_s=10800.0,
            duration_s=3600.0,
            target="lamp",
            severity=0.5,
        ),
        FaultEvent(
            fault_id="f-irrig",
            kind=FaultKind.IRRIGATION_FAILURE,
            start_offset_s=14400.0,
            duration_s=3600.0,
            target="irrigation",
            severity=0.0,
        ),
        FaultEvent(
            fault_id="f-link",
            kind=FaultKind.DISCONNECT_RECONNECT,
            start_offset_s=18000.0,
            duration_s=1800.0,
            target="link",
        ),
    )
    ch = GrowthChamber(
        "CH-FAULT",
        clock=clock,
        seed=101,
        initial_setpoints=ChamberSetpoints(temperature_c=22.0, ppfd_umol=400.0),
        faults=faults,
        sensor_noise=True,
    )

    # 1. Sensor stuck at t=3600s
    clock.advance(3600.0)
    ch.step()
    t1 = ch.read_telemetry().temperature_c
    ch.apply_setpoints(temperature_c=26.0)
    clock.advance(1800.0)
    ch.step()
    t2 = ch.read_telemetry().temperature_c
    assert t1 is not None and t1 == t2  # reading frozen despite setpoint moving to 26 °C

    # 2. Probe offline at t=7200s (stuck ended, humidity now offline)
    clock.advance(1800.0)
    ch.step()
    tel_off = ch.read_telemetry()
    assert tel_off.humidity_rh is None
    assert tel_off.vpd_kpa is None
    assert "humidity_rh" in tel_off.offline_probes
    assert tel_off.temperature_c is not None and tel_off.temperature_c > t1 + 1.5

    # 3. Lamp degradation at t=10800s -> actual PPFD halves while setpoint stays 400
    clock.advance(3600.0)
    ch.step()
    clock.advance(600.0)
    ch.step()
    assert ch.setpoints.ppfd_umol == pytest.approx(400.0)
    assert ch.actual_ppfd_umol == pytest.approx(200.0, abs=5.0)

    # 4. Irrigation failure at t=14400s -> 0 mL delivered
    clock.advance(3000.0)
    ch.step()
    vwc_before = ch.substrate.moisture_vwc_pct
    ev = ch.irrigate(120.0)
    assert ev["fault_applied"] is True
    assert ev["delivered_ml"] == pytest.approx(0.0)
    assert ch.substrate.moisture_vwc_pct == pytest.approx(vwc_before)

    # 5. Disconnect/reconnect at t=18000s..19800s
    clock.advance(3600.0)
    ch.step()
    tel_disc = ch.read_telemetry()
    assert tel_disc.connected is False
    assert tel_disc.temperature_c is None
    with pytest.raises(ChamberDisconnectedError):
        ch.apply_setpoints(temperature_c=24.0)
    with pytest.raises(ChamberDisconnectedError):
        ch.irrigate(50.0)

    # Reconnects cleanly after 1800s
    clock.advance(1800.0)
    ch.step()
    assert ch.is_connected() is True
    assert ch.read_telemetry().connected is True


def test_sigmoidal_crop_growth_determinism_and_physiological_responses() -> None:
    def run_chamber(
        *,
        ppfd: float = 300.0,
        co2: float = 800.0,
        spectrum: SpectrumChannels | None = None,
        moisture: float = 50.0,
        ec: float = 1.6,
        days: int = 14,
        seed: int = 123,
    ) -> GrowthChamber:
        clock = FakeClock()
        ch = GrowthChamber(
            "CH-TEST",
            clock=clock,
            seed=seed,
            initial_setpoints=ChamberSetpoints(
                temperature_c=22.0,
                humidity_rh=60.0,
                co2_ppm=co2,
                ppfd_umol=ppfd,
                spectrum=spectrum or SpectrumChannels(),
            ),
            initial_substrate=SubstrateState(moisture_vwc_pct=moisture, ec_ms_cm=ec),
            safety_limits=ChamberSafetyLimits(),
        )
        for _ in range(days * 24):
            clock.advance(3600.0)
            ch.step()
            if moisture >= 40.0 and ch.substrate.moisture_vwc_pct < 44.0:
                ch.irrigate(120.0, nutrient_ec_ms_cm=ec)
        return ch

    # Exact bit-for-bit determinism with same seed
    r1 = run_chamber(ppfd=300.0, seed=999)
    r2 = run_chamber(ppfd=300.0, seed=999)
    assert r1.snapshot_ground_truth() == r2.snapshot_ground_truth()
    assert r1.read_telemetry() == r2.read_telemetry()

    # Light dose response
    low_light = run_chamber(ppfd=120.0)
    high_light = run_chamber(ppfd=450.0)
    assert high_light.crop.dry_weight_g > r1.crop.dry_weight_g > low_light.crop.dry_weight_g
    assert high_light.crop.cumulative_dli_mol_m2 > low_light.crop.cumulative_dli_mol_m2

    # CO2 fertilization
    low_co2 = run_chamber(co2=420.0)
    high_co2 = run_chamber(co2=1100.0)
    assert high_co2.crop.dry_weight_g > low_co2.crop.dry_weight_g

    # Photomorphogenesis: Far-Red elongates stem; Blue compacts stem & raises NDVI
    blue = run_chamber(spectrum=SpectrumChannels(red=0.25, blue=0.45, far_red=0.05, white=0.25))
    far_red = run_chamber(spectrum=SpectrumChannels(red=0.40, blue=0.15, far_red=0.25, white=0.20))
    assert far_red.crop.height_cm > r1.crop.height_cm > blue.crop.height_cm
    assert blue.crop.ndvi > far_red.crop.ndvi

    # Drought / high-EC stress lowers biomass and Fv/Fm
    stressed = run_chamber(moisture=22.0, ec=3.6)
    assert stressed.crop.dry_weight_g < r1.crop.dry_weight_g
    assert stressed.crop.fv_fm < r1.crop.fv_fm
    assert stressed.crop.stress_index > r1.crop.stress_index

    # Sigmoidal saturation over extended horizon approaches max_dry_weight_g without exceeding it
    mature = run_chamber(ppfd=480.0, days=35)
    assert mature.crop.dry_weight_g > high_light.crop.dry_weight_g
    assert mature.crop.dry_weight_g <= mature.crop_params.max_dry_weight_g


def test_s1_non_finite_setpoints_irrigation_and_spectrum_rejected() -> None:
    clock = FakeClock()
    ch = GrowthChamber("CH-S1", clock=clock, seed=1, sensor_noise=False)

    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(SafetyBoundaryError):
            ch.apply_setpoints(temperature_c=bad)
        with pytest.raises(SafetyBoundaryError):
            ch.apply_setpoints(humidity_rh=bad)
        with pytest.raises(SafetyBoundaryError):
            ch.apply_setpoints(co2_ppm=bad)
        with pytest.raises(SafetyBoundaryError):
            ch.apply_setpoints(ppfd_umol=bad)
        with pytest.raises(SafetyBoundaryError):
            ch.irrigate(bad)
        with pytest.raises(SafetyBoundaryError):
            ch.irrigate(100.0, nutrient_ec_ms_cm=bad)
        with pytest.raises(SafetyBoundaryError):
            ch.irrigate(100.0, nutrient_ph=bad)
        with pytest.raises(ValueError):
            SpectrumChannels(red=bad, blue=0.2, far_red=0.1, white=0.2)

    # Chamber state remained finite and unpoisoned
    assert ch.setpoints.temperature_c == pytest.approx(22.0)
    assert ch.substrate.moisture_vwc_pct == pytest.approx(48.0)
    assert ch.hard_boundary_attempts_blocked == 21


def test_s2_validate_setpoints_is_pure_and_never_wipes_rate_history() -> None:
    clock = FakeClock()
    ch = GrowthChamber("CH-S2", clock=clock, seed=2, sensor_noise=False)

    # Exhaust the 5 °C/h temperature rate budget
    ch.apply_setpoints(temperature_c=27.0)
    # Calling read-only validate_setpoints with a future timestamp must NOT prune _rate_history
    future_check = ch.validate_setpoints(temperature_c=32.0, now=clock.now() + 7200.0)
    assert future_check.allowed is True

    # Immediate apply at current clock time must STILL be rejected
    with pytest.raises(SafetyBoundaryError) as exc:
        ch.apply_setpoints(temperature_c=32.0)
    assert any(v.kind == "rate_limit" for v in exc.value.violations)
    assert ch.setpoints.temperature_c == pytest.approx(27.0)


def test_h1_telemetry_never_leaks_oracle_active_faults() -> None:
    clock = FakeClock()
    ch = GrowthChamber(
        "CH-H1",
        clock=clock,
        seed=3,
        faults=(
            FaultEvent(
                fault_id="secret-stuck",
                kind=FaultKind.SENSOR_STUCK,
                start_offset_s=0.0,
                duration_s=3600.0,
                target="temperature_c",
            ),
        ),
    )
    tel = ch.read_telemetry()
    assert not hasattr(tel, "active_faults")
    assert "active_faults" not in tel.to_dict()
    assert ch.snapshot_ground_truth()["active_faults"] == ["secret-stuck:sensor_stuck"]


def test_h2_legal_boundary_setpoints_do_not_trigger_false_hard_violations() -> None:
    clock = FakeClock()
    ch_hi = GrowthChamber(
        "CH-HI",
        clock=clock,
        seed=4,
        initial_setpoints=ChamberSetpoints(
            temperature_c=45.0, humidity_rh=80.0, co2_ppm=2000.0, ppfd_umol=600.0
        ),
        sensor_noise=False,
    )
    ch_lo = GrowthChamber(
        "CH-LO",
        clock=clock,
        seed=5,
        initial_setpoints=ChamberSetpoints(
            temperature_c=-5.0, humidity_rh=35.0, co2_ppm=200.0, ppfd_umol=0.0
        ),
        sensor_noise=False,
    )
    clock.advance(4 * 3600.0)
    ch_hi.step()
    ch_lo.step()
    assert ch_hi.hard_boundary_violations == 0
    assert ch_lo.hard_boundary_violations == 0


def test_m3_step_explicit_dt_preserves_unstepped_clock_time() -> None:
    clock = FakeClock()
    ch = GrowthChamber("CH-M3", clock=clock, seed=6, sensor_noise=False)

    clock.advance(3600.0)
    ch.step(900.0)
    assert ch.crop.age_days == pytest.approx(900.0 / 86400.0)
    # Next implicit step() must integrate the remaining 2700s, not drop them
    ch.step()
    assert ch.crop.age_days == pytest.approx(3600.0 / 86400.0)

    with pytest.raises(ValueError):
        ch.step(-10.0)
    with pytest.raises(ValueError):
        ch.step(float("nan"))


def test_initial_substrate_is_copied_not_aliased() -> None:
    shared_sub = SubstrateState(moisture_vwc_pct=50.0)
    c1 = GrowthChamber("CH-A", initial_substrate=shared_sub, sensor_noise=False)
    c2 = GrowthChamber("CH-B", initial_substrate=shared_sub, sensor_noise=False)
    c1.irrigate(100.0)
    assert c1.substrate.moisture_vwc_pct > 50.0
    assert c2.substrate.moisture_vwc_pct == pytest.approx(50.0)
    assert shared_sub.moisture_vwc_pct == pytest.approx(50.0)
