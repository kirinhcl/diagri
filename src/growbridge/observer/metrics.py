"""Daily environment metrics (architecture doc section 8.3).

Means, DLI and out-of-range time are time-weighted: each planned sample holds its value until the
next planned sample, but never longer than ``max_gap_seconds``. What is left uncovered is listed as
a gap. Active queries (``source == "query"``), unsynced clocks and invalid samples carry no weight.

Readings are the numbers under ``data["sensor"]``, where the bridge stores them. The DLI is summed
from measured PPFD only, never estimated from the light's level; ``dli_coverage`` tells how much of
the day it was summed over.
"""

import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime, timedelta
from itertools import chain, pairwise
from zoneinfo import ZoneInfo

from growbridge.archive.models import Model, SampleRecord

SENSOR_KEY = "sensor"
PPFD_KEY = "ppfd"
EPSILON = 1e-9

Span = tuple[float, float]
Segment = tuple[float, float, SampleRecord]


class Gap(Model):
    start_offset: float  # seconds after local midnight
    end_offset: float


class DailyMetrics(Model):
    date: str
    timezone: str
    coverage: float  # fraction of the local day covered by held samples
    sample_count: int
    means: dict[str, float]
    out_of_range_seconds: dict[str, float]
    dli: float | None  # mol m-2, summed over the time with a PPFD reading; None without one
    dli_coverage: float  # fraction of the local day covered by held PPFD readings
    gaps: tuple[Gap, ...]


def day_bounds(day: date, timezone: str) -> tuple[float, float]:
    zone = ZoneInfo(timezone)
    start = datetime(day.year, day.month, day.day, tzinfo=zone).timestamp()
    following = day + timedelta(days=1)
    end = datetime(following.year, following.month, following.day, tzinfo=zone).timestamp()
    return start, end


def _stamp(sample: SampleRecord) -> float:
    return sample.captured_at if sample.captured_at is not None else sample.received_at


def _counts(sample: SampleRecord) -> bool:
    return sample.clock_synced and sample.quality == "ok" and sample.source == "planned"


def _number(value: object) -> float | None:
    """A finite number as a float; ``None`` for anything else, a bool included."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:  # an int beyond float range
        return None


def _readings(sample: SampleRecord) -> dict[str, float]:
    """The sample's usable sensor readings; empty when it has no sensor block."""
    block = sample.data.get(SENSOR_KEY)
    if not isinstance(block, dict):
        return {}
    numbers = {key: _number(value) for key, value in block.items()}
    return {key: value for key, value in numbers.items() if value is not None}


def _segments(
    samples: Sequence[SampleRecord], start: float, end: float, max_gap: float
) -> list[Segment]:
    """Held interval of every sample, clipped to the day and cut at ``max_gap``."""
    ordered = sorted((s for s in samples if start <= _stamp(s) < end), key=_stamp)
    result: list[Segment] = []
    earlier = [s for s in samples if _stamp(s) < start]
    if earlier:  # the last sample before midnight still holds while the gap allows
        prior = max(earlier, key=_stamp)
        reach = _stamp(prior) + max_gap
        if reach > start:
            first = _stamp(ordered[0]) if ordered else end
            result.append((start, min(reach, first, end), prior))
    for index, sample in enumerate(ordered):
        at = _stamp(sample)
        following = _stamp(ordered[index + 1]) if index + 1 < len(ordered) else at + max_gap
        result.append((at, min(following, at + max_gap, end), sample))
    return result


def coverage_gaps(
    times: Iterable[float], start: float, end: float, max_gap: float
) -> tuple[tuple[float, float], ...]:
    """Uncovered spans of ``[start, end)`` in absolute time. ``times`` are those of the samples the
    daily metrics count, inside the window and oldest first (``readings.countable_times``); they
    are used one at a time."""
    spans = _held_spans(times, end, max_gap)
    return tuple((start + g.start_offset, start + g.end_offset) for g in _gaps(spans, start, end))


def _held_spans(times: Iterable[float], end: float, max_gap: float) -> Iterator[Span]:
    """The held interval of every sample, as ``_segments`` cuts it."""
    for at, following in pairwise(chain(times, (None,))):
        reach = at + max_gap
        yield at, min(reach if following is None else following, reach, end)


def _gaps(spans: Iterable[Span], start: float, end: float) -> tuple[Gap, ...]:
    gaps: list[Gap] = []
    cursor = start
    for begin, finish in spans:
        if begin - cursor > EPSILON:
            gaps.append(Gap(start_offset=cursor - start, end_offset=begin - start))
        cursor = max(cursor, finish)
    if end - cursor > EPSILON:
        gaps.append(Gap(start_offset=cursor - start, end_offset=end - start))
    return tuple(gaps)


def _weighted(segments: Sequence[Segment]) -> dict[str, list[tuple[float, float]]]:
    """Per sensor, each held reading with the seconds it was held."""
    pairs: dict[str, list[tuple[float, float]]] = {}
    for begin, finish, sample in segments:
        if finish <= begin:
            continue
        for key, value in _readings(sample).items():
            pairs.setdefault(key, []).append((value, finish - begin))
    return pairs


def _mean(pairs: Sequence[tuple[float, float]]) -> float:
    return sum(value * sec for value, sec in pairs) / sum(sec for _, sec in pairs)


def _outside(pairs: Sequence[tuple[float, float]], low: float, high: float) -> float:
    return sum(sec for value, sec in pairs if not low <= value <= high)


def compute_daily_metrics(
    samples: Sequence[SampleRecord],
    day: date,
    timezone: str,
    max_gap_seconds: float,
    ranges: Mapping[str, tuple[float, float]],
) -> DailyMetrics:
    start, end = day_bounds(day, timezone)
    segments = _segments([s for s in samples if _counts(s)], start, end, max_gap_seconds)
    held = _weighted(segments)
    light = held.get(PPFD_KEY, [])
    covered = sum(finish - begin for begin, finish, _ in segments)
    return DailyMetrics(
        date=day.isoformat(),
        timezone=timezone,
        coverage=covered / (end - start),
        sample_count=len(segments),
        means={key: _mean(pairs) for key, pairs in sorted(held.items())},
        out_of_range_seconds={
            key: _outside(pairs, *ranges[key]) for key, pairs in held.items() if key in ranges
        },
        dli=sum(v * sec for v, sec in light) / 1e6 if light else None,
        dli_coverage=sum(sec for _, sec in light) / (end - start),
        gaps=_gaps(((begin, finish) for begin, finish, _ in segments), start, end),
    )
