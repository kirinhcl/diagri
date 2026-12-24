"""Which archived samples a step uses, and that anyone can work the result out again from them."""

import json

import pytest
from calibration_records import (
    DEVICE,
    EXHAUST_STEPS,
    T0,
    exhaust_samples,
    exhaust_steps,
    light_samples,
    light_steps,
    new_run,
    readings,
    record,
    store_steps,
)

from growbridge.calibration.book import CalibrationBook, DeviceNow
from growbridge.calibration.models import StepPlan
from growbridge.calibration.samples import measure
from growbridge.calibration.settle import LIGHT_LEVELS, exhaust_data, light_data
from growbridge.calibration.store import CalibrationStore

SAMPLES = readings(T0, 60, 6, light=40, exhaust=100, ppfd=190, temp=22)
PLAN = StepPlan(
    run_id="run", step=0, part="light", light=40, exhaust=100, request_ids=(), planned_at=T0
)


def measured(archive, records, run=None, plan=PLAN):
    for item in records:
        archive.append_sample(item)
    return measure(archive.db, run or new_run("light"), plan, T0, T0 + 60)


def changed(sample, **blocks):
    """The sample's record with blocks of its data replaced, or left out when None."""
    data = {**record(sample).data, **blocks}
    return record(sample, data={k: v for k, v in data.items() if v is not None})


def test_the_samples_of_the_window_are_used(archive):
    summary = measured(archive, [record(s) for s in SAMPLES])
    assert (summary.samples, summary.settled) == (6, True)
    assert summary.sensors["ppfd"].mean == 190.0


@pytest.mark.parametrize(
    "spoil",
    [
        lambda s: record(s, device_id="AC5-2"),
        lambda s: record(s, device_id="unknown"),  # stored without knowing its device
        lambda s: record(s, quality="suspect"),
        lambda s: record(s, clock_synced=False),
        lambda s: record(s, received_at=T0 - 1),
        lambda s: record(s, received_at=T0 + 61),
        lambda s: changed(s, sensor={"temp": 22.0}),
        lambda s: changed(s, sensor={"ppfd": None, "temp": 22.0}),
        lambda s: changed(s, sensor={"ppfd": True, "temp": 22.0}),
        lambda s: changed(s, sensor={"ppfd": "190", "temp": 22.0}),
        lambda s: changed(s, sensor={"ppfd": float("inf"), "temp": 22.0}),
        lambda s: changed(s, sensor=None),
        lambda s: changed(s, light={"on": 1, "level": 60}),
        lambda s: changed(s, light={"on": 1, "level": 40.5}),
        lambda s: changed(s, light={"on": 0, "level": 40}),
        lambda s: changed(s, light=None),
        lambda s: changed(s, blower={"on": 1, "level": 75}),
        lambda s: changed(s, blower={"on": 0, "level": 100}),
        lambda s: changed(s, blower={"on": 1, "level": "100"}),
        lambda s: changed(s, blower=None),
    ],
)
def test_a_sample_that_does_not_show_the_step_is_left_out(archive, spoil):
    records = [record(s) for s in SAMPLES[:-1]] + [spoil(SAMPLES[-1])]
    assert measured(archive, records).samples == 5


def test_a_dimmed_lamp_without_mains_power_does_not_show_its_level(archive):
    run = new_run("light", light_outlet=1)
    powered = [changed(s, outlet={"O1": {"on": 1}}) for s in SAMPLES[:4]]
    dark = changed(SAMPLES[4], outlet={"O1": {"on": 0}})
    unknown = record(SAMPLES[5])
    assert measured(archive, [*powered, dark, unknown], run).samples == 4


def test_the_form_of_the_id_and_the_owner_do_not_matter(archive):
    """A sample may be stored under a stage, or with the time in its id."""
    records = [record(s) for s in SAMPLES[:-1]]
    timed = f"{DEVICE}:7@{SAMPLES[-1].at!r}"
    records.append(record(SAMPLES[-1], id=timed, experiment_id="exp", stage_id="stage"))
    summary = measured(archive, records)
    assert (summary.samples, summary.last_sample) == (6, timed)


def test_the_archive_is_only_read(archive):
    for sample in SAMPLES:
        archive.append_sample(record(sample))
    before = [tuple(row) for row in archive.db.query("SELECT * FROM samples ORDER BY id")]
    writes = archive.db.connection.total_changes
    measure(archive.db, new_run("light"), PLAN, T0, T0 + 60)
    assert archive.db.connection.total_changes == writes
    after = [tuple(row) for row in archive.db.query("SELECT * FROM samples ORDER BY id")]
    assert after == before


def raw_samples():
    for number, level in enumerate(LIGHT_LEVELS):
        # both visits of a level read a little differently, and so does every sample
        ppfd = 0.4 + 4.5 * level + number / 7
        yield from light_samples(number, level, ppfd, spread=0.3)
    for number, (light, exhaust) in enumerate(EXHAUST_STEPS):
        climate = (22.1 + number / 3, 45.7 + number / 7)
        yield from exhaust_samples(number, light, exhaust, *climate, drift=0.1)


def test_a_result_is_worked_out_again_from_the_raw_samples(archive, clock):
    for sample in raw_samples():
        archive.append_sample(record(sample))
    run_store = CalibrationStore(archive.db, clock)
    run = run_store.start_run(new_run())
    planned = (*light_steps(run.run_id), *exhaust_steps(run.run_id, first=len(LIGHT_LEVELS)))
    steps = []
    for step in planned:
        window = step.done.summary
        summary = measure(archive.db, run, step.plan, window.window_start, window.window_end)
        done = step.done.model_copy(update={"summary": summary})
        steps.append(step.model_copy(update={"done": done}))
    store_steps(run_store, steps)
    book = CalibrationBook(run_store, lambda _: DeviceNow(DEVICE, "cap-1"))
    results = [book.record(run.run_id, part) for part in ("light", "exhaust")]

    # someone else, later, with nothing but the stored records and the archive
    for result, derive in zip(results, (light_data, exhaust_data), strict=True):
        again = []
        for step in run_store.steps(run.run_id, result.part):
            stored = step.done.summary
            fresh = measure(
                archive.db,
                run_store.run(run.run_id),
                step.plan,
                stored.window_start,
                stored.window_end,
            )
            assert fresh == stored  # the digest and every value
            done = step.done.model_copy(update={"summary": fresh})
            again.append(step.model_copy(update={"done": done}))
        assert derive(again) == result.data
        assert json.loads(result.data.model_dump_json()) == result.data.model_dump(mode="json")
