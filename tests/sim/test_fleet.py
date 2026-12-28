"""Unit tests for 6-chamber fleet, 2+4 user isolation, AI write rights, and protocol deviations."""

from __future__ import annotations

import pytest

from growbridge.sim.chamber_model import ChamberSetpoints, SpectrumChannels
from growbridge.sim.fleet import (
    ActorContext,
    ActorRole,
    ChamberAllocation,
    ChamberFleet,
    PermissionDeniedError,
    WriteRightRevokedError,
)
from growbridge.sim.phenotyping import ImagerModality


def test_6_chamber_2_plus_4_allocation_and_strict_permission_isolation() -> None:
    fleet = ChamberFleet.create_default_6_chamber(user_a="alice", user_b="bob", user_a_count=2)

    assert len(fleet.chamber_ids()) == 6
    assert fleet.chambers_of_user("alice") == ("CH-01", "CH-02")
    assert fleet.chambers_of_user("bob") == ("CH-03", "CH-04", "CH-05", "CH-06")

    alice_ai = ActorContext(actor_id="ai-alice", user_id="alice", role=ActorRole.AI_AGENT)
    bob_op = ActorContext(actor_id="op-bob", user_id="bob", role=ActorRole.HUMAN_OPERATOR)

    # Alice can control CH-01, but CANNOT write, irrigate, read, image, or take over Bob's CH-03
    fleet.set_environment("CH-01", alice_ai, temperature_c=23.0)
    assert fleet.chambers["CH-01"].setpoints.temperature_c == pytest.approx(23.0)

    with pytest.raises(PermissionDeniedError):
        fleet.set_environment("CH-03", alice_ai, temperature_c=23.0)
    with pytest.raises(PermissionDeniedError):
        fleet.irrigate("CH-03", alice_ai, 100.0)
    with pytest.raises(PermissionDeniedError):
        fleet.read_telemetry("CH-03", alice_ai)
    with pytest.raises(PermissionDeniedError):
        fleet.request_capture("CH-03", alice_ai, ImagerModality.RGB)
    with pytest.raises(PermissionDeniedError):
        fleet.human_takeover("CH-01", bob_op, reason="unauthorized")

    assert fleet.isolation_violations_blocked == 5
    # Verify Bob's chamber setpoint remained completely untouched
    assert fleet.chambers["CH-03"].setpoints.temperature_c == pytest.approx(22.0)


def test_ai_write_revocation_and_human_takeover_lifecycle() -> None:
    fleet = ChamberFleet.create_default_6_chamber(user_a="alice", user_b="bob", user_a_count=2)
    alice_ai = ActorContext(actor_id="ai-alice", user_id="alice", role=ActorRole.AI_AGENT)
    alice_human = ActorContext(actor_id="alice", user_id="alice", role=ActorRole.HUMAN_OPERATOR)

    # AI writes succeed initially
    fleet.set_environment("CH-01", alice_ai, temperature_c=23.0)

    # Human takeover revokes AI write right immediately
    ctrl = fleet.human_takeover("CH-01", alice_human, reason="manual_inspection")
    assert ctrl.human_takeover_active is True
    assert ctrl.ai_write_enabled is False
    assert fleet.human_interventions == 1

    # AI writes are blocked while human operator writes succeed
    with pytest.raises(WriteRightRevokedError):
        fleet.set_environment("CH-01", alice_ai, temperature_c=24.0)
    with pytest.raises(WriteRightRevokedError):
        fleet.irrigate("CH-01", alice_ai, 80.0)
    assert fleet.ai_write_denials == 2

    fleet.set_environment("CH-01", alice_human, temperature_c=24.0)
    assert fleet.chambers["CH-01"].setpoints.temperature_c == pytest.approx(24.0)

    # Cannot grant AI write while human takeover is still active
    with pytest.raises(PermissionError):
        fleet.grant_ai_write("CH-01", alice_human)

    # Releasing takeover with restore_ai=True restores AI writes
    ctrl_after = fleet.release_human_takeover("CH-01", alice_human, restore_ai=True)
    assert ctrl_after.human_takeover_active is False
    assert ctrl_after.ai_write_enabled is True
    fleet.set_environment("CH-01", alice_ai, temperature_c=24.5)
    assert fleet.chambers["CH-01"].setpoints.temperature_c == pytest.approx(24.5)


def test_treatment_factor_changes_mark_protocol_deviations() -> None:
    alloc = ChamberAllocation(
        chamber_id="CH-01",
        owner_user_id="alice",
        experiment_id="exp-co2-spec",
        treatment_id="high_co2_red",
        protocol_factors={
            "co2_ppm": 1100.0,
            "ppfd_umol": 300.0,
            "spectrum_red": 0.70,
        },
        initial_setpoints=ChamberSetpoints(
            temperature_c=22.0,
            humidity_rh=60.0,
            co2_ppm=1100.0,
            ppfd_umol=300.0,
            spectrum=SpectrumChannels(red=0.70, blue=0.15, far_red=0.05, white=0.10),
        ),
    )
    fleet = ChamberFleet((alloc,), seed=12)
    alice_ai = ActorContext(actor_id="ai-alice", user_id="alice", role=ActorRole.AI_AGENT)

    # Changing non-treatment channel (temperature) or photoperiod ramp does NOT log deviation
    _, devs_ok = fleet.set_environment(
        "CH-01",
        alice_ai,
        temperature_c=23.0,
        ppfd_umol=150.0,
        photoperiod_transition=True,
    )
    assert devs_ok == []
    assert len(fleet.protocol_deviations) == 0

    # Changing locked CO2 treatment factor away from 1100 ppm triggers protocol deviation
    _, devs_co2 = fleet.set_environment("CH-01", alice_ai, co2_ppm=750.0, reason="manual_tweak")
    assert len(devs_co2) == 1
    assert devs_co2[0].factor == "co2_ppm"
    assert devs_co2[0].expected == pytest.approx(1100.0)
    assert devs_co2[0].actual == pytest.approx(750.0)

    # Changing locked spectrum red ratio also triggers protocol deviation
    _, devs_spec = fleet.set_environment(
        "CH-01",
        alice_ai,
        spectrum=SpectrumChannels(red=0.25, blue=0.45, far_red=0.05, white=0.25),
    )
    assert len(devs_spec) == 1
    assert devs_spec[0].factor == "spectrum_red"
    assert len(fleet.protocol_deviations) == 2


def test_shared_fake_clock_advances_all_6_chambers_and_imagers_in_lockstep() -> None:
    fleet = ChamberFleet.create_default_6_chamber(user_a="alice", user_b="bob", seed=2026)
    alice = ActorContext(actor_id="alice", user_id="alice", role=ActorRole.HUMAN_OPERATOR)
    bob = ActorContext(actor_id="bob", user_id="bob", role=ActorRole.HUMAN_OPERATOR)

    fleet.request_capture("CH-01", alice, ImagerModality.RGB)
    fleet.request_capture("CH-03", bob, ImagerModality.MULTISPECTRAL)

    done = fleet.advance(3600.0, step_seconds=900.0)
    assert len(done) == 2
    assert fleet.elapsed_seconds == pytest.approx(3600.0)
    for ch in fleet.chambers.values():
        assert ch.elapsed_seconds == pytest.approx(3600.0)
        assert ch.tracking_samples == 4
