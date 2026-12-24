"""The calibration store: rows are added, never changed; only a run's end is filled in."""

import pytest
from calibration_records import (
    DEVICE,
    HOUSE,
    T0,
    light_steps,
    new_run,
    pump_entry,
    pump_series,
    store_steps,
)
from pydantic import ValidationError

from growbridge.archive.db import Database
from growbridge.calibration.models import Mark
from growbridge.calibration.settle import light_data
from growbridge.calibration.store import CalibrationStore


@pytest.fixture
def store(db, clock):
    return CalibrationStore(db, clock)


def mark(reason="lamp_moved", **changes):
    fields = {"greenhouse_id": HOUSE, "device_id": DEVICE, "reason": reason, "operator": "ana"}
    return Mark(**(fields | {"at": T0} | changes))


def draft(store, run, **changes):
    data = light_data(light_steps(run.run_id))
    fields = {"data": data, "measured_at": T0, "constants": {}, "steps": (0, 1)}
    return store.add_result(run.run_id, **(fields | changes))


def test_tables_exist_only_once_the_store_is_opened(db, clock):
    sql = "SELECT COUNT(*) AS n FROM sqlite_master WHERE name LIKE 'calibration%'"
    assert db.one(sql)["n"] == 0
    CalibrationStore(db, clock)
    CalibrationStore(db, clock)
    assert db.one(sql + " AND type = 'table'")["n"] == 5


def test_a_run_keeps_what_it_started_with_and_ends_once(store, clock):
    run = store.start_run(new_run())
    assert (run.status, run.started_at, run.ended_at) == ("running", clock.now(), None)
    assert store.run(run.run_id) == run
    clock.advance(60)
    ended = store.end_run(run.run_id, "stopped", "too_warm")
    assert (ended.status, ended.stop_reason, ended.ended_at) == ("stopped", "too_warm", clock.now())
    same = {"status", "stop_reason", "ended_at"}
    assert ended.model_dump(exclude=same) == run.model_dump(exclude=same)
    with pytest.raises(ValueError, match="ended"):
        store.end_run(run.run_id, "finished")
    assert store.run(run.run_id) == ended
    assert store.runs(DEVICE) == (ended,)


def test_only_a_stopped_run_has_a_reason(store):
    run = store.start_run(new_run())
    with pytest.raises(ValueError, match="reason"):
        store.end_run(run.run_id, "stopped")
    with pytest.raises(ValueError, match="reason"):
        store.end_run(run.run_id, "finished", "operator")
    with pytest.raises(KeyError):
        store.end_run("nothing", "finished")


@pytest.mark.parametrize(
    "parts, changes",
    [
        ((), {"parts": ()}),
        (("light", "light"), {}),
        (("light", "pump"), {}),
        (("light",), {"empty_confirmed": False}),
        (("light",), {"sensor_position": "  "}),
        (("light",), {"pump_seconds": (2.5, 5.0)}),
        (("pump",), {"pump_seconds": None}),
        (("pump",), {"pump_seconds": (5.0, 5.0)}),
    ],
)
def test_a_run_that_could_not_be_read_later_is_refused(parts, changes):
    with pytest.raises(ValidationError):
        new_run(*parts, **changes)


def test_steps_are_stored_once_in_two_rows(store):
    run = store.start_run(new_run())
    step = light_steps(run.run_id)[0]
    with pytest.raises(ValueError, match="not planned"):
        store.finish_step(step.done)
    store.plan_step(step.plan)
    assert store.steps(run.run_id)[0].done is None
    store.plan_step(step.plan)  # the next tick tries again after a lock
    store.finish_step(step.done)
    store.finish_step(step.done)
    assert store.steps(run.run_id) == (step,)
    with pytest.raises(ValueError, match="different"):
        store.plan_step(step.plan.model_copy(update={"light": 50}))
    with pytest.raises(ValueError, match="different"):
        store.finish_step(step.done.model_copy(update={"confirmed_at": 1.0}))
    assert store.steps(run.run_id) == (step,)
    assert store.steps(run.run_id, "exhaust") == ()


def test_an_ended_run_takes_no_more_rows(store):
    run = store.start_run(new_run("light"))
    steps = light_steps(run.run_id)
    store_steps(store, steps[:1])
    store.plan_step(steps[1].plan)
    store.end_run(run.run_id, "stopped", "operator")
    with pytest.raises(ValueError, match="ended"):
        store.plan_step(steps[2].plan)
    with pytest.raises(ValueError, match="ended"):
        store.finish_step(steps[1].done)


def test_a_step_belongs_to_a_part_of_its_run(store):
    run = store.start_run(new_run("exhaust"))
    with pytest.raises(ValueError, match="part"):
        store.plan_step(light_steps(run.run_id)[0].plan)


# --- pump -----------------------------------------------------------------------------------------


def test_a_correction_is_a_new_row(store):
    run = store.start_run(new_run("pump"))
    first = pump_entry(0, 2.5, 20.0, run.run_id)
    store.add_pump_entry(first)
    fixed = pump_entry(1, 2.5, 22.0, run.run_id, request_id="pump-0", corrects="entry-0")
    store.add_pump_entry(fixed)
    again = pump_entry(2, 2.5, 21.0, run.run_id, request_id="pump-0", corrects="entry-1")
    store.add_pump_entry(again)
    assert store.pump_entries(run.run_id) == (first, fixed, again)


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"request_id": "pump-0"}, "already"),  # that pump run has its amount
        ({"seconds": 4.0}, "duration"),
        ({"corrects": "entry-7"}, "unknown"),
        ({"corrects": "entry-0"}, "another pump run"),
        ({"corrects": "entry-0", "request_id": "pump-0", "ran_seconds": 9.0}, "another pump run"),
        ({"corrects": "entry-1", "request_id": "pump-1"}, "already"),  # corrected before
        ({"entry_id": "entry-0"}, "already"),
    ],
)
def test_an_entry_that_does_not_fit_is_refused(store, changes, message):
    run = store.start_run(new_run("pump"))
    store.add_pump_entry(pump_entry(0, 2.5, 20.0, run.run_id))
    store.add_pump_entry(pump_entry(1, 2.5, 20.0, run.run_id))
    fix = pump_entry(2, 2.5, 21.0, run.run_id, request_id="pump-1", corrects="entry-1")
    store.add_pump_entry(fix)
    before = store.pump_entries(run.run_id)
    with pytest.raises(ValueError, match=message):
        store.add_pump_entry(pump_entry(5, 2.5, 21.0, run.run_id).model_copy(update=changes))
    assert store.pump_entries(run.run_id) == before


def test_a_pump_run_counts_in_one_series_only(store):
    for number in range(2):
        run = store.start_run(new_run("pump"))
        entry = pump_entry(0, 2.5, 20.0, run.run_id, entry_id=f"entry-{number}")
        if number == 0:
            store.add_pump_entry(entry)
            continue
        with pytest.raises(ValueError, match="already"):
            store.add_pump_entry(entry)


def test_a_finished_series_takes_no_correction(store):
    """Its result would go on showing the old amount."""
    run = store.start_run(new_run("pump"))
    for entry in pump_series(run.run_id):
        store.add_pump_entry(entry)
    store.end_run(run.run_id, "finished")
    fix = pump_entry(9, 5.0, 60.0, run.run_id, request_id="pump-5", corrects="entry-5")
    with pytest.raises(ValueError, match="ended"):
        store.add_pump_entry(fix)


@pytest.mark.parametrize("ml", [0.0, -1.0, 5000.1, float("nan"), float("inf")])
def test_an_impossible_amount_is_refused(ml):
    with pytest.raises(ValidationError):
        pump_entry(0, 2.5, ml)


# --- results and marks ----------------------------------------------------------------------------


def test_versions_rise_and_an_old_one_never_changes(store, db):
    first = draft(store, store.start_run(new_run("light")))
    before = db.query("SELECT * FROM calibration_results")
    second = draft(store, store.start_run(new_run("light", sensor_position="corner")))
    assert (first.version, first.supersedes) == (1, None)
    assert (second.version, second.supersedes) == (2, 1)
    assert store.results(DEVICE, "light") == (first, second)
    assert store.latest(DEVICE, "light") == second
    assert tuple(db.query("SELECT * FROM calibration_results")[0]) == tuple(before[0])
    other = draft(store, store.start_run(new_run("light", device_id="AC5-2")))
    assert other.version == 1
    assert store.latest(DEVICE, "exhaust") is None


def test_a_run_gives_one_result_for_a_part(store):
    run = store.start_run(new_run("light"))
    first = draft(store, run)
    assert draft(store, run) == first  # tried again after a lock
    with pytest.raises(ValueError, match="different"):
        draft(store, run, measured_at=T0 + 1)
    assert store.results(DEVICE, "light") == (first,)


def test_a_result_takes_its_place_and_time_from_its_run(store):
    run = store.start_run(new_run("light"))
    result = draft(store, run)
    assert (result.greenhouse_id, result.device_id) == (HOUSE, DEVICE)
    assert result.sensor_position == run.sensor_position
    assert result.capabilities_version == "cap-1"
    pump = store.start_run(new_run("pump"))
    with pytest.raises(ValueError, match="part"):
        draft(store, pump)


def test_marks_are_kept_in_order_and_a_run_knows_those_before_it(store):
    first = store.add_mark(mark())
    assert store.start_run(new_run()).marks_before == first.seq
    second = store.add_mark(mark("pump_changed", note="new hose", at=T0 - 5))
    store.add_mark(mark(device_id="AC5-2"))
    assert store.marks(DEVICE) == (first, second)
    assert store.marks(DEVICE, after=first.seq) == (second,)


def test_everything_is_read_back_after_a_restart(store, db, clock):
    run = store.start_run(new_run("light"))
    steps = light_steps(run.run_id)
    store_steps(store, steps)
    result = draft(store, run)
    again = Database(db.path)
    try:
        reopened = CalibrationStore(again, clock)
        assert reopened.run(run.run_id) == run
        assert reopened.steps(run.run_id) == steps
        assert reopened.latest(DEVICE, "light") == result
    finally:
        again.close()
