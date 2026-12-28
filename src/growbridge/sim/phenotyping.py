"""Phenotyping capture simulator and shared multi-chamber imager queueing.

Simulates RGB, multispectral (with chlorophyll / NDVI / FvFm indices), thermal, and 3D structural
phenotyping captures with deterministic SHA-256 digests, synthetic metrics, lightweight preview
metadata (pure stdlib, no heavy imaging dependencies), warmup/capture durations, per-user quotas,
and virtual-time fair queueing across shared facility imagers.

Architecture note (PR #246 alignment):
This module provides a standalone Track 1 phenotyping simulator; future Track B2 integration
will adapt these shared imager specs to the PR #246 ``imager.<modality>`` naming convention.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from growbridge.sim.chamber_model import GrowthChamber
from growbridge.sim.clock import FakeClock


class ImagerModality(StrEnum):
    """Supported phenotyping imaging modalities."""

    RGB = "rgb"
    MULTISPECTRAL = "multispectral"
    THERMAL = "thermal"
    STRUCTURAL_3D = "structural_3d"


class CaptureStatus(StrEnum):
    """Lifecycle state of a phenotyping capture request."""

    QUEUED = "queued"
    WARMING_UP = "warming_up"
    CAPTURING = "capturing"
    COMPLETED = "completed"
    FAILED = "failed"
    QUOTA_REJECTED = "quota_rejected"


@dataclass(frozen=True)
class ImagerSpec:
    """Configuration of a shared facility imaging device."""

    imager_id: str
    modality: ImagerModality
    supported_chambers: tuple[str, ...]
    warmup_seconds: float = 300.0
    capture_seconds: float = 120.0
    idle_cooldown_seconds: float = 1800.0
    per_user_quota_per_window: int = 24
    quota_window_seconds: float = 86400.0


def default_shared_imagers(
    chambers: tuple[str, ...] = ("CH-01", "CH-02", "CH-03", "CH-04", "CH-05", "CH-06"),
) -> tuple[ImagerSpec, ...]:
    """Default 6-chamber shared imager fleet using DiAGRI reference warmup/capture timings."""
    return (
        ImagerSpec(
            imager_id="imager-rgb-01",
            modality=ImagerModality.RGB,
            supported_chambers=chambers,
            warmup_seconds=120.0,
            capture_seconds=60.0,
            idle_cooldown_seconds=1800.0,
            per_user_quota_per_window=24,
            quota_window_seconds=86400.0,
        ),
        ImagerSpec(
            imager_id="psi-multispectral-01",
            modality=ImagerModality.MULTISPECTRAL,
            supported_chambers=chambers,
            warmup_seconds=600.0,  # 10 min reference warmup
            capture_seconds=180.0,
            idle_cooldown_seconds=2400.0,
            per_user_quota_per_window=16,
            quota_window_seconds=86400.0,
        ),
        ImagerSpec(
            imager_id="flir-thermal-01",
            modality=ImagerModality.THERMAL,
            supported_chambers=chambers,
            warmup_seconds=120.0,  # 2 min reference warmup
            capture_seconds=45.0,
            idle_cooldown_seconds=1800.0,
            per_user_quota_per_window=32,
            quota_window_seconds=86400.0,
        ),
        ImagerSpec(
            imager_id="phenospec-3d-01",
            modality=ImagerModality.STRUCTURAL_3D,
            supported_chambers=chambers,
            warmup_seconds=300.0,  # 5 min reference warmup
            capture_seconds=240.0,
            idle_cooldown_seconds=2400.0,
            per_user_quota_per_window=12,
            quota_window_seconds=86400.0,
        ),
    )


@dataclass
class CaptureRequest:
    """A submitted phenotyping job waiting for or running on a shared imager."""

    request_id: str
    chamber_id: str
    user_id: str
    modality: ImagerModality
    imager_id: str
    requested_at: float
    status: CaptureStatus = CaptureStatus.QUEUED
    started_at: float | None = None
    warmup_applied_seconds: float = 0.0
    capture_started_at: float | None = None
    completed_at: float | None = None
    queue_wait_seconds: float = 0.0
    reason: str = ""
    record: PhenotypeCaptureRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "chamber_id": self.chamber_id,
            "user_id": self.user_id,
            "modality": self.modality.value,
            "imager_id": self.imager_id,
            "requested_at": round(self.requested_at, 3),
            "status": self.status.value,
            "started_at": None if self.started_at is None else round(self.started_at, 3),
            "warmup_applied_seconds": round(self.warmup_applied_seconds, 2),
            "completed_at": None if self.completed_at is None else round(self.completed_at, 3),
            "queue_wait_seconds": round(self.queue_wait_seconds, 2),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PhenotypeCaptureRecord:
    """Completed phenotyping capture artifact with SHA-256 digest, metrics, and preview metadata."""

    capture_id: str
    request_id: str
    chamber_id: str
    user_id: str
    modality: ImagerModality
    imager_id: str
    requested_at: float
    started_at: float
    completed_at: float
    queue_wait_seconds: float
    warmup_seconds: float
    capture_duration_seconds: float
    sha256: str
    metrics: dict[str, float]
    preview_metadata: dict[str, Any]
    quality_flags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "capture_id": self.capture_id,
            "request_id": self.request_id,
            "chamber_id": self.chamber_id,
            "user_id": self.user_id,
            "modality": self.modality.value,
            "imager_id": self.imager_id,
            "requested_at": round(self.requested_at, 3),
            "started_at": round(self.started_at, 3),
            "completed_at": round(self.completed_at, 3),
            "queue_wait_seconds": round(self.queue_wait_seconds, 2),
            "warmup_seconds": round(self.warmup_seconds, 2),
            "capture_duration_seconds": round(self.capture_duration_seconds, 2),
            "sha256": self.sha256,
            "metrics": dict(self.metrics),
            "preview_metadata": dict(self.preview_metadata),
            "quality_flags": list(self.quality_flags),
        }


class QuotaExceededError(RuntimeError):
    """Raised when a user exceeds their imaging quota on a shared imager."""

    def __init__(self, user_id: str, imager_id: str, quota: int) -> None:
        self.user_id = user_id
        self.imager_id = imager_id
        self.quota = quota
        super().__init__(
            f"user '{user_id}' exceeded imaging quota ({quota}) on imager '{imager_id}'"
        )


def _synthesize_capture(
    request: CaptureRequest,
    chamber: GrowthChamber,
    rng: random.Random,
    capture_id: str,
    completed_at: float,
) -> PhenotypeCaptureRecord:
    """Generate deterministic phenotyping metrics, preview metadata, and SHA-256 digest."""
    crop = chamber.crop
    flags: list[str] = []

    def noisy(val: float, sigma: float) -> float:
        return val + rng.gauss(0.0, sigma)

    if request.modality is ImagerModality.RGB:
        if chamber.actual_ppfd_umol < 20.0:
            flags.append("low_illumination_rgb")
        cover = max(0.2, min(100.0, noisy(crop.canopy_cover_pct, 0.45)))
        leaf_area = max(1.0, noisy(crop.leaf_area_cm2, max(0.8, 0.015 * crop.leaf_area_cm2)))
        height = max(1.5, noisy(crop.height_cm, 0.18))
        # Excess green index scales with cover and chlorophyll/NDVI
        exg = max(0.02, min(0.95, noisy(0.18 + 0.55 * (cover / 100.0) * crop.ndvi, 0.01)))
        mean_g = int(max(40, min(235, 95 + 115 * (cover / 100.0) * crop.ndvi)))
        mean_r = int(max(30, min(200, 120 - 55 * (cover / 100.0))))
        mean_b = int(max(25, min(180, 95 - 45 * (cover / 100.0))))
        metrics = {
            "canopy_cover_pct": round(cover, 2),
            "projected_leaf_area_cm2": round(leaf_area, 2),
            "height_cm": round(height, 2),
            "excess_green_index": round(exg, 4),
            "estimated_fresh_weight_g": round(max(0.5, noisy(crop.fresh_weight_g, 0.25)), 2),
        }
        preview_meta: dict[str, Any] = {
            "format": "synthetic_rgb_summary_v1",
            "width_px": 1920,
            "height_px": 1080,
            "channels": ["R", "G", "B"],
            "mean_rgb": [mean_r, mean_g, mean_b],
            "canopy_pixel_fraction": round(cover / 100.0, 4),
            "illumination_ppfd_umol": round(chamber.actual_ppfd_umol, 1),
        }

    elif request.modality is ImagerModality.MULTISPECTRAL:
        ndvi = max(0.10, min(0.96, noisy(crop.ndvi, 0.008)))
        fv_fm = max(0.30, min(0.85, noisy(crop.fv_fm, 0.006)))
        # NDRE (red-edge) correlates closely with chlorophyll content
        ndre = max(0.08, min(0.88, noisy(ndvi * 0.78, 0.009)))
        # PRI drops with stress
        pri = max(-0.20, min(0.20, noisy(0.07 - 0.14 * crop.stress_index, 0.005)))
        # Water index tracks substrate/tissue hydration
        ndwi = max(
            -0.30,
            min(0.80, noisy(0.10 + 0.009 * (chamber.substrate.moisture_vwc_pct - 25.0), 0.01)),
        )
        spad_proxy = max(10.0, min(70.0, noisy(18.0 + 48.0 * ndvi, 0.6)))
        nir_ref = round(max(0.15, min(0.85, 0.25 + 0.55 * ndvi)), 4)
        red_ref = round(max(0.02, min(0.35, nir_ref * (1.0 - ndvi) / (1.0 + ndvi))), 4)
        metrics = {
            "ndvi": round(ndvi, 4),
            "ndre": round(ndre, 4),
            "fv_fm": round(fv_fm, 4),
            "pri": round(pri, 4),
            "ndwi": round(ndwi, 4),
            "chlorophyll_spad_proxy": round(spad_proxy, 2),
        }
        preview_meta = {
            "format": "synthetic_multispectral_cube_summary_v1",
            "width_px": 1280,
            "height_px": 960,
            "bands_nm": [475, 560, 668, 717, 842],
            "mean_reflectance": {
                "475nm": round(max(0.02, red_ref * 0.85), 4),
                "560nm": round(max(0.04, red_ref * 1.45), 4),
                "668nm": red_ref,
                "717nm": round(max(0.08, (red_ref + nir_ref) * 0.48), 4),
                "842nm": nir_ref,
            },
        }

    elif request.modality is ImagerModality.THERMAL:
        canopy_temp = noisy(chamber.actual_temperature_c + crop.canopy_temp_delta_c, 0.12)
        delta_t = canopy_temp - chamber.actual_temperature_c
        # Higher delta_t means lower stomatal conductance (stomatal closure)
        gs_proxy = max(0.05, min(1.0, noisy(0.75 - 0.22 * max(0.0, delta_t + 0.4), 0.02)))
        metrics = {
            "canopy_temperature_c": round(canopy_temp, 2),
            "air_temperature_c": round(chamber.actual_temperature_c, 2),
            "canopy_air_delta_c": round(delta_t, 3),
            "stomatal_conductance_proxy": round(gs_proxy, 4),
        }
        preview_meta = {
            "format": "synthetic_thermal_frame_summary_v1",
            "width_px": 640,
            "height_px": 512,
            "emissivity": 0.98,
            "temp_min_c": round(canopy_temp - 1.1, 2),
            "temp_max_c": round(canopy_temp + 1.4, 2),
        }

    else:  # ImagerModality.STRUCTURAL_3D
        height = max(1.5, noisy(crop.height_cm, 0.12))
        leaf_area = max(1.0, noisy(crop.leaf_area_cm2, max(0.6, 0.012 * crop.leaf_area_cm2)))
        canopy_vol_cm3 = max(5.0, leaf_area * height * 0.34)
        digital_biomass = max(0.15, noisy(crop.dry_weight_g, max(0.04, 0.02 * crop.dry_weight_g)))
        metrics = {
            "height_cm": round(height, 2),
            "leaf_area_3d_cm2": round(leaf_area, 2),
            "canopy_volume_cm3": round(canopy_vol_cm3, 1),
            "digital_dry_biomass_g": round(digital_biomass, 4),
        }
        preview_meta = {
            "format": "synthetic_pointcloud_summary_v1",
            "point_count": int(18000 + leaf_area * 12.0),
            "voxel_resolution_mm": 0.5,
            "bounding_box_cm": [
                round(min(30.0, (leaf_area**0.5) * 1.15), 2),
                round(min(30.0, (leaf_area**0.5) * 1.15), 2),
                round(height, 2),
            ],
        }

    # Build deterministic canonical payload bytes for SHA-256 digest
    canonical_payload = json.dumps(
        {
            "capture_id": capture_id,
            "chamber_id": request.chamber_id,
            "user_id": request.user_id,
            "modality": request.modality.value,
            "imager_id": request.imager_id,
            "completed_at": round(completed_at, 3),
            "metrics": metrics,
            "preview_metadata": preview_meta,
            "quality_flags": flags,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(canonical_payload).hexdigest()
    preview_meta["payload_bytes"] = len(canonical_payload)
    preview_meta["fingerprint"] = digest[:16]

    started_at = request.started_at if request.started_at is not None else request.requested_at
    capture_started = (
        request.capture_started_at if request.capture_started_at is not None else started_at
    )
    return PhenotypeCaptureRecord(
        capture_id=capture_id,
        request_id=request.request_id,
        chamber_id=request.chamber_id,
        user_id=request.user_id,
        modality=request.modality,
        imager_id=request.imager_id,
        requested_at=request.requested_at,
        started_at=started_at,
        completed_at=completed_at,
        queue_wait_seconds=request.queue_wait_seconds,
        warmup_seconds=request.warmup_applied_seconds,
        capture_duration_seconds=max(0.0, completed_at - capture_started),
        sha256=digest,
        metrics=metrics,
        preview_metadata=preview_meta,
        quality_flags=tuple(flags),
    )


@dataclass
class _ImagerRuntime:
    """Mutable scheduling and virtual-time fairness state for one shared imager device."""

    spec: ImagerSpec
    pending: list[CaptureRequest] = field(default_factory=list)
    active: CaptureRequest | None = None
    active_end_at: float | None = None
    last_active_at: float | None = None
    # Start-Time Fair Queueing (WFQ) virtual time and per-user virtual finish clocks
    virtual_time: float = 0.0
    user_service_seconds: dict[str, float] = field(default_factory=dict)
    # Per-user rolling timestamps for quota enforcement
    user_quota_timestamps: dict[str, deque[float]] = field(default_factory=dict)
    contention_events: int = 0
    quota_rejections: int = 0


class SharedImagerPool:
    """Multi-chamber shared imaging facility with warmup, capture duration, and fair queueing."""

    def __init__(
        self,
        clock: FakeClock,
        *,
        imagers: tuple[ImagerSpec, ...] | None = None,
        seed: int = 20261228,
    ) -> None:
        self.clock = clock
        self._rng = random.Random(seed)
        specs = imagers if imagers is not None else default_shared_imagers()
        self._runtimes: dict[ImagerModality, _ImagerRuntime] = {}
        for spec in specs:
            if spec.modality in self._runtimes:
                raise ValueError(
                    f"duplicate imager modality '{spec.modality.value}' in SharedImagerPool"
                )
            self._runtimes[spec.modality] = _ImagerRuntime(spec=spec)
        self._req_seq = 0
        self._cap_seq = 0
        self.requests: list[CaptureRequest] = []
        self.completed_records: list[PhenotypeCaptureRecord] = []

    def specs(self) -> tuple[ImagerSpec, ...]:
        return tuple(rt.spec for rt in self._runtimes.values())

    def _prune_user_quota(self, rt: _ImagerRuntime, user_id: str, now: float) -> deque[float]:
        window = rt.spec.quota_window_seconds
        ts_queue = rt.user_quota_timestamps.setdefault(user_id, deque())
        cutoff = now - window
        while ts_queue and ts_queue[0] <= cutoff + 1e-9:
            ts_queue.popleft()
        return ts_queue

    def submit_request(
        self,
        chamber_id: str,
        user_id: str,
        modality: ImagerModality,
        *,
        enforce_quota: bool = True,
    ) -> CaptureRequest:
        """Enqueue a phenotyping capture request onto the shared imager for ``modality``."""
        if modality not in self._runtimes:
            raise ValueError(f"unsupported imager modality: {modality}")
        rt = self._runtimes[modality]
        if chamber_id not in rt.spec.supported_chambers:
            raise ValueError(
                f"chamber '{chamber_id}' is not served by imager '{rt.spec.imager_id}'"
            )

        now = self.clock.now()
        self._req_seq += 1
        req_id = f"capreq-{self._req_seq:05d}"

        ts_queue = self._prune_user_quota(rt, user_id, now)
        if enforce_quota and len(ts_queue) >= rt.spec.per_user_quota_per_window:
            rt.quota_rejections += 1
            rejected = CaptureRequest(
                request_id=req_id,
                chamber_id=chamber_id,
                user_id=user_id,
                modality=modality,
                imager_id=rt.spec.imager_id,
                requested_at=now,
                status=CaptureStatus.QUOTA_REJECTED,
                reason="per_user_quota_exceeded",
            )
            self.requests.append(rejected)
            raise QuotaExceededError(user_id, rt.spec.imager_id, rt.spec.per_user_quota_per_window)

        ts_queue.append(now)
        # Re-anchor newly active or returning users to current virtual time so historical idle
        # periods cannot accumulate unbounded credit and starve steady users.
        user_has_inflight = (rt.active is not None and rt.active.user_id == user_id) or any(
            p.user_id == user_id for p in rt.pending
        )
        if not user_has_inflight:
            rt.user_service_seconds[user_id] = max(
                rt.user_service_seconds.get(user_id, 0.0), rt.virtual_time
            )
        req = CaptureRequest(
            request_id=req_id,
            chamber_id=chamber_id,
            user_id=user_id,
            modality=modality,
            imager_id=rt.spec.imager_id,
            requested_at=now,
            status=CaptureStatus.QUEUED,
        )
        if rt.active is not None or rt.pending:
            rt.contention_events += 1
        rt.pending.append(req)
        self.requests.append(req)
        return req

    def _select_next_fair(self, rt: _ImagerRuntime) -> CaptureRequest:
        """Select next queued request by lowest WFQ virtual finish clock.

        Prevents a heavy user (e.g., 4 chambers) from starving a smaller user (e.g., 2 chambers)
        while preventing returning idle users from monopolizing the imager with stale credit.
        """
        best_idx = 0
        best_key: tuple[float, float, str] | None = None
        for idx, req in enumerate(rt.pending):
            service_used = rt.user_service_seconds.get(req.user_id, rt.virtual_time)
            key = (service_used, req.requested_at, req.request_id)
            if best_key is None or key < best_key:
                best_key = key
                best_idx = idx
        selected = rt.pending.pop(best_idx)
        sel_service = rt.user_service_seconds.get(selected.user_id, rt.virtual_time)
        rt.virtual_time = max(rt.virtual_time, sel_service)
        return selected

    def _needs_warmup(self, rt: _ImagerRuntime, start_at: float) -> bool:
        if rt.last_active_at is None:
            return True
        return (start_at - rt.last_active_at) > rt.spec.idle_cooldown_seconds

    def step(
        self,
        chamber_lookup: Callable[[str], GrowthChamber],
        *,
        now: float | None = None,
    ) -> list[PhenotypeCaptureRecord]:
        """Advance all shared imagers up to ``now`` and return newly completed captures."""
        target_t = self.clock.now() if now is None else now
        newly_completed: list[PhenotypeCaptureRecord] = []

        for rt in self._runtimes.values():
            # Process completions and start queued jobs chronologically up to target_t
            while True:
                if rt.active is not None:
                    assert rt.active_end_at is not None
                    if rt.active_end_at > target_t + 1e-9:
                        # Update transient status (warming up vs capturing)
                        if (
                            rt.active.capture_started_at is not None
                            and target_t >= rt.active.capture_started_at
                        ):
                            rt.active.status = CaptureStatus.CAPTURING
                        break

                    # Finish active capture at rt.active_end_at
                    done_req = rt.active
                    done_at = rt.active_end_at
                    chamber = chamber_lookup(done_req.chamber_id)
                    elapsed_at_done = max(0.0, done_at - chamber.start_time)

                    if not chamber.is_connected(elapsed_at_done):
                        done_req.status = CaptureStatus.FAILED
                        done_req.completed_at = done_at
                        done_req.reason = "chamber_disconnected"
                    else:
                        self._cap_seq += 1
                        cap_id = f"cap-{self._cap_seq:05d}"
                        record = _synthesize_capture(done_req, chamber, self._rng, cap_id, done_at)
                        done_req.status = CaptureStatus.COMPLETED
                        done_req.completed_at = done_at
                        done_req.record = record
                        self.completed_records.append(record)
                        newly_completed.append(record)

                    rt.last_active_at = done_at
                    if not rt.pending:
                        rt.virtual_time = max(
                            rt.virtual_time, rt.user_service_seconds.get(done_req.user_id, 0.0)
                        )
                    rt.active = None
                    rt.active_end_at = None

                # Imager is free: dispatch next fair request if any is ready at <= target_t
                if not rt.pending:
                    break
                next_req = self._select_next_fair(rt)
                start_at = max(
                    next_req.requested_at,
                    rt.last_active_at if rt.last_active_at is not None else next_req.requested_at,
                )
                if start_at > target_t + 1e-9:
                    # Put back if somehow scheduled in the future
                    rt.pending.append(next_req)
                    break

                warmup = rt.spec.warmup_seconds if self._needs_warmup(rt, start_at) else 0.0
                capture_start = start_at + warmup
                end_at = capture_start + rt.spec.capture_seconds

                next_req.started_at = start_at
                next_req.warmup_applied_seconds = warmup
                next_req.capture_started_at = capture_start
                next_req.queue_wait_seconds = max(0.0, start_at - next_req.requested_at)
                next_req.status = (
                    CaptureStatus.WARMING_UP if warmup > 0.0 else CaptureStatus.CAPTURING
                )

                # Charge user fair-share virtual service time (capture + warmup)
                base_service = max(
                    rt.user_service_seconds.get(next_req.user_id, 0.0), rt.virtual_time
                )
                rt.user_service_seconds[next_req.user_id] = (
                    base_service + warmup + rt.spec.capture_seconds
                )
                rt.active = next_req
                rt.active_end_at = end_at

        return newly_completed

    def pending_count(self, modality: ImagerModality | None = None) -> int:
        if modality is not None:
            rt = self._runtimes[modality]
            return len(rt.pending) + (1 if rt.active is not None else 0)
        return sum(
            len(rt.pending) + (1 if rt.active is not None else 0) for rt in self._runtimes.values()
        )

    def records_for_chamber(
        self, chamber_id: str, modality: ImagerModality | None = None
    ) -> list[PhenotypeCaptureRecord]:
        return [
            r
            for r in self.completed_records
            if r.chamber_id == chamber_id and (modality is None or r.modality is modality)
        ]

    def stats(self) -> dict[str, Any]:
        """Structured queue wait, fairness, and contention metrics across all shared imagers."""
        completed_waits = [r.queue_wait_seconds for r in self.completed_records]
        per_user_waits: dict[str, list[float]] = {}
        per_user_counts: dict[str, int] = {}
        for rec in self.completed_records:
            per_user_waits.setdefault(rec.user_id, []).append(rec.queue_wait_seconds)
            per_user_counts[rec.user_id] = per_user_counts.get(rec.user_id, 0) + 1

        per_user_summary = {
            uid: {
                "completed": per_user_counts.get(uid, 0),
                "mean_wait_s": round(sum(waits) / len(waits), 2) if waits else 0.0,
                "max_wait_s": round(max(waits), 2) if waits else 0.0,
            }
            for uid, waits in sorted(per_user_waits.items())
        }

        return {
            "total_requests": len(self.requests),
            "completed": len(self.completed_records),
            "failed": sum(1 for r in self.requests if r.status is CaptureStatus.FAILED),
            "quota_rejected": sum(rt.quota_rejections for rt in self._runtimes.values()),
            "pending": self.pending_count(),
            "contention_events": sum(rt.contention_events for rt in self._runtimes.values()),
            "queue_wait_mean_s": (
                round(sum(completed_waits) / len(completed_waits), 2) if completed_waits else 0.0
            ),
            "queue_wait_max_s": round(max(completed_waits), 2) if completed_waits else 0.0,
            "per_user": per_user_summary,
        }
