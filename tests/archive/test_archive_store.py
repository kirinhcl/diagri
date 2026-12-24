import shutil
import sqlite3
import threading
import time

import pytest
from archive_helpers import ListSource, raw

from growbridge.archive.db import Database, is_busy
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Artifact,
    Channel,
    EvidenceCard,
    ManualMeasurement,
    RightKind,
    SampleRecord,
    Snapshot,
)
from growbridge.archive.store import STEPS, Archive
from growbridge.ports import WHOLE_FILE
from growbridge.sim.clock import START


def ingest(archive, source, device, limit=500) -> int:
    """One batch, as the archive step takes it."""
    return archive.ingest(source.read_after(archive.progress.reached(source), limit), device)


def cursors(archive) -> dict[str, int]:
    rows = archive.db.query("SELECT device_id, cursor FROM ingest_cursor")
    return {row["device_id"]: row["cursor"] for row in rows}


def test_ingest_gives_each_sample_to_the_device_and_stage_of_its_own_row(archive):
    """One batch, from three devices; the clock was set back in between."""
    source = ListSource(
        [
            raw(1, START, "a", "exp-1", "veg"),
            raw(2, START + 100, "b", "exp-2", "bloom"),
            raw(3, START - 50, "a", None, None),
            raw(4, START - 40, "unknown", None, None),
            raw(5, START - 30, "a", "exp-1", "veg"),
        ]
    )

    assert ingest(archive, source, "a") == 5

    rows = archive.db.query("SELECT id, body FROM samples ORDER BY rowid")
    records = [SampleRecord.model_validate_json(row["body"]) for row in rows]
    assert [(r.id, r.device_id, r.experiment_id, r.stage_id) for r in records] == [
        ("a:1", "a", "exp-1", "veg"),
        ("b:2", "b", "exp-2", "bloom"),
        ("a:3", "a", None, None),
        ("unknown:4", "unknown", None, None),
        ("a:5", "a", "exp-1", "veg"),
    ]
    assert ingest(archive, source, "b") == 0


def test_progress_is_one_for_all_devices_and_noted_for_each_in_use(archive):
    rows = [raw(i, START + i, "b" if i < 6 else "c") for i in range(1, 7)]
    archive.ingest(rows[:4], "b")
    archive.db.execute("INSERT INTO ingest_cursor VALUES('a', 2)")
    source = ListSource(rows)
    assert archive.cursor(source) == 4

    assert ingest(archive, source, "a") == 2

    assert [s.id for s in archive.samples("exp-1")] == ["b:1", "b:2", "b:3", "b:4", "b:5", "c:6"]
    assert cursors(archive) == {"a": 6, "b": 6, "c": 6, WHOLE_FILE: 6}
    assert archive.cursor(source) == 6


def sample(id="d:1", at=START, **fields):
    base = dict(
        id=id,
        experiment_id="exp-1",
        stage_id="veg",
        device_id="d",
        captured_at=at,
        received_at=at,
        clock_synced=True,
        data={"t": 24.5},
    )
    return SampleRecord(**{**base, **fields})


def action(state=ActionState.PENDING, request_id="r1", **fields):
    base = dict(
        request_id=request_id,
        state=state,
        channel=Channel.LIGHT,
        planned_level=50,
        right_number=1,
        right_kind=RightKind.STAGE,
        trigger="schedule",
        created_at=START,
        experiment_id="exp-1",
    )
    return ActionRecord(**{**base, **fields})


def measurement(id="m1", value=12.5, **fields):
    base = dict(
        id=id,
        experiment_id="exp-1",
        batch="b1",
        plant_id="p1",
        layout_version="L1",
        measured_at=START,
        position="top",
        method="ruler",
        metric="height",
        value=value,
        unit="cm",
        operator="alice",
    )
    return ManualMeasurement(**{**base, **fields})


def snapshot(id="snap-1"):
    return Snapshot(
        id=id,
        experiment_id="exp-1",
        version=1,
        created_at=START,
        manifest_sha256="0" * 64,
        complete=True,
        coverage=1.0,
    )


def test_ingest_stores_records_with_stable_ids(archive):
    source = ListSource([raw(1, START), raw(2, START + 10)])

    assert ingest(archive, source, "d") == 2

    stored = archive.samples("exp-1")
    assert [s.id for s in stored] == ["d:1", "d:2"]
    assert stored[0].stage_id == "veg"
    assert archive.cursor(source) == 2


def test_ingest_resumes_after_restart_without_loss_or_duplicates(db, tmp_path, clock):
    source = ListSource([raw(i, START + i) for i in range(1, 6)])
    first = Archive(db, tmp_path / "a", clock)
    assert ingest(first, source, "d", limit=3) == 3

    restarted = Archive(db, tmp_path / "a", clock)
    assert restarted.cursor(source) == 3
    assert ingest(restarted, source, "d", limit=3) == 2

    assert [s.id for s in restarted.samples("exp-1")] == [f"d:{i}" for i in range(1, 6)]
    assert ingest(restarted, source, "d") == 0


def test_ingest_replay_of_stored_records_is_deduplicated(archive):
    source = ListSource([raw(1, START), raw(2, START + 1)])
    ingest(archive, source, "d")
    archive.db.execute("UPDATE ingest_cursor SET cursor = 0")  # progress record lost

    assert ingest(archive, source, "d") == 0

    assert len(archive.samples("exp-1")) == 2
    assert archive.cursor(source) == 2


def test_ingest_failure_keeps_records_and_cursor_together(archive):
    archive.append_sample(sample("d:2", START + 1, data={"t": 99.0}))  # conflicts with cursor 2
    source = ListSource([raw(1, START), raw(2, START + 1)])

    with pytest.raises(ValueError):
        ingest(archive, source, "d")

    assert archive.cursor(source) == 0
    assert [s.id for s in archive.samples("exp-1")] == ["d:2"]


def test_ingest_does_not_wait_for_a_lock_and_stores_everything_afterwards(archive):
    source = ListSource([raw(i, START + i) for i in range(1, 6)])
    ingest(archive, source, "d", limit=2)
    blocker = sqlite3.connect(archive.db.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()

    with pytest.raises(sqlite3.OperationalError) as caught:
        ingest(archive, source, "d")

    assert time.monotonic() - started < 2.0  # waiting for the lock takes 5 s
    assert is_busy(caught.value)
    assert archive.cursor(source) == 2
    assert [s.id for s in archive.samples("exp-1")] == ["d:1", "d:2"]
    blocker.close()
    assert ingest(archive, source, "d") == 3
    assert [s.id for s in archive.samples("exp-1")] == [f"d:{i}" for i in range(1, 6)]
    assert archive.cursor(source) == 5


def test_a_thread_noting_snapshot_samples_keeps_no_reader_waiting(archive):
    blocker = sqlite3.connect(archive.db.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    thread = threading.Thread(target=archive.add_snapshot_samples, args=("snap-1", ["d:1", "d:2"]))
    thread.start()
    time.sleep(0.2)  # the thread waits for the lock now
    started = time.monotonic()

    assert archive.cursor(ListSource([])) == 0

    assert time.monotonic() - started < 2.0  # waiting for the lock takes 5 s
    assert thread.is_alive()
    blocker.close()
    thread.join(20)
    noted = archive.db.query("SELECT * FROM snapshot_records")
    assert [tuple(row) for row in noted] == [("snap-1", "d:1"), ("snap-1", "d:2")]


def test_a_crash_while_a_batch_is_written_leaves_none_of_it(archive, tmp_path, clock, monkeypatch):
    """The files as a crash would leave them, copied before the batch is committed."""
    source = ListSource([raw(i, START + i) for i in range(1, 6)])
    ingest(archive, source, "d", limit=2)
    crashed = tmp_path / "crashed.db"

    def copy_the_files():
        for suffix in ("", "-wal"):
            shutil.copy(archive.db.path + suffix, str(crashed) + suffix)

    monkeypatch.setattr(archive, "_touch", copy_the_files)
    ingest(archive, source, "d")

    db = Database(crashed)
    try:
        restarted = Archive(db, tmp_path / "b", clock)
        assert restarted.cursor(source) == 2
        assert [s.id for s in restarted.samples("exp-1")] == ["d:1", "d:2"]
        assert ingest(restarted, source, "d") == 3
        assert [s.id for s in restarted.samples("exp-1")] == [f"d:{i}" for i in range(1, 6)]
    finally:
        db.close()


def test_samples_filter_by_experiment_and_time_window(archive):
    archive.append_sample(sample("d:1", START))
    archive.append_sample(sample("d:2", START + 100))
    archive.append_sample(sample("d:3", START + 200, experiment_id="exp-2"))

    assert [s.id for s in archive.samples("exp-1", START + 50, START + 150)] == ["d:2"]
    assert [s.id for s in archive.samples("exp-1", end=START + 100)] == ["d:1", "d:2"]


def test_sample_without_capture_time_is_ordered_by_receive_time(archive):
    archive.append_sample(sample("d:1", START + 5, captured_at=None))

    assert archive.samples("exp-1", START, START + 10)[0].captured_at is None


def test_append_sample_is_idempotent_but_rejects_conflicting_rewrite(archive):
    archive.append_sample(sample())
    archive.append_sample(sample())

    assert len(archive.samples("exp-1")) == 1
    with pytest.raises(ValueError):
        archive.append_sample(sample(data={"t": 99.0}))


def test_every_action_state_change_appends_a_row(archive):
    archive.append_action(action(ActionState.PENDING))
    archive.append_action(action(ActionState.MAYBE_SENT))
    archive.append_action(action(ActionState.CONFIRMED))
    archive.append_action(action(request_id="r2", experiment_id="exp-2"))

    states = [a.state for a in archive.actions("exp-1")]
    assert states == [ActionState.PENDING, ActionState.MAYBE_SENT, ActionState.CONFIRMED]
    assert len(archive.actions()) == 4


def test_the_last_action_is_the_row_stored_last(archive):
    at = action().created_at
    assert archive.last_action("r1", at) is None
    archive.append_action(action(ActionState.PENDING))
    archive.append_action(action(ActionState.CONFIRMED))
    archive.append_action(action(request_id="r2"))

    assert archive.last_action("r1", at) == action(ActionState.CONFIRMED)

    archive.db.execute("UPDATE actions SET body = '{}' WHERE seq = 2")
    assert archive.last_action("r1", at) is None  # one that cannot be read counts as missing


def test_two_actions_with_one_request_id_have_a_last_row_each(archive):
    first = action(created_at=START + 0.1 + 0.2)  # a time that is not a round number
    second = action(ActionState.VOID, created_at=START + 60)
    archive.append_action(first)
    archive.append_action(second)

    assert archive.last_action("r1", first.created_at) == first
    assert archive.last_action("r1", second.created_at) == second
    assert archive.last_action("r1", START + 30) is None
    assert archive.last_action("r1") == second


def test_the_last_action_is_found_through_the_index(archive, monkeypatch):
    asked = []
    real = archive.db.one
    monkeypatch.setattr(archive.db, "one", lambda *call: asked.append(call) or real(*call))
    archive.last_action("r1", START)

    ((sql, values),) = asked
    (step,) = archive.db.query(f"EXPLAIN QUERY PLAN {sql}", values)
    assert step["detail"].startswith("SEARCH actions USING INDEX actions_by_request")


def test_an_action_record_does_not_wait_for_a_locked_archive(archive):
    blocker = sqlite3.connect(archive.db.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:
            archive.append_action(action())
        assert is_busy(caught.value) and time.monotonic() - started < 2.0
    finally:
        blocker.close()
    archive.append_action(action())
    assert len(archive.actions()) == 1


def test_a_full_disk_leaves_the_connection_usable(archive):
    pages = archive.db.one("PRAGMA page_count")[0]
    archive.db.execute(f"PRAGMA max_page_count = {pages}")
    with pytest.raises(sqlite3.OperationalError):
        for index in range(1000):
            archive.append_action(action(request_id=f"full-{index}", error="x" * 2000))
    stored = len(archive.actions())
    assert archive.db.depth == 0
    archive.db.execute(f"PRAGMA max_page_count = {pages + 1000}")

    archive.append_action(action(request_id="after"))

    assert len(archive.actions()) == stored + 1


def test_an_archive_from_before_the_action_index_gets_it(archive, clock):
    archive.append_action(action())
    archive.db.execute("DROP INDEX actions_by_request")
    step = next(index for index, text in enumerate(STEPS) if "actions_by_request" in text)
    archive.db.execute("DELETE FROM schema_steps WHERE namespace = 'archive' AND step = ?", (step,))

    again = Archive(archive.db, archive.root, clock)

    plan = again.db.query(
        "EXPLAIN QUERY PLAN SELECT body FROM actions WHERE request_id = 'r1' ORDER BY seq DESC"
    )
    assert "actions_by_request" in plan[0]["detail"]
    assert again.last_action("r1", START) == action()


def test_correction_is_a_new_record_and_original_is_unchanged(archive):
    archive.add_measurement(measurement("m1", 12.5))
    archive.add_measurement(measurement("m2", 13.5, corrects="m1"))

    assert [m.id for m in archive.measurements("exp-1")] == ["m2"]
    everything = archive.measurements("exp-1", include_corrected=True)
    assert [m.id for m in everything] == ["m1", "m2"]
    assert everything[0].value == 12.5


def test_correcting_unknown_measurement_is_rejected(archive):
    with pytest.raises(ValueError):
        archive.add_measurement(measurement("m2", corrects="missing"))


def test_evidence_and_artifacts_round_trip(archive):
    card = EvidenceCard(id="e1", source_class="paper", citation="X 2020", claim="more light")
    archive.add_evidence(card)
    artifact = Artifact(
        id="a1", task_id="t1", kind="report", path="r.md", sha256="0" * 64, label="exploratory"
    )
    archive.add_artifact(artifact)

    assert archive.evidence(("e1",)) == (card,)
    assert archive.evidence() == (card,)
    assert archive.evidence(("zzz",)) == ()
    assert archive.artifact("a1") == artifact
    assert archive.artifact("nope") is None
    assert archive.artifacts("t1") == (artifact,)
    assert archive.artifacts("other") == ()


def test_interventions_are_recorded_with_operator(archive):
    new_id = archive.record_intervention("exp-1", "veg", "water", {"ml": 200}, "alice")

    rows = archive.interventions("exp-1")
    assert [r["id"] for r in rows] == [new_id]
    assert rows[0]["detail"] == {"ml": 200}
    assert rows[0]["operator"] == "alice"
    assert archive.interventions("exp-2") == ()


def test_last_write_at_tracks_clock(archive, clock):
    assert archive.last_write_at() is None

    clock.advance(30)
    archive.append_sample(sample())

    assert archive.last_write_at() == clock.now()


def test_mark_dependents_invalid_flags_snapshots_and_artifacts(archive):
    archive.append_sample(sample("d:1"))
    archive.save_snapshot(snapshot("snap-1"), ["d:1"])
    archive.add_artifact(
        Artifact(
            id="a1",
            task_id="t1",
            kind="fig",
            path="f.png",
            sha256="1" * 64,
            label="exploratory",
            snapshot_id="snap-1",
        )
    )

    assert archive.mark_dependents_invalid("d:1") == ("a1", "snap-1")
    assert archive.mark_dependents_invalid("d:1") == ("a1", "snap-1")
    assert archive.is_invalid("a1") and archive.is_invalid("snap-1")
    assert archive.mark_dependents_invalid("unrelated") == ()


def test_correcting_a_measurement_invalidates_dependents(archive):
    archive.add_measurement(measurement("m1"))
    archive.save_snapshot(snapshot("snap-1"), ["m1"])

    archive.add_measurement(measurement("m2", 14.0, corrects="m1"))

    assert archive.is_invalid("snap-1")


def test_snapshots_are_listed_per_experiment_by_version(archive):
    archive.save_snapshot(snapshot("snap-1"), [])
    archive.save_snapshot(snapshot("snap-2").model_copy(update={"version": 2}), [])

    assert [s.id for s in archive.snapshots("exp-1")] == ["snap-1", "snap-2"]
    assert archive.snapshot("snap-2").version == 2
    assert archive.snapshot("missing") is None


def test_records_survive_reopening_the_database(tmp_path, clock):
    path = tmp_path / "x.db"
    first = Database(path)
    Archive(first, tmp_path / "a", clock).append_sample(sample())
    first.close()

    second = Database(path)
    try:
        assert len(Archive(second, tmp_path / "a", clock).samples("exp-1")) == 1
    finally:
        second.close()
