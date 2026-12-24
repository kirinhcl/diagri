"""The points a part gives with their uncertainties, and when it gives none."""

import pytest
from calibration_records import exhaust_steps, light_steps, pump_entry, pump_series

from growbridge.calibration.models import NoResult, UnusableLevel
from growbridge.calibration.settle import exhaust_data, light_data, pump_data

# light steps by number: 0, 10, 20, 40, 60, 80, 100, 80, 60, 40, 20, 10, 0


def by_level(data):
    return {point.level: point for point in data.points}


# --- light ----------------------------------------------------------------------------------------


def test_light_points_are_the_mean_of_both_visits():
    data = light_data(light_steps(at_2=94.0, at_10=98.0))
    assert [p.level for p in data.points] == [10, 20, 40, 60, 80, 100]
    assert by_level(data)[20].ppfd == pytest.approx(96.0)
    assert by_level(data)[20].uncertainty == pytest.approx(2.0)  # half of what they differ by
    assert data.background.ppfd == pytest.approx(0.5)
    assert data.unusable == ()


def test_the_spread_inside_a_window_counts_when_it_is_larger():
    steps = list(light_steps())
    stat = steps[6].done.summary.sensors["ppfd"].model_copy(update={"sd": 4.0})
    steps[6] = with_stat(steps[6], "ppfd", stat)
    assert by_level(light_data(steps))[100].uncertainty == 4.0  # visited once
    steps[2] = with_stat(steps[2], "ppfd", steps[2].done.summary.sensors["ppfd"], sd=3.0)
    assert by_level(light_data(steps))[20].uncertainty == 3.0


def with_stat(step, sensor, stat, **changes):
    summary = step.done.summary
    sensors = {**summary.sensors, sensor: stat.model_copy(update=changes)}
    done = step.done.model_copy(update={"summary": summary.model_copy(update={"sensors": sensors})})
    return step.model_copy(update={"done": done})


def test_a_level_whose_visits_differ_too_much_is_not_usable():
    assert light_data(light_steps(at_1=48.0, at_11=53.0)).unusable == ()  # five exactly
    data = light_data(light_steps(at_1=48.0, at_11=53.5))
    assert data.unusable == (UnusableLevel(level=10, reason="visits_differ"),)
    assert 10 not in by_level(data)
    assert light_data(light_steps(at_5=350.0, at_7=380.0)).unusable == ()  # under a tenth


def test_a_level_with_one_unsettled_visit_is_not_usable():
    data = light_data(light_steps(unsettled=(3,)))
    assert data.unusable == (UnusableLevel(level=40, reason="not_settled"),)


def test_light_needs_three_usable_levels_and_a_settled_background():
    assert len(light_data(light_steps(unsettled=(1, 2, 3))).points) == 3
    assert light_data(light_steps(unsettled=(1, 2, 3, 4))) == NoResult(reason="too_few_points")
    for number in (0, 12):
        found = light_data(light_steps(unsettled=(number,)))
        assert found == NoResult(reason="reference_not_settled")


def test_a_light_part_that_stopped_early_gives_no_result():
    steps = light_steps()
    assert light_data(steps[:7]) == NoResult(reason="unfinished")
    open_step = steps[-1].model_copy(update={"done": None})
    assert light_data((*steps[:-1], open_step)) == NoResult(reason="unfinished")
    assert light_data(()) == NoResult(reason="unfinished")


def test_a_sensor_that_never_changes_gives_no_result():
    stuck = {f"at_{n}": 80.0 for n in range(13)}
    assert light_data(light_steps(**stuck)) == NoResult(reason="no_response")


def test_steps_that_are_not_the_plan_are_an_error():
    steps = light_steps()
    with pytest.raises(ValueError, match="plan"):
        light_data((steps[1], *steps[1:]))
    with pytest.raises(ValueError, match="plan"):
        exhaust_data(steps)


# --- exhaust --------------------------------------------------------------------------------------


def test_exhaust_points_give_the_climate_and_the_rise_over_the_reference():
    data = exhaust_data(exhaust_steps())
    assert [p.exhaust for p in data.points] == [25, 50, 75, 100]
    point = data.points[0]
    assert (point.temp, point.humi) == (31.0, 60.0)
    assert (point.temp_rise, point.humi_rise) == (pytest.approx(9.0), pytest.approx(15.0))
    assert point.temp_uncertainty == pytest.approx(0.0)


def test_the_reference_is_interpolated_in_time_and_its_change_is_uncertainty():
    data = exhaust_data(exhaust_steps(references=((22.0, 45.0), (23.0, 47.0))))
    warmest = data.points[0]  # step 4 of 0 to 5: four fifths of the way
    assert warmest.temp_rise == pytest.approx(31.0 - 22.8)
    assert warmest.humi_rise == pytest.approx(60.0 - 46.6)
    assert warmest.temp_uncertainty == pytest.approx(0.5)
    assert warmest.humi_uncertainty == pytest.approx(1.0)


def test_a_drift_inside_the_window_is_uncertainty():
    point = exhaust_data(exhaust_steps(drifts={2: 0.1})).points[2]
    assert point.exhaust == 75
    assert point.temp_uncertainty == pytest.approx(0.05, rel=0.05)


def test_exhaust_needs_both_references_and_two_levels():
    for number in (0, 5):
        found = exhaust_data(exhaust_steps(drifts={number: 1.0}))
        assert found == NoResult(reason="reference_not_settled")
    two = exhaust_data(exhaust_steps(drifts={1: 1.0, 2: 1.0}))
    assert [p.exhaust for p in two.points] == [25, 50]
    assert [u.level for u in two.unusable] == [75, 100]
    found = exhaust_data(exhaust_steps(drifts={1: 1.0, 2: 1.0, 3: 1.0}))
    assert found == NoResult(reason="too_few_points")


def test_exhaust_without_the_last_reference_is_unfinished():
    assert exhaust_data(exhaust_steps()[:-1]) == NoResult(reason="unfinished")
    assert exhaust_data(exhaust_steps()[:1]) == NoResult(reason="unfinished")


def with_window(steps, number, start, end):
    done = steps[number].done
    window = {"window_start": start, "window_end": end}
    done = done.model_copy(update={"summary": done.summary.model_copy(update=window)})
    changed = steps[number].model_copy(update={"done": done})
    return (*steps[:number], changed, *steps[number + 1 :])


@pytest.mark.parametrize(
    "steps, derive", [(light_steps(), light_data), (exhaust_steps(), exhaust_data)]
)
def test_windows_that_go_back_or_overlap_give_no_result(steps, derive):
    """The clock was stepped: the same samples could count for two steps."""
    stepped = NoResult(reason="clock_stepped")
    before, last = steps[-2].done.summary, steps[-1].done.summary
    length = last.window_end - last.window_start
    assert derive(with_window(steps, -1 + len(steps), 1.0, 1.0 + length)) == stepped
    start = before.window_end - 1
    assert derive(with_window(steps, -1 + len(steps), start, start + length)) == stepped
    start = before.window_end
    assert derive(with_window(steps, -1 + len(steps), start, start + length)) != stepped


def test_two_visits_with_the_same_samples_are_not_two_measurements():
    steps = list(light_steps(at_5=370.0, at_7=370.0))
    steps[7] = steps[7].model_copy(update={"done": steps[5].done})
    assert light_data(steps) == NoResult(reason="clock_stepped")


# --- pump -----------------------------------------------------------------------------------------


def test_the_pump_slope_leaves_out_what_both_durations_share():
    data = pump_data((2.5, 5.0), pump_series(), unentered=("pump-9",))
    short, long = data.points
    assert (short.seconds, short.ml, short.uncertainty, short.runs) == (2.5, 21.0, 1.0, 3)
    assert (long.seconds, long.ml) == (5.0, 46.0)
    assert data.ml_per_second == pytest.approx(10.0)  # not 46 / 5
    assert data.unentered == ("pump-9",)


def test_the_slope_uses_how_long_the_pump_really_ran():
    entries = [e.model_copy(update={"ran_seconds": e.seconds * 1.04}) for e in pump_series()]
    assert pump_data((2.5, 5.0), entries).ml_per_second == pytest.approx(25 / 2.6)


def test_a_correction_takes_the_place_of_its_entry():
    entries = (*pump_series(), pump_entry(9, 5.0, 60.0, request_id="pump-5", corrects="entry-5"))
    long = pump_data((2.5, 5.0), entries).points[1]
    assert (long.runs, long.ml) == (3, pytest.approx((45 + 47 + 60) / 3))


def test_the_pump_needs_three_runs_of_each_duration():
    assert pump_data((2.5, 5.0), pump_series()[1:]) == NoResult(reason="too_few_points")
    assert pump_data((2.5, 5.0), ()) == NoResult(reason="too_few_points")


def test_a_longer_run_that_gives_no_more_water_gives_no_result():
    entries = [pump_entry(n, 2.5 if n < 3 else 5.0, 40.0) for n in range(6)]
    assert pump_data((2.5, 5.0), entries) == NoResult(reason="not_increasing")
    same_time = [e.model_copy(update={"ran_seconds": 2.5}) for e in pump_series()]
    assert pump_data((2.5, 5.0), same_time) == NoResult(reason="not_increasing")
