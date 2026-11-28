"""Rounds with frozen data, published reports and analysis runs, built through the real APIs."""

from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import ManualMeasurement
from growbridge.sim.clock import START


def measurement(metric="yield_g", batch="b1", number=1, experiment="experiment-stage-1", **extra):
    fields = {
        "id": f"m{number}",
        "experiment_id": experiment,
        "batch": batch,
        "plant_id": "p0",
        "layout_version": "v1",
        "measured_at": START + 1,
        "position": "tent-1",
        "method": "ruler",
        "metric": metric,
        "value": 1.0,
        "unit": "g",
        "operator": "alice",
    }
    return ManualMeasurement(**{**fields, **extra})


def snapshot_of(bench, rows=(), experiment="experiment-stage-1", start=START, complete=True):
    for row in rows:
        bench.archive.add_measurement(row)
    return snapshots.freeze(
        bench.archive,
        experiment,
        bench.clock,
        start,
        start + 10,
        1,
        2,
        min_coverage=0.0 if complete else 1.0,
    )


def started(bench, stage_id: str, at: float) -> None:
    store = bench.workflow.store
    store.update_stage(store.stage(stage_id), started_at=at)


def frozen_round(bench, rows=None):
    """A round whose one stage started at START and whose snapshot of that stage advanced it."""
    bench.pending("stage-1")
    started(bench, "stage-1", START)
    snap = snapshot_of(bench, [measurement()] if rows is None else rows)
    bench.workflow.store.update_round(bench.round_id, snapshot_id=snap.id)
    return bench.round_id, snap
