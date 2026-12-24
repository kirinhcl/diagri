"""Results, when they are outdated, and what other parts of DiAGRI may read."""

import json
import sqlite3

import pytest
from calibration_records import (
    DEVICE,
    HOUSE,
    T0,
    exhaust_steps,
    light_steps,
    new_run,
    pump_entry,
    pump_series,
    store_steps,
)

from growbridge.archive.db import Database, is_busy
from growbridge.calibration.book import MAX_AGE_SECONDS, CalibrationBook, DeviceNow
from growbridge.calibration.convert import ml_for, ppfd_at
from growbridge.calibration.models import Mark, NoResult
from growbridge.calibration.settle import (
    CONSTANTS,
    EXHAUST_LEVELS,
    LIGHT_LEVELS,
    METHOD_VERSION,
    pump_data,
)
from growbridge.calibration.store import CalibrationStore

NOW = T0 + 20_000
NOT_MEASURED = {"status": "not_measured"}


@pytest.fixture
def store(db, clock):
    return CalibrationStore(db, clock)


@pytest.fixture
def houses():
    return {HOUSE: DeviceNow(DEVICE, "cap-1")}


@pytest.fixture
def book(store, houses):
    return CalibrationBook(store, houses.get)


def calibrate(store, book, *parts, **changes):
    """Whole runs of the given parts, recorded; the results by part."""
    results = {}
    for part in parts:
        run = store.start_run(new_run(part, **changes))
        if part == "pump":
            for entry in pump_series(run.run_id):
                fresh = {"entry_id": f"{run.run_id}-{entry.entry_id}"}
                fresh["request_id"] = f"{run.run_id}-{entry.request_id}"
                store.add_pump_entry(entry.model_copy(update=fresh))
        else:
            steps = light_steps if part == "light" else exhaust_steps
            store_steps(store, steps(run.run_id))
        results[part] = book.record(run.run_id, part)
        store.end_run(run.run_id, "finished")
    return results


def mark(reason, **changes):
    fields = {"greenhouse_id": HOUSE, "device_id": DEVICE, "reason": reason, "operator": "ana"}
    return Mark(**(fields | {"at": NOW} | changes))


def ranges(book, now=NOW, house=HOUSE):
    return book.ranges(house, now).model_dump(mode="json")


def reasons(book, now=NOW):
    found = ranges(book, now)
    return {part: found[part].get("reasons", []) for part in ("light", "exhaust", "pump")}


def test_a_result_says_how_it_was_measured(store, book):
    results = calibrate(store, book, "light", "exhaust", "pump")
    light, exhaust, pump = results["light"], results["exhaust"], results["pump"]
    assert light.method_version == METHOD_VERSION
    assert light.constants == CONSTANTS["light"]
    # the levels tried decide which gaps are not bridged
    assert store.latest(DEVICE, "light").constants["levels"] == LIGHT_LEVELS
    assert store.latest(DEVICE, "exhaust").constants["levels"] == EXHAUST_LEVELS
    assert light.steps == tuple(range(13))
    assert light.measured_at == store.steps(light.run_id)[-1].done.summary.window_end
    assert "sensor" in light.uncertainty_note
    assert light.conditions.plants is False
    assert (light.conditions.exhaust, light.conditions.fan) == (100, 3)
    assert (exhaust.conditions.light, exhaust.conditions.exhaust) == (100, None)
    assert "humidity" in exhaust.conditions.note
    assert (pump.conditions, pump.steps) == (None, ())
    assert pump.measured_at == max(e.at for e in store.pump_entries(pump.run_id))


def test_a_part_without_a_result_stores_none(store, book):
    run = store.start_run(new_run("light"))
    store_steps(store, light_steps(run.run_id)[:7])
    assert book.record(run.run_id, "light") == NoResult(reason="unfinished")
    assert store.latest(DEVICE, "light") is None
    assert ranges(book)["light"] == NOT_MEASURED


def test_ranges_have_the_shape_of_the_design(store, book):
    calibrate(store, book, "light")
    store.add_mark(mark("sensor_moved"))
    calibrate(store, book, "light", "exhaust")
    store.add_mark(mark("ventilation_changed"))
    found = ranges(book)
    assert found["greenhouse_id"] == HOUSE
    light = found["light"]
    assert set(light) == {"status", "version", "measured_at", "sensor_position", "points"}
    assert (light["status"], light["version"]) == ("current", 2)
    assert light["points"][1] == {"level": 20, "ppfd": 95.0, "uncertainty": 0.0}
    assert found["exhaust"] == {
        "status": "outdated",
        "reasons": ["ventilation_changed"],
        "points": [],
    }
    assert found["pump"] == NOT_MEASURED


def test_current_exhaust_and_pump_ranges(store, book):
    calibrate(store, book, "exhaust", "pump")
    found = ranges(book)
    assert "humidity" in found["exhaust"]["conditions"]["note"]
    assert [p["exhaust"] for p in found["exhaust"]["points"]] == [25, 50, 75, 100]
    assert found["pump"]["ml_per_second"] == pytest.approx(10.0)
    assert [p["seconds"] for p in found["pump"]["points"]] == [2.5, 5.0]


def test_ranges_never_name_the_operator(store, book):
    calibrate(store, book, "light", "exhaust", "pump", operator="quentin")
    store.add_mark(mark("lamp_moved", operator="quentin", note="quentin was here"))
    assert "quentin" not in json.dumps(ranges(book))


def test_nothing_was_ever_measured(book):
    for house in (HOUSE, "gh-99"):
        found = ranges(book, house=house)
        assert found == {"greenhouse_id": house} | dict.fromkeys(
            ("light", "exhaust", "pump"), NOT_MEASURED
        )


@pytest.mark.parametrize(
    "reason, parts",
    [
        ("lamp_moved", {"light", "exhaust"}),
        ("sensor_moved", {"light", "exhaust"}),
        ("ventilation_changed", {"exhaust"}),
        ("pump_changed", {"pump"}),
    ],
)
def test_a_mark_outdates_the_parts_it_concerns(store, book, reason, parts):
    calibrate(store, book, "light", "exhaust", "pump")
    store.add_mark(mark(reason, device_id="AC5-2"))
    assert reasons(book) == {"light": [], "exhaust": [], "pump": []}
    store.add_mark(mark(reason))
    store.add_mark(mark(reason))
    assert reasons(book) == {
        part: [reason] if part in parts else [] for part in ("light", "exhaust", "pump")
    }


def test_a_changed_device_outdates_everything(store, book, houses):
    calibrate(store, book, "light", "exhaust", "pump")
    houses[HOUSE] = DeviceNow(DEVICE, "cap-2")
    assert set(map(tuple, reasons(book).values())) == {("capabilities_changed",)}


def test_a_result_is_too_old_after_ninety_days(store, book):
    results = calibrate(store, book, "light", "exhaust", "pump")
    assert MAX_AGE_SECONDS == 90 * 86400
    for part, result in results.items():
        assert reasons(book, result.measured_at + MAX_AGE_SECONDS)[part] == []
        assert reasons(book, result.measured_at + MAX_AGE_SECONDS + 1)[part] == ["too_old"]


def test_all_reasons_are_given(store, book, houses):
    calibrate(store, book, "light")
    store.add_mark(mark("sensor_moved"))
    store.add_mark(mark("lamp_moved"))
    houses[HOUSE] = DeviceNow(DEVICE, "cap-2")
    expected = ["lamp_moved", "sensor_moved", "capabilities_changed", "too_old"]
    assert reasons(book, NOW + MAX_AGE_SECONDS)["light"] == expected


def test_a_mark_made_during_the_run_counts_whatever_the_clock_says(store, book):
    """Half the levels were measured before the move. The clock was set back meanwhile."""
    store.add_mark(mark("lamp_moved"))  # before the run: no matter
    run = store.start_run(new_run("light"))
    steps = light_steps(run.run_id)
    store_steps(store, steps[:5])
    store.add_mark(mark("lamp_moved", at=T0 - 86400))
    store_steps(store, steps[5:])
    book.record(run.run_id, "light")
    assert reasons(book)["light"] == ["lamp_moved"]


def test_a_new_result_takes_the_place_of_an_outdated_one(store, book):
    first = calibrate(store, book, "light")["light"]
    store.add_mark(mark("lamp_moved"))
    second = calibrate(store, book, "light")["light"]
    assert (ranges(book)["light"]["status"], second.version) == ("current", 2)
    assert store.results(DEVICE, "light")[0] == first


def test_an_older_version_never_comes_back(store, book, houses):
    """The newest is outdated: the one before it is not shown instead."""
    calibrate(store, book, "light")
    calibrate(store, book, "light", capabilities_version="cap-0")
    assert reasons(book)["light"] == ["capabilities_changed"]


def test_a_device_moved_to_another_greenhouse_was_not_measured_there(store, book, houses):
    calibrate(store, book, "light", "pump")
    houses["gh-02"] = houses.pop(HOUSE)
    for house in (HOUSE, "gh-02"):
        found = ranges(book, house=house)
        assert found["light"] == found["pump"] == NOT_MEASURED


def test_outdated_ranges_convert_nothing(store, book):
    calibrate(store, book, "light", "pump")
    current = book.ranges(HOUSE, NOW)
    assert ppfd_at(current.light.points, 20).ppfd == 95.0
    store.add_mark(mark("lamp_moved"))
    store.add_mark(mark("pump_changed"))
    after = book.ranges(HOUSE, NOW)
    assert ppfd_at(after.light.points, 20).reason == "no_points"
    assert ml_for(after.pump.points, 3).reason == "no_points"


def test_a_series_with_a_result_takes_no_new_amount(store, book):
    """The result is made first and the series ended afterwards. In between, a correction would
    leave the result showing the old amount."""
    run = store.start_run(new_run("pump"))
    entries = pump_series(run.run_id)
    for entry in entries:
        store.add_pump_entry(entry)
    result = book.record(run.run_id, "pump")
    fix = pump_entry(9, 5.0, 90.0, run.run_id, request_id="pump-5", corrects="entry-5")
    for late in (fix, pump_entry(10, 5.0, 90.0, run.run_id)):
        with pytest.raises(ValueError, match="has a result"):
            store.add_pump_entry(late)
    store.add_pump_entry(entries[-1])  # tried again after a lock
    assert store.pump_entries(run.run_id) == entries
    assert book.record(run.run_id, "pump") == result
    assert ranges(book)["pump"]["ml_per_second"] == pytest.approx(10.0)
    store.end_run(run.run_id, "finished")


def test_no_correction_comes_between_the_amounts_and_their_result(store, book, clock, monkeypatch):
    """Another store on the same file corrects an amount after it was read for the result."""
    run = store.start_run(new_run("pump"))
    entries = pump_series(run.run_id)
    for entry in entries:
        store.add_pump_entry(entry)
    other = CalibrationStore(Database(store.db.path), clock)
    other.db.never_wait()  # the lock is held by this very thread
    fix = pump_entry(9, 5.0, 90.0, run.run_id, request_id="pump-5", corrects="entry-5")
    refused = []

    def correct_then_work_out(*args):
        try:
            other.add_pump_entry(fix)
        except sqlite3.OperationalError as error:
            refused.append(is_busy(error))
        return pump_data(*args)

    monkeypatch.setattr("growbridge.calibration.book.pump_data", correct_then_work_out)
    try:
        result = book.record(run.run_id, "pump")
        assert refused == [True]
        with pytest.raises(ValueError, match="has a result"):
            other.add_pump_entry(fix)  # tried again once the lock is gone
        assert other.pump_entries(run.run_id) == entries
        assert other.latest(DEVICE, "pump") == result
    finally:
        other.db.close()


def test_a_series_without_enough_amounts_stays_open(store, book):
    run = store.start_run(new_run("pump"))
    *most, last = pump_series(run.run_id)
    for entry in most:
        store.add_pump_entry(entry)
    assert book.record(run.run_id, "pump") == NoResult(reason="too_few_points")
    store.add_pump_entry(last)
    assert book.record(run.run_id, "pump").version == 1


def test_the_pump_runs_without_an_amount_are_listed(store, book):
    run = store.start_run(new_run("pump"))
    for entry in pump_series(run.run_id):
        store.add_pump_entry(entry)
    result = book.record(run.run_id, "pump", unentered=("pump-77",))
    assert result.data.unentered == ("pump-77",)
