from datetime import date

import pytest

from growbridge.observer.metrics import compute_daily_metrics

DAY = date(2026, 11, 10)
TZ = "Europe/Helsinki"
RANGES = {"temp": (20.0, 28.0)}


def status(**sensors) -> dict:
    """A device status as the bridge stores it: readings under ``sensor``, beside the channels."""
    return {
        "sensor": sensors,
        "light": {"on": 1, "level": 50},
        "blower": {"on": 1, "level": 25},
        "outlet": {"O1": {"on": 1}},
    }


def run(samples, **kw):
    args = {"max_gap_seconds": 120.0, "ranges": RANGES}
    args.update(kw)
    return compute_daily_metrics(samples, DAY, TZ, **args)


def hour(make_sample, first, second, step=60, **fields):
    """One hour of planned samples: ``first`` for 30 minutes, then ``second``."""
    return [
        make_sample(t, status(temp=first if t < 1800 else second), **fields)
        for t in range(0, 3600, step)
    ]


def test_time_weighted_mean_ignores_dense_queries(make_sample):
    planned = hour(make_sample, 20.0, 30.0)
    queries = [make_sample(t, status(temp=40.0), source="query") for t in range(0, 3600, 5)]

    plain = run(planned)
    with_queries = run(planned + queries)

    # the last planned sample holds one more minute, so 30 C weighs 1860 s against 1800 s
    assert plain.means["temp"] == pytest.approx((20 * 1800 + 30 * 1860) / 3660)
    assert with_queries.means == plain.means
    assert with_queries.out_of_range_seconds == plain.out_of_range_seconds


def test_means_cover_every_sensor_and_no_channel_level(make_sample):
    metrics = run([make_sample(0, status(temp=22.5, humi=55, co2=500, vpd=1.2))])

    assert metrics.means == {"temp": 22.5, "humi": 55.0, "co2": 500.0, "vpd": 1.2}


def test_unusable_readings_are_left_out(make_sample):
    samples = [
        make_sample(0, status(temp=22.0, humi="55", co2=True)),
        make_sample(60, status(temp=float("nan"))),
        make_sample(120, status(temp=10**400)),
        make_sample(180, {"sensor": None}),
        make_sample(240, {"light": {"on": 1, "level": 50}}),
    ]

    assert run(samples).means == {"temp": 22.0}


def test_out_of_range_seconds_counts_covered_time_only(make_sample):
    metrics = run(hour(make_sample, 20.0, 30.0))

    # 30 C is above 28 C from minute 30 to the end of the held last interval (30 + 1 min)
    assert metrics.out_of_range_seconds["temp"] == pytest.approx(1860.0)


def test_gap_truncates_interval_and_is_listed(make_sample):
    samples = [make_sample(0, status(temp=22.0)), make_sample(3600, status(temp=22.0))]

    metrics = run(samples)

    gap = next(g for g in metrics.gaps if g.start_offset == pytest.approx(120.0))
    assert gap.end_offset == pytest.approx(3600.0)
    assert metrics.coverage == pytest.approx(240.0 / 86400.0)


def test_unsynced_and_invalid_samples_are_not_counted(make_sample):
    good = hour(make_sample, 22.0, 22.0)
    bad = [
        make_sample(10, status(temp=99.0), clock_synced=False),
        make_sample(20, status(temp=99.0), quality="invalid"),
        make_sample(30, status(temp=99.0), captured_at=None, clock_synced=False),
    ]

    assert run(good + bad).means["temp"] == pytest.approx(22.0)


def test_samples_outside_the_local_day_are_ignored(make_sample):
    outside = [
        make_sample(-10_000, status(temp=99.0)),
        make_sample(86400 + 5, status(temp=99)),
    ]

    metrics = run(hour(make_sample, 22.0, 22.0) + outside)

    assert metrics.means["temp"] == pytest.approx(22.0)


def test_last_sample_before_midnight_is_carried_into_the_day_when_the_gap_allows(make_sample):
    carried = [make_sample(-60, status(temp=30.0)), make_sample(3600, status(temp=20.0))]

    metrics = run(carried)

    # 30 C holds from midnight until 60 s later (max_gap 120 s minus the 60 s before midnight)
    assert metrics.out_of_range_seconds["temp"] == pytest.approx(60.0)
    assert metrics.gaps[0].start_offset == pytest.approx(60.0)
    assert metrics.gaps[0].end_offset == pytest.approx(3600.0)


def test_sample_before_midnight_is_not_carried_across_a_longer_gap(make_sample):
    metrics = run([make_sample(-120, status(temp=30.0)), make_sample(3600, status(temp=20))])

    assert metrics.out_of_range_seconds["temp"] == 0.0
    assert metrics.gaps[0].start_offset == 0.0


def test_suspect_samples_are_not_counted(make_sample):
    suspect = [make_sample(10, status(temp=99.0), quality="suspect")]

    assert run(hour(make_sample, 22.0, 22.0) + suspect).means["temp"] == pytest.approx(22.0)


def test_dli_sums_the_measured_ppfd(make_sample):
    metrics = run([make_sample(t, status(ppfd=500.0)) for t in range(0, 86400, 60)])

    assert metrics.dli == pytest.approx(43.2)
    assert metrics.dli_coverage == pytest.approx(1.0)
    assert metrics.means["ppfd"] == pytest.approx(500.0)


def test_dli_is_not_estimated_from_the_light_level(make_sample):
    metrics = run([make_sample(t, status(temp=22.0)) for t in range(0, 86400, 60)])

    assert metrics.dli is None
    assert metrics.dli_coverage == 0.0


def test_dli_coverage_counts_only_time_with_a_ppfd_reading(make_sample):
    """The readings go on all day; the PPFD sensor answers in the first six hours only."""
    metrics = run(
        [
            make_sample(t, status(temp=22.0, ppfd=500.0) if t < 21600 else status(temp=22.0))
            for t in range(0, 86400, 60)
        ]
    )

    assert metrics.coverage == pytest.approx(1.0)
    assert metrics.dli_coverage == pytest.approx(0.25)
    assert metrics.dli == pytest.approx(10.8)


def test_empty_day_has_zero_coverage_and_one_gap():
    metrics = run([])

    assert metrics.coverage == 0.0
    assert metrics.means == {}
    assert len(metrics.gaps) == 1
    assert metrics.date == DAY.isoformat()


def test_metrics_are_frozen(make_sample):
    metrics = run(hour(make_sample, 22.0, 22.0))
    with pytest.raises(Exception):  # noqa: B017
        metrics.coverage = 1.0
