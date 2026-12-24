"""Conversions: between measured neighbours only, never beyond what was measured."""

import math

import pytest

from growbridge.calibration.convert import climate_at, level_for_ppfd, ml_for, ppfd_at
from growbridge.calibration.models import ExhaustPoint, LightPoint, NotMeasured, PumpPoint


def lights(*rows):
    return tuple(LightPoint(level=a, ppfd=b, uncertainty=c) for a, b, c in rows)


LIGHT = lights((10, 50, 1), (20, 100, 2), (40, 190, 3), (60, 280, 4), (80, 370, 5), (100, 450, 6))


def climate(exhaust, temp):
    return ExhaustPoint(
        exhaust=exhaust,
        temp=temp,
        temp_uncertainty=0.1 * exhaust / 25,
        temp_rise=temp - 20,
        humi=temp * 2,
        humi_uncertainty=1.0,
        humi_rise=5.0,
    )


EXHAUST = (climate(25, 31.0), climate(50, 29.0), climate(75, 27.0), climate(100, 26.0))
PUMP = (
    PumpPoint(seconds=2.5, ran_seconds=2.5, ml=20, uncertainty=1, runs=3),
    PumpPoint(seconds=5, ran_seconds=5, ml=45, uncertainty=2, runs=3),
)


def test_a_measured_level_gives_what_was_measured():
    for point in LIGHT:
        found = ppfd_at(LIGHT, point.level)
        assert (found.ppfd, found.uncertainty) == (point.ppfd, point.uncertainty)
        assert not found.interpolated


def test_between_neighbours_the_value_is_linear_with_the_larger_uncertainty():
    found = ppfd_at(LIGHT, 30)
    assert (found.level, found.ppfd, found.uncertainty) == (30, 145.0, 3)
    assert found.interpolated


@pytest.mark.parametrize("level", [0, 1, 9.99, 100.01, -5, math.nan, math.inf])
def test_outside_the_measured_levels_nothing_is_given(level):
    """0 is darkness, not a point: the lamp may give nothing up to some low level."""
    assert ppfd_at(LIGHT, level) == NotMeasured(reason="out_of_range", low=10, high=100)


def test_without_points_nothing_is_given():
    empty = NotMeasured(reason="no_points")
    assert ppfd_at((), 50) == level_for_ppfd((), 50) == empty
    assert climate_at((), 50) == ml_for((), 3) == empty


def test_a_level_that_was_not_usable_is_not_bridged():
    points = tuple(p for p in LIGHT if p.level != 40)
    refused = NotMeasured(reason="unusable_between", low=20, high=60)
    assert ppfd_at(points, 40) == ppfd_at(points, 21) == refused
    assert ppfd_at(points, 70).interpolated
    assert ppfd_at(points, 60).ppfd == 280
    assert level_for_ppfd(points, 200) == NotMeasured(reason="unusable_between", low=100, high=280)
    points = tuple(p for p in EXHAUST if p.exhaust != 50)
    assert climate_at(points, 60).reason == "unusable_between"


def test_the_order_of_the_points_does_not_matter():
    assert ppfd_at(LIGHT[::-1], 30) == ppfd_at(LIGHT, 30)


def test_a_level_for_a_ppfd_is_whole_and_says_what_it_gives():
    found = level_for_ppfd(LIGHT, 147)
    assert found.level == 30 and isinstance(found.level, int)
    assert found.ppfd == 145.0  # of level 30, not the 147 asked for
    assert found.interpolated
    exact = level_for_ppfd(LIGHT, 190)
    assert (exact.level, exact.interpolated) == (40, False)
    assert level_for_ppfd(LIGHT, 50).level == 10
    assert level_for_ppfd(LIGHT, 450).level == 100


@pytest.mark.parametrize("ppfd", [0, 49.9, 450.1, math.nan])
def test_a_ppfd_outside_the_measured_range_has_no_level(ppfd):
    assert level_for_ppfd(LIGHT, ppfd) == NotMeasured(reason="out_of_range", low=50, high=450)


@pytest.mark.parametrize("top", [280, 370])
def test_light_that_does_not_rise_with_the_level_has_no_level_for_a_ppfd(top):
    points = (*LIGHT[:-1], LightPoint(level=100, ppfd=top, uncertainty=1))
    assert level_for_ppfd(points, 100) == NotMeasured(reason="not_increasing")
    assert ppfd_at(points, 90).interpolated


def test_the_climate_is_interpolated_the_same_way():
    found = climate_at(EXHAUST, 60)
    assert found.temp == pytest.approx(28.2)
    assert found.temp_rise == pytest.approx(8.2)
    assert found.humi == pytest.approx(56.4)
    assert (found.humi_rise, found.temp_uncertainty) == (5.0, pytest.approx(0.3))
    assert found.interpolated
    assert not climate_at(EXHAUST, 25).interpolated
    for exhaust in (0, 24, 101):
        assert climate_at(EXHAUST, exhaust) == NotMeasured(reason="out_of_range", low=25, high=100)


def test_millilitres_only_between_the_two_durations():
    found = ml_for(PUMP, 3.5)
    assert (found.ml, found.uncertainty, found.interpolated) == (pytest.approx(30.0), 2, True)
    assert ml_for(PUMP, 5).ml == 45
    for seconds in (2.4, 5.1):
        assert ml_for(PUMP, seconds) == NotMeasured(reason="out_of_range", low=2.5, high=5)
