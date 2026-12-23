import pytest
from dataset_support import EXPERIMENT, build_fixture, read_rows

from growbridge.archive import snapshot as snap
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    ManualMeasurement,
    RightKind,
    SampleRecord,
)
from growbridge.dataset.build import build_dataset
from growbridge.dataset.source import ExportRefused, SnapshotData, read_snapshot
from growbridge.sim.clock import START
from growbridge.vocab import packaged_catalog


@pytest.fixture
def frozen(archive, clock):
    for i in range(10):
        archive.append_sample(
            SampleRecord(
                id=f"d:{i}",
                experiment_id="exp-1",
                stage_id="veg",
                device_id="d",
                captured_at=START + i * 60,
                received_at=START + i * 60,
                clock_synced=True,
                data={"sensor": {"temperature": 24.0}},
            )
        )
    archive.add_measurement(
        ManualMeasurement(
            id="m1",
            experiment_id="exp-1",
            batch="batch-1",
            plant_id="p1",
            layout_version="L1",
            measured_at=START + 5,
            position="top",
            method="ruler",
            metric="height",
            value=3.0,
            unit="cm",
            operator="alice",
        )
    )
    return snap.freeze(archive, "exp-1", clock, START, START + 600, 60, 90)


def test_reads_a_frozen_snapshot(archive, frozen):
    data = read_snapshot(archive, frozen.id)

    assert isinstance(data, SnapshotData)
    assert data.snapshot.id == frozen.id
    assert [s.id for s in data.samples] == [f"d:{i}" for i in range(10)]
    assert list(data.samples_untrusted) == []
    assert [m.id for m in data.measurements] == ["m1"]
    assert data.catalog_record["version"] == packaged_catalog().version  # what freeze recorded
    assert data.manifest["files"] == frozen.files
    assert data.frozen_periods == () and data.interventions == ()


@pytest.mark.parametrize("char", ["\u2028", "\u2029", "\u0085"], ids=ascii)
def test_text_holding_a_unicode_line_separator_is_read_and_exported_whole(
    archive, clock, monkeypatch, char
):
    text = f"before{char}after"
    archive.add_measurement(
        ManualMeasurement(
            id="m-separator",
            experiment_id=EXPERIMENT,
            batch="batch-1",
            plant_id=text,
            layout_version="layout-1",
            measured_at=START + 100,
            position="tent-1",
            method="top-view image",
            metric="canopy_area_growth",
            value=1.5,
            unit="cm2/d",
            operator="Bo Chen",
        )
    )
    archive.append_action(
        ActionRecord(
            request_id="req-separator",
            state=ActionState.FAILED,
            channel=Channel.LIGHT,
            planned_level=40,
            right_number=1,
            right_kind=RightKind.MANUAL,
            trigger="manual",
            created_at=START + 100,
            experiment_id=EXPERIMENT,
            error=text,
        )
    )
    archive.record_intervention(EXPERIMENT, None, "pruning", {"note": text}, None)

    inputs = build_fixture(archive, clock, monkeypatch)  # freezes and reads the snapshot back

    data = inputs.data
    assert text in {m.plant_id for m in data.measurements}
    assert text in {a.error for a in data.actions}
    assert text in {i["detail"].get("note") for i in data.interventions}
    exported = read_rows(build_dataset(inputs)["measurements.csv"])
    assert text in {row["plant_id"] for row in exported}


def test_unknown_snapshot_is_refused(archive):
    with pytest.raises(ExportRefused, match="snap-missing"):
        read_snapshot(archive, "snap-missing")


def test_tampered_snapshot_is_refused(archive, frozen):
    path = archive.root / "snapshots" / frozen.id / "samples.jsonl"
    with path.open("ab") as handle:
        handle.write(b" ")

    with pytest.raises(ExportRefused, match="verif"):
        read_snapshot(archive, frozen.id)


def test_snapshot_without_catalog_is_refused(archive, frozen, monkeypatch):
    files = {k: v for k, v in frozen.files.items() if k != snap.CATALOG_FILE}
    monkeypatch.setattr(archive, "snapshot", lambda _id: frozen.model_copy(update={"files": files}))
    monkeypatch.setattr(snap, "verify", lambda *_: True)

    with pytest.raises(ExportRefused, match="catalog.json"):
        read_snapshot(archive, frozen.id)
