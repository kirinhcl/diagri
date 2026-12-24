"""From a level to what it gives, and back: linear between two measured neighbours, and nothing
anywhere else. The points come from ``CalibrationBook.ranges``; an outdated part has none.

A level that was tried and was not usable is not bridged: its neighbours say nothing about it.
"""

from collections.abc import Sequence
from typing import NamedTuple

from growbridge.calibration.models import (
    ClimateEstimate,
    ExhaustPoint,
    LightEstimate,
    LightPoint,
    NotMeasured,
    PumpEstimate,
    PumpPoint,
)
from growbridge.calibration.settle import EXHAUST_LEVELS, LIGHT_LEVELS

CLIMATE_VALUES = ("temp", "temp_rise", "humi", "humi_rise")
CLIMATE_UNCERTAINTIES = ("temp_uncertainty", "humi_uncertainty")


class _Place(NamedTuple):
    """Where a value lies: ``share`` of the way from one point to the next."""

    below: int
    above: int
    share: float

    @property
    def interpolated(self) -> bool:
        return self.below != self.above

    def value(self, below: float, above: float) -> float:
        return below + (above - below) * self.share if self.interpolated else below


def _place(known: Sequence[float], wanted: float) -> _Place | NotMeasured:
    """``known`` rises. A wanted value that is not a number is out of range."""
    if not known:
        return NotMeasured(reason="no_points")
    if not known[0] <= wanted <= known[-1]:
        return NotMeasured(reason="out_of_range", low=known[0], high=known[-1])
    above = next(index for index, value in enumerate(known) if value >= wanted)
    if known[above] == wanted:
        return _Place(above, above, 0.0)
    below = above - 1
    return _Place(below, above, (wanted - known[below]) / (known[above] - known[below]))


def _skips(low: float, high: float, planned: Sequence[int]) -> bool:
    """Whether a level that every calibration tries lies between two points."""
    return any(low < level < high for level in planned)


def _place_level(
    levels: Sequence[float], wanted: float, planned: Sequence[int]
) -> _Place | NotMeasured:
    place = _place(levels, wanted)
    if isinstance(place, NotMeasured):
        return place
    low, high = levels[place.below], levels[place.above]
    if _skips(low, high, planned):
        return NotMeasured(reason="unusable_between", low=low, high=high)
    return place


def ppfd_at(points: Sequence[LightPoint], level: float) -> LightEstimate | NotMeasured:
    """Below the lowest measured level nothing is given: the lamp may not light there at all."""
    ordered = sorted(points, key=lambda p: p.level)
    place = _place_level([p.level for p in ordered], level, LIGHT_LEVELS)
    if isinstance(place, NotMeasured):
        return place
    below, above = ordered[place.below], ordered[place.above]
    return LightEstimate(
        level=level,
        ppfd=place.value(below.ppfd, above.ppfd),
        uncertainty=max(below.uncertainty, above.uncertainty),
        interpolated=place.interpolated,
    )


def level_for_ppfd(points: Sequence[LightPoint], ppfd: float) -> LightEstimate | NotMeasured:
    """The whole level nearest to ``ppfd``, with the PPFD of that level, not the one asked for."""
    ordered = sorted(points, key=lambda p: p.level)
    known = [p.ppfd for p in ordered]
    if any(higher <= lower for lower, higher in zip(known, known[1:], strict=False)):
        return NotMeasured(reason="not_increasing")
    place = _place(known, ppfd)
    if isinstance(place, NotMeasured):
        return place
    low, high = ordered[place.below], ordered[place.above]
    if _skips(low.level, high.level, LIGHT_LEVELS):
        return NotMeasured(reason="unusable_between", low=low.ppfd, high=high.ppfd)
    return ppfd_at(ordered, round(place.value(low.level, high.level)))


def climate_at(points: Sequence[ExhaustPoint], exhaust: float) -> ClimateEstimate | NotMeasured:
    """Without plants and with the light at full, as it was measured."""
    ordered = sorted(points, key=lambda p: p.exhaust)
    place = _place_level([p.exhaust for p in ordered], exhaust, EXHAUST_LEVELS)
    if isinstance(place, NotMeasured):
        return place
    below, above = ordered[place.below], ordered[place.above]
    values = {n: place.value(getattr(below, n), getattr(above, n)) for n in CLIMATE_VALUES}
    larger = {n: max(getattr(below, n), getattr(above, n)) for n in CLIMATE_UNCERTAINTIES}
    return ClimateEstimate(exhaust=exhaust, interpolated=place.interpolated, **values, **larger)


def ml_for(points: Sequence[PumpPoint], seconds: float) -> PumpEstimate | NotMeasured:
    """The amount of one pump run of ``seconds``, between the two durations measured."""
    ordered = sorted(points, key=lambda p: p.seconds)
    place = _place([p.seconds for p in ordered], seconds)
    if isinstance(place, NotMeasured):
        return place
    below, above = ordered[place.below], ordered[place.above]
    return PumpEstimate(
        seconds=seconds,
        ml=place.value(below.ml, above.ml),
        uncertainty=max(below.uncertainty, above.uncertainty),
        interpolated=place.interpolated,
    )
