"""Whether the light gives light: stored samples classed as unknown, off, dark or lit, and the
trailing run of dark samples (design 2026-12-01-light-dark-alert).

Pure: works on rows of ``Archive.light_points`` and never reads the device. The thresholds are
fixed, so an alert can be recomputed from the raw samples.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from growbridge.outlets import light_level

MIN_LEVEL = 10  # %: a light below this is counted as off
FLOOR = 5.0  # µmol m⁻² s⁻¹: a light at MIN_LEVEL or more reading below this is dark
DURATION_SECONDS = 900.0  # a dark run this long opens the alert
MAX_GAP_SECONDS = 600.0  # dark samples further apart than this are not one run
WINDOW_SECONDS = 1800.0  # what one check reads
LOOKBACK_SECONDS = 86400.0  # how far back the start of a run is looked for

Kind = Literal["unknown", "off", "dark", "lit"]
EVIDENCE: frozenset[Kind] = frozenset({"dark", "lit"})


@dataclass(frozen=True)
class LightPoint:
    at: float
    kind: Kind
    level: int | None
    ppfd: float | None


@dataclass(frozen=True)
class DarkRun:
    first_at: float
    last_at: float
    level: int  # of the latest dark sample
    max_ppfd: float
    open_start: bool  # nothing before the run ended it: it may have begun before the rows read


def _number(value: object) -> float | None:
    """A finite number as a float; ``None`` for anything else, a bool included."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:  # an int beyond float range
        return None


def classify(level: int | None, ppfd: object) -> Kind:
    """Unknown without a known level and a finite PPFD; else off below MIN_LEVEL, dark below
    FLOOR, lit otherwise."""
    value = _number(ppfd)
    if level is None or value is None:
        return "unknown"
    if level < MIN_LEVEL:
        return "off"
    return "dark" if value < FLOOR else "lit"


def light_series(
    rows: Sequence[tuple[float, Mapping[str, Any]]], outlet: int | None
) -> list[LightPoint]:
    """Each row as a point; the level counts the switched ``outlet`` (``None``: not switched)."""
    points = []
    for at, data in rows:
        level = light_level(data, outlet)
        ppfd = _number(data.get("ppfd"))
        points.append(LightPoint(at, classify(level, ppfd), level, ppfd))
    return points


def _latest_index(points: Sequence[LightPoint]) -> int | None:
    return next((i for i in reversed(range(len(points))) if points[i].kind in EVIDENCE), None)


def latest_evidence(points: Sequence[LightPoint]) -> LightPoint | None:
    """The last dark or lit point: what the light did when it last was on."""
    index = _latest_index(points)
    return None if index is None else points[index]


def dark_run(points: Sequence[LightPoint]) -> DarkRun | None:
    """The dark run ending at the latest evidence; ``None`` when that is lit or there is none.

    Walking back, unknown points are skipped; an off or lit point ends the run, and so does a dark
    point more than MAX_GAP_SECONDS before the run's earliest dark point so far."""
    end = _latest_index(points)
    if end is None or points[end].kind != "dark":
        return None
    run = [points[end]]
    open_start = True
    for point in reversed(points[:end]):
        if point.kind == "unknown":
            continue
        if point.kind != "dark" or run[-1].at - point.at > MAX_GAP_SECONDS:
            open_start = False
            break
        run.append(point)
    return DarkRun(
        first_at=run[-1].at,
        last_at=run[0].at,
        level=int(run[0].level or 0),  # a dark point always has a level
        max_ppfd=max(float(p.ppfd or 0.0) for p in run),  # and a PPFD
        open_start=open_start,
    )
