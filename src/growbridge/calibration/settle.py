"""From samples to numbers: whether a step settled, and the points a whole part gives.

Pure, so that a result can be worked out again from the raw samples. The limits below are
estimates for an ordinary tent, not checked on a real one. Whoever changes one that is part of
``CONSTANTS``, the levels included, raises ``METHOD_VERSION``. The levels also tell ``convert``
which gaps not to bridge, in older results too: a level taken out here would be bridged in them.
"""

import statistics
from collections.abc import Mapping, Sequence
from types import MappingProxyType

from growbridge.archive.ids import content_digest
from growbridge.calibration.models import (
    SENSORS,
    AutoPart,
    Constant,
    ExhaustData,
    ExhaustPoint,
    LightData,
    LightPoint,
    NoResult,
    Part,
    PumpData,
    PumpEntry,
    PumpPoint,
    Stat,
    Step,
    StepSample,
    StepSummary,
    UnusableLevel,
)

METHOD_VERSION = 1
LIGHT_LEVELS = (0, 10, 20, 40, 60, 80, 100, 80, 60, 40, 20, 10, 0)
EXHAUST_LEVELS = (100, 75, 50, 25)
FULL = 100  # the exhaust during the light part, the light during the exhaust part

WINDOW_SECONDS: Mapping[AutoPart, float] = MappingProxyType({"light": 60.0, "exhaust": 600.0})
MIN_SAMPLES: Mapping[AutoPart, int] = MappingProxyType({"light": 5, "exhaust": 40})
# in each half of the window: samples from one end of it say nothing about a drift
MIN_HALF_SAMPLES: Mapping[AutoPart, int] = MappingProxyType({"light": 2, "exhaust": 15})
PPFD_SPREAD = 3.0  # µmol m⁻² s⁻¹ between the highest and the lowest, or
PPFD_SPREAD_SHARE = 0.03  # this share of the mean when that is more
TEMP_CHANGE = 0.2  # °C between the means of the two halves
HUMI_CHANGE = 1.5  # %RH between them
VISITS_PPFD = 5.0  # both visits to a level may differ by this, or
VISITS_SHARE = 0.1  # by this share of their mean when that is more
MIN_LIGHT_POINTS = 3
MIN_EXHAUST_POINTS = 2
MIN_PUMP_RUNS = 3  # of each duration
ROUNDING = 1e-9  # a difference of exactly the limit is within it

CONSTANTS: Mapping[Part, Mapping[str, Constant]] = MappingProxyType(
    {
        "light": {
            "levels": LIGHT_LEVELS,
            "window_seconds": WINDOW_SECONDS["light"],
            "min_samples": MIN_SAMPLES["light"],
            "min_half_samples": MIN_HALF_SAMPLES["light"],
            "ppfd_spread": PPFD_SPREAD,
            "ppfd_spread_share": PPFD_SPREAD_SHARE,
            "visits_ppfd": VISITS_PPFD,
            "visits_share": VISITS_SHARE,
            "min_points": MIN_LIGHT_POINTS,
        },
        "exhaust": {
            "levels": EXHAUST_LEVELS,
            "window_seconds": WINDOW_SECONDS["exhaust"],
            "min_samples": MIN_SAMPLES["exhaust"],
            "min_half_samples": MIN_HALF_SAMPLES["exhaust"],
            "temp_change": TEMP_CHANGE,
            "humi_change": HUMI_CHANGE,
            "min_points": MIN_EXHAUST_POINTS,
        },
        "pump": {"min_runs": MIN_PUMP_RUNS},
    }
)


# --- one step -------------------------------------------------------------------------------------


def summarise(
    part: AutoPart, samples: Sequence[StepSample], start: float, end: float
) -> StepSummary:
    """The samples from ``start`` to ``end``, both included, and whether the step settled."""
    used = sorted((s for s in samples if start <= s.at <= end), key=lambda s: (s.at, s.id))
    middle = (start + end) / 2
    first = [s for s in used if s.at < middle]
    second = [s for s in used if s.at >= middle]
    sensors = {name: _stat(name, first, second) for name in SENSORS[part]} if used else {}
    enough = (
        len(used) >= MIN_SAMPLES[part] and min(len(first), len(second)) >= MIN_HALF_SAMPLES[part]
    )
    return StepSummary(
        window_start=start,
        window_end=end,
        samples=len(used),
        first_sample=used[0].id if used else None,
        last_sample=used[-1].id if used else None,
        samples_digest=content_digest([s.model_dump(mode="json") for s in used]),
        sensors=sensors,
        settled=enough and _steady(part, sensors),
    )


def _stat(name: str, first: Sequence[StepSample], second: Sequence[StepSample]) -> Stat:
    halves = [[s.sensors[name] for s in half] for half in (first, second)]
    values = halves[0] + halves[1]
    change = None
    if halves[0] and halves[1]:
        change = statistics.fmean(halves[1]) - statistics.fmean(halves[0])
    return Stat(
        mean=statistics.fmean(values),
        sd=statistics.stdev(values) if len(values) > 1 else 0.0,
        low=min(values),
        high=max(values),
        half_change=change,
    )


def _steady(part: AutoPart, sensors: Mapping[str, Stat]) -> bool:
    if part == "light":
        ppfd = sensors["ppfd"]
        limit = max(PPFD_SPREAD, PPFD_SPREAD_SHARE * ppfd.mean)
        return ppfd.high - ppfd.low <= limit + ROUNDING
    limits = {"temp": TEMP_CHANGE, "humi": HUMI_CHANGE}
    return all(_half_change(sensors[name]) <= limits[name] + ROUNDING for name in limits)


def _half_change(stat: Stat) -> float:
    return abs(stat.half_change) if stat.half_change is not None else float("inf")


# --- the light part -------------------------------------------------------------------------------


def light_data(steps: Sequence[Step]) -> LightData | NoResult:
    """The points of a whole light part; a part that stopped early gives none.

    A level counts only when each of its visits settled: one visit alone would hide a drift."""
    planned = tuple((s.plan.part, s.plan.light, s.plan.exhaust) for s in steps)
    if planned != tuple(("light", level, FULL) for level in LIGHT_LEVELS[: len(steps)]):
        raise ValueError("the steps are not the plan of a light part")
    summaries = _finished(steps)
    if summaries is None or len(steps) < len(LIGHT_LEVELS):
        return NoResult(reason="unfinished")
    if not _in_order(summaries):
        return NoResult(reason="clock_stepped")
    if _stuck("light", summaries):
        return NoResult(reason="no_response")
    points: list[LightPoint] = []
    unusable: list[UnusableLevel] = []
    for level in sorted(set(LIGHT_LEVELS)):
        visits = [s for s, at in zip(summaries, LIGHT_LEVELS, strict=True) if at == level]
        found = _light_point(level, visits)
        if isinstance(found, LightPoint):
            points.append(found)
        else:
            unusable.append(found)
    if not points or points[0].level != 0:
        return NoResult(reason="reference_not_settled")
    background, *lit = points
    if len(lit) < MIN_LIGHT_POINTS:
        return NoResult(reason="too_few_points")
    return LightData(points=tuple(lit), background=background, unusable=tuple(unusable))


def _light_point(level: int, visits: Sequence[StepSummary]) -> LightPoint | UnusableLevel:
    if not all(visit.settled for visit in visits):
        return UnusableLevel(level=level, reason="not_settled")
    stats = [visit.sensors["ppfd"] for visit in visits]
    means = [stat.mean for stat in stats]
    ppfd, apart = statistics.fmean(means), max(means) - min(means)
    if apart > max(VISITS_PPFD, VISITS_SHARE * ppfd) + ROUNDING:
        return UnusableLevel(level=level, reason="visits_differ")
    uncertainty = max(apart / 2, *(stat.sd for stat in stats))
    return LightPoint(level=level, ppfd=ppfd, uncertainty=uncertainty)


def _finished(steps: Sequence[Step]) -> list[StepSummary] | None:
    """Every step's summary; None while one is not completed."""
    summaries = [step.done.summary for step in steps if step.done is not None]
    return summaries if len(summaries) == len(steps) else None


def _in_order(summaries: Sequence[StepSummary]) -> bool:
    """Whether each window starts no earlier than the one before it ended. If the clock was
    stepped, the same samples could count for two steps, and times could not be compared."""
    return all(s.window_start < s.window_end for s in summaries) and all(
        later.window_start >= earlier.window_end
        for earlier, later in zip(summaries, summaries[1:], strict=False)
    )


def _stuck(part: AutoPart, summaries: Sequence[StepSummary]) -> bool:
    """Whether a sensor gave the same value in every sample of the part."""
    for name in SENSORS[part]:
        stats = [s.sensors[name] for s in summaries if name in s.sensors]
        if stats and min(s.low for s in stats) == max(s.high for s in stats):
            return True
    return False


# --- the exhaust part -----------------------------------------------------------------------------


def exhaust_data(steps: Sequence[Step]) -> ExhaustData | NoResult:
    """The climate at each exhaust level with the light at full, and how far it is above the
    reference (light off), which is interpolated in time between its two measurements."""
    ended = len(steps) > 1 and steps[-1].plan.light == 0
    _check_exhaust_plan(steps, ended)
    summaries = _finished(steps)
    if summaries is None or not ended:
        return NoResult(reason="unfinished")
    if not _in_order(summaries):
        return NoResult(reason="clock_stepped")
    if _stuck("exhaust", summaries):
        return NoResult(reason="no_response")
    before, after = summaries[0], summaries[-1]
    if not (before.settled and after.settled):
        return NoResult(reason="reference_not_settled")
    times = [(s.window_start + s.window_end) / 2 for s in summaries]
    points: list[ExhaustPoint] = []
    unusable: list[UnusableLevel] = []
    for step, summary, at in reversed(list(zip(steps, summaries, times, strict=True))[1:-1]):
        level = step.plan.exhaust
        if not summary.settled:
            unusable.append(UnusableLevel(level=level, reason="not_settled"))
            continue
        passed = (at - times[0]) / (times[-1] - times[0])
        temp, temp_uncertainty, temp_rise = _climate("temp", summary, before, after, passed)
        humi, humi_uncertainty, humi_rise = _climate("humi", summary, before, after, passed)
        points.append(
            ExhaustPoint(
                exhaust=level,
                temp=temp,
                temp_uncertainty=temp_uncertainty,
                temp_rise=temp_rise,
                humi=humi,
                humi_uncertainty=humi_uncertainty,
                humi_rise=humi_rise,
            )
        )
    if len(points) < MIN_EXHAUST_POINTS:
        return NoResult(reason="too_few_points")
    return ExhaustData(points=tuple(points), unusable=tuple(unusable))


def _check_exhaust_plan(steps: Sequence[Step], ended: bool) -> None:
    """Reference, light at full from the highest exhaust level down, reference."""
    planned = [(s.plan.light, s.plan.exhaust) for s in steps]
    references = planned[:1] + (planned[-1:] if ended else [])
    lit = planned[1:-1] if ended else planned[1:]
    levels = [exhaust for _, exhaust in lit]
    if (
        any(s.plan.part != "exhaust" for s in steps)
        or any(reference != (0, FULL) for reference in references)
        or any(light != FULL for light, _ in lit)
        or levels != sorted(set(levels), reverse=True)
    ):
        raise ValueError("the steps are not the plan of an exhaust part")


def _climate(
    name: str, summary: StepSummary, before: StepSummary, after: StepSummary, passed: float
) -> tuple[float, float, float]:
    """A sensor's mean, its uncertainty and its rise over the reference."""
    stat = summary.sensors[name]
    first, last = before.sensors[name].mean, after.sensors[name].mean
    uncertainty = max(_half_change(stat) / 2, stat.sd, abs(last - first) / 2)
    return stat.mean, uncertainty, stat.mean - (first + (last - first) * passed)


# --- the pump -------------------------------------------------------------------------------------


def pump_data(
    seconds: tuple[float, float], entries: Sequence[PumpEntry], unentered: Sequence[str] = ()
) -> PumpData | NoResult:
    """The amount at each of the two durations, and the slope between them: the delay of the
    switching is in both, so it is not in the slope. A corrected entry does not count."""
    corrected = {entry.corrects for entry in entries}
    valid = [entry for entry in entries if entry.entry_id not in corrected]
    points = []
    for duration in seconds:
        runs = [entry for entry in valid if entry.seconds == duration]
        if len(runs) < MIN_PUMP_RUNS:
            return NoResult(reason="too_few_points")
        amounts = [entry.ml for entry in runs]
        points.append(
            PumpPoint(
                seconds=duration,
                ran_seconds=statistics.fmean(entry.ran_seconds for entry in runs),
                ml=statistics.fmean(amounts),
                uncertainty=(max(amounts) - min(amounts)) / 2,
                runs=len(runs),
            )
        )
    short, long = points
    if long.ml <= short.ml or long.ran_seconds <= short.ran_seconds:
        return NoResult(reason="not_increasing")
    slope = (long.ml - short.ml) / (long.ran_seconds - short.ran_seconds)
    return PumpData(points=(short, long), ml_per_second=slope, unentered=tuple(unentered))
