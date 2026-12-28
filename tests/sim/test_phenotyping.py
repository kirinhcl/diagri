"""Unit tests for phenotyping capture synthesis and shared multi-chamber imager queueing."""

from __future__ import annotations

import pytest

from growbridge.sim.chamber_model import (
    ChamberSetpoints,
    FaultEvent,
    FaultKind,
    GrowthChamber,
)
from growbridge.sim.clock import FakeClock
from growbridge.sim.phenotyping import (
    CaptureStatus,
    ImagerModality,
    ImagerSpec,
    QuotaExceededError,
    SharedImagerPool,
)


def _make_chambers(clock: FakeClock, count: int = 6) -> dict[str, GrowthChamber]:
    return {
        f"CH-0{i}": GrowthChamber(
            f"CH-0{i}",
            clock=clock,
            seed=1000 + i,
            initial_setpoints=ChamberSetpoints(ppfd_umol=300.0),
        )
        for i in range(1, count + 1)
    }


def test_all_modalities_produce_deterministic_sha256_and_preview_metadata() -> None:
    def run_once() -> list[dict]:
        clock = FakeClock()
        chambers = _make_chambers(clock, 2)
        pool = SharedImagerPool(clock, seed=2026)
        for mod in (
            ImagerModality.RGB,
            ImagerModality.MULTISPECTRAL,
            ImagerModality.THERMAL,
            ImagerModality.STRUCTURAL_3D,
        ):
            pool.submit_request("CH-01", "alice", mod)
        clock.advance(1800.0)
        recs = pool.step(lambda cid: chambers[cid])
        return [r.to_dict() for r in recs]

    run1 = run_once()
    run2 = run_once()
    assert len(run1) == 4
    assert run1 == run2  # exact reproducibility including sha256 digests

    by_mod = {r["modality"]: r for r in run1}
    assert len(by_mod["rgb"]["sha256"]) == 64
    assert "canopy_cover_pct" in by_mod["rgb"]["metrics"]
    assert by_mod["rgb"]["preview_metadata"]["channels"] == ["R", "G", "B"]

    assert "ndvi" in by_mod["multispectral"]["metrics"]
    assert "fv_fm" in by_mod["multispectral"]["metrics"]
    assert len(by_mod["multispectral"]["preview_metadata"]["bands_nm"]) == 5

    assert "canopy_temperature_c" in by_mod["thermal"]["metrics"]
    assert "digital_dry_biomass_g" in by_mod["structural_3d"]["metrics"]


def test_warmup_cooldown_and_back_to_back_warm_reuse() -> None:
    clock = FakeClock()
    chambers = _make_chambers(clock, 2)
    spec = ImagerSpec(
        imager_id="msi-shared",
        modality=ImagerModality.MULTISPECTRAL,
        supported_chambers=("CH-01", "CH-02"),
        warmup_seconds=600.0,
        capture_seconds=180.0,
        idle_cooldown_seconds=1200.0,
    )
    pool = SharedImagerPool(clock, imagers=(spec,), seed=55)

    r1 = pool.submit_request("CH-01", "alice", ImagerModality.MULTISPECTRAL)
    r2 = pool.submit_request("CH-02", "bob", ImagerModality.MULTISPECTRAL)

    # First capture warms up (600s) + captures (180s) = 780s; second stays warm (0s warmup + 180s)
    clock.advance(1000.0)
    done = pool.step(lambda cid: chambers[cid])
    assert len(done) == 2
    assert r1.status is CaptureStatus.COMPLETED
    assert r2.status is CaptureStatus.COMPLETED
    assert r1.warmup_applied_seconds == pytest.approx(600.0)
    assert r2.warmup_applied_seconds == pytest.approx(0.0)
    assert r2.queue_wait_seconds == pytest.approx(780.0)

    # After idling past cooldown (1200s), next capture must warm up again
    clock.advance(2000.0)
    r3 = pool.submit_request("CH-01", "alice", ImagerModality.MULTISPECTRAL)
    clock.advance(900.0)
    pool.step(lambda cid: chambers[cid])
    assert r3.status is CaptureStatus.COMPLETED
    assert r3.warmup_applied_seconds == pytest.approx(600.0)


def test_per_user_fair_queueing_prevents_starvation_under_2_plus_4_contention() -> None:
    clock = FakeClock()
    chambers = _make_chambers(clock, 6)
    spec = ImagerSpec(
        imager_id="rgb-shared",
        modality=ImagerModality.RGB,
        supported_chambers=tuple(chambers.keys()),
        warmup_seconds=60.0,
        capture_seconds=60.0,
        idle_cooldown_seconds=1800.0,
    )
    pool = SharedImagerPool(clock, imagers=(spec,), seed=77)

    # Bob submits 4 chambers FIRST, then Alice submits 2 chambers at the exact same timestamp.
    for cid in ("CH-03", "CH-04", "CH-05", "CH-06"):
        pool.submit_request(cid, "bob", ImagerModality.RGB)
    for cid in ("CH-01", "CH-02"):
        pool.submit_request(cid, "alice", ImagerModality.RGB)

    clock.advance(1200.0)
    completed = pool.step(lambda cid: chambers[cid])
    assert len(completed) == 6

    # Order must interleave Alice right after Bob's first capture (not after all 4 of Bob's!)
    user_order = [rec.user_id for rec in completed]
    assert user_order[0] == "bob"  # earliest request when both have 0 service time
    assert user_order[1] == "alice"  # Alice gets next slot because her service time is 0 < Bob's
    assert user_order[2] == "alice"  # Bob had warmup(60)+capture(60)=120s, Alice had 60s -> fair!
    assert pool.stats()["contention_events"] == 5


def test_per_user_quota_enforcement_and_disconnected_chamber_failure() -> None:
    clock = FakeClock()
    chambers = _make_chambers(clock, 2)
    chambers["CH-02"].add_fault(
        FaultEvent(
            fault_id="disc",
            kind=FaultKind.DISCONNECT_RECONNECT,
            start_offset_s=0.0,
            duration_s=600.0,
        )
    )
    spec = ImagerSpec(
        imager_id="rgb-tight",
        modality=ImagerModality.RGB,
        supported_chambers=("CH-01", "CH-02"),
        warmup_seconds=0.0,
        capture_seconds=30.0,
        per_user_quota_per_window=2,
        quota_window_seconds=3600.0,
    )
    pool = SharedImagerPool(clock, imagers=(spec,), seed=88)

    pool.submit_request("CH-01", "alice", ImagerModality.RGB)
    pool.submit_request("CH-01", "alice", ImagerModality.RGB)
    with pytest.raises(QuotaExceededError):
        pool.submit_request("CH-01", "alice", ImagerModality.RGB)

    # Bob has an independent quota; requesting on disconnected CH-02 finishes as FAILED
    req_disc = pool.submit_request("CH-02", "bob", ImagerModality.RGB)
    clock.advance(300.0)
    pool.step(lambda cid: chambers[cid])
    assert req_disc.status is CaptureStatus.FAILED
    assert req_disc.reason == "chamber_disconnected"
    assert pool.stats()["quota_rejected"] == 1
    assert pool.stats()["failed"] == 1

    # After quota window passes, Alice can submit again
    clock.advance(3600.0)
    req_after = pool.submit_request("CH-01", "alice", ImagerModality.RGB)
    assert req_after.status is CaptureStatus.QUEUED


def test_duplicate_imager_modality_rejected() -> None:
    clock = FakeClock()
    s1 = ImagerSpec("rgb-1", ImagerModality.RGB, ("CH-01",))
    s2 = ImagerSpec("rgb-2", ImagerModality.RGB, ("CH-02",))
    with pytest.raises(ValueError, match="duplicate imager modality"):
        SharedImagerPool(clock, imagers=(s1, s2))


def test_wfq_virtual_time_prevents_late_joiner_monopoly() -> None:
    clock = FakeClock()
    chambers = _make_chambers(clock, 4)
    spec = ImagerSpec(
        imager_id="rgb-wfq",
        modality=ImagerModality.RGB,
        supported_chambers=tuple(chambers.keys()),
        warmup_seconds=0.0,
        capture_seconds=60.0,
        idle_cooldown_seconds=3600.0,
    )
    pool = SharedImagerPool(clock, imagers=(spec,), seed=91)

    # Alice runs 5 captures alone earlier in the day
    for _ in range(5):
        pool.submit_request("CH-01", "alice", ImagerModality.RGB)
    clock.advance(600.0)
    pool.step(lambda cid: chambers[cid])

    # Later, Alice submits 3 requests and Bob (new user) submits 3 requests at the same time.
    # Bob must NOT monopolize all 3 slots using stale 0-service credit; they must interleave.
    for _ in range(3):
        pool.submit_request("CH-01", "alice", ImagerModality.RGB)
    for _ in range(3):
        pool.submit_request("CH-03", "bob", ImagerModality.RGB)

    clock.advance(600.0)
    done = pool.step(lambda cid: chambers[cid])
    users = [r.user_id for r in done]
    assert users == ["alice", "bob", "alice", "bob", "alice", "bob"]
