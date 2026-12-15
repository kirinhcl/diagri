"""Hours a day a channel is on, counted from its timed actions."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from growbridge.archive.models import TimedAction, scheduled_level

MINUTES_PER_DAY = 1440
TOLERANCE_MINUTES = 5  # a sheet within this many minutes of the wanted hours applies them
MAX_SAMPLE_GAP_SECONDS = 900  # a longer silence between two samples is not known to be on or off
DELIVERED_TOLERANCE_MINUTES = 15  # a day this far from the wanted hours is a deviation

TimedSample = tuple[float, Mapping[str, Any]]  # (UTC seconds, the sample's ``data``)


def minutes_on(actions: Sequence[TimedAction]) -> int:
    """Minutes of the day at a non-zero level; the last action of the day holds until the
    first of the next, as in ``scheduled_level``."""
    return sum(
        1 for minute in range(MINUTES_PER_DAY) if (scheduled_level(actions, minute) or 0) > 0
    )


def _midnight(day: date, zone: tzinfo) -> float:
    return datetime.combine(day, time(), zone).timestamp()


def hours_by_day(points: Sequence[tuple[float, int | None]], timezone: str) -> dict[date, float]:
    """Hours the level was non-zero on each complete local day of ``timezone``.

    ``points`` are (UTC seconds, recorded level); a level holds from its point to the next one,
    unless the next is more than ``MAX_SAMPLE_GAP_SECONDS`` later or the level is unrecorded
    (None): that span is unknown. A day is complete, and returned, only when its whole length
    (23, 24 or 25 hours across a clock change) is known.
    """
    zone = ZoneInfo(timezone)
    known: dict[date, float] = defaultdict(float)
    on: dict[date, float] = defaultdict(float)
    ordered = sorted(points, key=lambda point: point[0])
    for (start, level), (end, _) in zip(ordered, ordered[1:], strict=False):
        if level is None or not 0 < end - start <= MAX_SAMPLE_GAP_SECONDS:
            continue
        cursor = start
        while cursor < end:
            day = datetime.fromtimestamp(cursor, zone).date()
            stop = min(end, _midnight(day + timedelta(days=1), zone))
            if stop <= cursor:  # a midnight skipped by a clock change
                stop = end
            known[day] += stop - cursor
            if level > 0:
                on[day] += stop - cursor
            cursor = stop
    return {
        day: on[day] / 3600
        for day in sorted(known)
        if abs(known[day] - (_midnight(day + timedelta(days=1), zone) - _midnight(day, zone)))
        < 1e-6
    }


def is_clock_change_day(day: date, timezone: str) -> bool:
    """Whether the local ``day`` of ``timezone`` is not 24 hours long (a clock change)."""
    zone = ZoneInfo(timezone)
    length = _midnight(day + timedelta(days=1), zone) - _midnight(day, zone)
    return abs(length - 86400) > 1e-6
