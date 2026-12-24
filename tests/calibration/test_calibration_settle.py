"""When a step counts as settled, at each limit (design 2026-12-24-tent-calibration)."""

import pytest
from calibration_records import T0, readings

from growbridge.calibration.settle import summarise


def light(count=6, start=T0, **sensors):
    return summarise("light", readings(start, 60, count, **sensors), T0, T0 + 60)


def exhaust(samples):
    return summarise("exhaust", samples, T0, T0 + 600)


def halves(temp=0.0, humi=0.0, count=60):
    """Samples whose second half is warmer by ``temp`` and more humid by ``humi``."""
    half = count / 2
    return readings(
        T0,
        600,
        count,
        temp=lambda n: 20.0 + (temp if n + 1 >= half else 0.0),
        humi=lambda n: 50.0 + (humi if n + 1 >= half else 0.0),
    )


@pytest.mark.parametrize(
    "base, spread, settled",
    [(50.0, 3.0, True), (50.0, 3.01, False), (400.0, 11.9, True), (400.0, 12.5, False)],
)
def test_light_may_spread_by_three_or_three_percent_of_the_mean(base, spread, settled):
    summary = light(ppfd=lambda n: base + (spread if n == 2 else 0.0), temp=22)
    assert summary.settled is settled


def test_light_needs_five_samples():
    assert light(count=5, ppfd=100, temp=22).settled
    assert not light(count=4, ppfd=100, temp=22).settled


def test_samples_of_one_half_of_the_window_do_not_settle_a_step():
    late = readings(T0 + 40, 20, 10, ppfd=100, temp=22)
    assert not summarise("light", late, T0, T0 + 60).settled
    late = readings(T0 + 200, 400, 60, temp=20, humi=50)
    assert not exhaust(late).settled


def test_exhaust_needs_forty_samples():
    assert exhaust(halves(count=40)).settled
    assert not exhaust(halves(count=39)).settled


@pytest.mark.parametrize(
    "temp, humi, settled",
    [
        (0.2, 1.5, True),
        (-0.2, -1.5, True),
        (0.21, 0.0, False),
        (-0.21, 0.0, False),
        (0.0, 1.51, False),
    ],
)
def test_exhaust_halves_may_differ_by_a_fifth_of_a_degree_and_one_and_a_half_percent(
    temp, humi, settled
):
    assert exhaust(halves(temp, humi)).settled is settled


def test_a_step_without_samples_is_not_settled_and_has_no_numbers():
    summary = light(count=0)
    assert (summary.settled, summary.samples, summary.sensors) == (False, 0, {})
    assert summary.first_sample is None and summary.last_sample is None


def test_a_summary_uses_only_the_window_and_not_the_order_given():
    inside = readings(T0, 60, 6, ppfd=lambda n: 100 + n / 10, temp=22)
    outside = readings(T0 + 60, 60, 6, ppfd=900, temp=22)
    summary = summarise("light", inside, T0, T0 + 60)
    assert summarise("light", (*outside, *reversed(inside)), T0, T0 + 60) == summary
    assert (summary.first_sample, summary.last_sample) == (inside[0].id, inside[-1].id)
    stat = summary.sensors["ppfd"]
    assert (stat.low, stat.high) == (100.0, 100.5)
    assert stat.mean == pytest.approx(100.25)
    assert stat.sd == pytest.approx(0.187082869)


def test_the_digest_changes_with_any_value_level_time_or_id():
    samples = readings(T0, 60, 6, ppfd=100, temp=22)
    digest = summarise("light", samples, T0, T0 + 60).samples_digest
    changes = (
        {"id": "other"},
        {"at": samples[2].at + 0.5},
        {"sensors": {"ppfd": 100.1, "temp": 22.0}},
        {"light": 10},
        {"exhaust": 99},
    )
    for change in changes:
        changed = (*samples[:2], samples[2].model_copy(update=change), *samples[3:])
        assert summarise("light", changed, T0, T0 + 60).samples_digest != digest
