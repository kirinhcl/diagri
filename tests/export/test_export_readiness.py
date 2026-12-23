"""Which rounds can be exported, and which snapshots a round froze."""

import pytest
from export_support import frozen_round, measurement, snapshot_of, started

from growbridge.archive import snapshot as snapshots
from growbridge.export.readiness import (
    ExportState,
    StageLabel,
    check_exportable,
    export_state,
    round_snapshots,
)
from growbridge.ports import Denied
from growbridge.sim.clock import START
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow.states import StageState


def seed_stages(bench, count: int) -> None:
    """The bench's project and round, under a protocol of ``count`` stages: a round takes one
    run sheet for each."""
    bench.project_id = bench.workflow.create_project("lettuce light series", bench.designer)
    protocol = make_protocol(
        project_id=bench.project_id,
        stages=("vegetative", "flowering", "ripening")[:count],
        variables=("canopy_area_growth", "height", "yield_g"),
    )
    bench.workflow.save_protocol(protocol, bench.designer)
    bench.round_id = bench.workflow.create_round(bench.project_id, protocol.id, bench.designer)


def test_no_snapshot_is_not_ready(bench):
    round_id = bench.seed_round()
    state = export_state(bench.workflow.store, bench.archive, round_id)
    assert state == ExportState(ready=False, reason="export_not_ready")
    with pytest.raises(Denied) as caught:
        check_exportable(bench.workflow.store, bench.archive, round_id)
    assert caught.value.reason == "export_not_ready"


def test_snapshot_set_is_ready_without_verifying(bench, monkeypatch):
    round_id, _ = frozen_round(bench)

    def refuse(*args):
        raise AssertionError("export_state must not hash snapshots")

    monkeypatch.setattr(snapshots, "verify", refuse)
    assert export_state(bench.workflow.store, bench.archive, round_id) == ExportState(
        ready=True, reason=None
    )


def test_no_archive_is_not_ready(bench):
    round_id, _ = frozen_round(bench)
    state = export_state(bench.workflow.store, None, round_id)
    assert state == ExportState(ready=False, reason="archive_not_mounted")


def test_invalidated_snapshot_is_not_ready(bench):
    round_id, snap = frozen_round(bench)
    bench.archive.mark_dependents_invalid("m1")
    state = export_state(bench.workflow.store, bench.archive, round_id)
    assert state == ExportState(ready=False, reason="snapshot_invalidated")
    with pytest.raises(Denied) as caught:
        check_exportable(bench.workflow.store, bench.archive, round_id)
    assert caught.value.reason == "snapshot_invalidated"


def test_check_exportable_refuses_a_changed_file(bench):
    round_id, snap = frozen_round(bench)
    assert check_exportable(bench.workflow.store, bench.archive, round_id) == snap.id
    name = next(iter(snap.files))
    (bench.archive.root / "snapshots" / snap.id / name).write_text("changed\n")
    with pytest.raises(Denied) as caught:
        check_exportable(bench.workflow.store, bench.archive, round_id)
    assert caught.value.reason == "snapshot_fails_verification"


def test_two_stage_round_collects_both_snapshots(bench):
    seed_stages(bench, 2)
    round_id, first = frozen_round(bench)
    bench.pending("stage-2")
    started(bench, "stage-2", START + 100)
    second = snapshot_of(
        bench,
        [measurement(number=2, experiment="experiment-stage-2")],
        experiment="experiment-stage-2",
        start=START + 100,
    )
    found = round_snapshots(bench.workflow.store, bench.archive, round_id)
    assert found.included == (
        (StageLabel(1, "vegetative", 1), first),
        (StageLabel(2, "flowering", 2), second),
    )
    assert found.skipped == ()


@pytest.mark.parametrize(
    ("spoiled", "label"),
    [
        ((), StageLabel(1, "vegetative")),  # both sheets stand for it: which one is not certain
        (("stage-2",), StageLabel()),
        (("stage-1", "stage-2"), StageLabel()),
    ],
)
def test_a_snapshot_no_window_matches_is_named_only_when_its_sheets_agree(bench, spoiled, label):
    seed_stages(bench, 2)
    round_id, first = frozen_round(bench)
    store = bench.workflow.store
    store.update_stage(store.stage("stage-1"), state=StageState.STOPPED, started_at=START + 5)
    bench.pending("stage-2")
    store.update_stage(store.stage("stage-2"), experiment_id="experiment-stage-1")
    for stage_id in spoiled:
        store.db.execute(
            "UPDATE wf_stages SET protocol_stage = NULL WHERE stage_id = ?", (stage_id,)
        )

    found = round_snapshots(store, bench.archive, round_id)

    assert found.included == ((label, first),)


def test_older_freeze_of_same_stage_is_replaced_by_newer(bench):
    round_id, older = frozen_round(bench)
    newer = snapshot_of(bench, [measurement(number=3)])
    found = round_snapshots(bench.workflow.store, bench.archive, round_id)
    assert [s.id for _, s in found.included] == [older.id]  # the round's own snapshot stays
    bench.workflow.store.update_round(round_id, snapshot_id=None)
    found = round_snapshots(bench.workflow.store, bench.archive, round_id)
    assert [s.id for _, s in found.included] == [newer.id]


def test_a_newer_freeze_that_fails_verification_is_skipped(bench):
    round_id, first = frozen_round(bench)
    bench.workflow.store.update_round(round_id, snapshot_id=None)
    broken = snapshot_of(bench, [measurement(number=4)])
    name = next(iter(broken.files))
    (bench.archive.root / "snapshots" / broken.id / name).write_text("changed\n")
    found = round_snapshots(bench.workflow.store, bench.archive, round_id)
    assert [s.id for _, s in found.included] == [first.id]
    assert found.skipped == ((broken.id, "snapshot_fails_verification"),)


def test_a_started_stage_with_only_an_incomplete_freeze_is_named(bench):
    seed_stages(bench, 2)
    round_id, first = frozen_round(bench)
    bench.pending("stage-2")
    started(bench, "stage-2", START + 100)
    thin = snapshot_of(
        bench, [], experiment="experiment-stage-2", start=START + 100, complete=False
    )
    found = round_snapshots(bench.workflow.store, bench.archive, round_id)
    assert [(n.stage_index, s.id) for n, s in found.included] == [(1, first.id)]
    assert found.unfrozen == (StageLabel(2, "flowering", 2),)
    assert (thin.id, "snapshot_not_complete") in found.skipped


def test_stage_numbers_count_every_stage_of_the_round(bench):
    seed_stages(bench, 3)
    round_id, first = frozen_round(bench)
    bench.pending("stage-2")  # never started
    bench.pending("stage-3")
    started(bench, "stage-3", START + 200)
    third = snapshot_of(
        bench,
        [measurement(number=5, experiment="experiment-stage-3")],
        experiment="experiment-stage-3",
        start=START + 200,
    )
    found = round_snapshots(bench.workflow.store, bench.archive, round_id)
    assert [(n.stage_index, s.id) for n, s in found.included] == [(1, first.id), (3, third.id)]
    assert found.unfrozen == ()


def test_a_newer_freeze_beside_the_round_snapshot_is_listed(bench):
    round_id, own = frozen_round(bench)
    newer = snapshot_of(bench, [measurement(number=6)])
    found = round_snapshots(bench.workflow.store, bench.archive, round_id)
    assert [s.id for _, s in found.included] == [own.id]
    assert found.skipped == ((newer.id, "newer_freeze_not_used"),)
