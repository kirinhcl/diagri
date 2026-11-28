"""Rounds with frozen data, published reports and analysis runs, built through the real APIs."""

from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import ManualMeasurement
from growbridge.sim.clock import START


def measurement(
    metric="canopy_area_growth", batch="b1", number=1, experiment="experiment-stage-1", **extra
):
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
        "unit": "cm2/d",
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


SCRIPT = b"print('analysis')\n"
REPORT = {
    "label": "exploratory",
    "conclusion": "uncertain",
    "conclusion_texts": {"en": "uncertain", "zh": "不确定"},
    "estimate": {"estimable": False, "effect": 0.0, "blocks": 1, "p_value": None},
    "reasons": [],
    "limitations": ["one tent"],
    "unresolved": [],
    "next_round": "repeat",
}


def publish(bench, round_id: str, body: dict | None = None, name: str = "report.json"):
    """A research report artifact for the round, written where the agents write theirs."""
    import json

    from growbridge.archive.ids import file_digest, new_id
    from growbridge.archive.models import Artifact

    path = bench.archive.root.parent / "agent_work" / "reports" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(REPORT if body is None else body), encoding="utf-8")
    artifact = Artifact(
        id=new_id("artifact"),
        task_id="task-1",
        kind="research_report",
        path=str(path),
        sha256=file_digest(path),
        label="exploratory",
    )
    bench.archive.add_artifact(artifact)
    bench.workflow.store.update_round(round_id, report_artifact_id=artifact.id)
    return artifact, path


def analysed(bench, snap, outputs: dict[str, bytes] | None = None):
    """One run of the frozen script on the snapshot, with files written to its outputs."""
    protocol = bench.workflow.store.latest_protocol("protocol-1", bench.project_id)
    bench.runner.freeze_analysis(protocol, SCRIPT, "alice")
    script = bench.tmp_path / "analysis.py"
    script.write_bytes(SCRIPT)
    directory = bench.archive.root / "snapshots" / snap.id
    run = bench.runner.run(protocol, snap, directory, script)
    for name, data in (outputs or {"result.csv": b"effect\n0.1\n"}).items():
        (bench.tmp_path / "analysis" / run.id / "out" / name).write_bytes(data)
    return run


def full_round(bench):
    """A frozen round with a published report and one analysis run."""
    round_id, snap = frozen_round(bench)
    artifact, path = publish(bench, round_id)
    run = analysed(bench, snap)
    return round_id, snap, artifact, path, run
