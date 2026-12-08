"""Hours a day a channel is on, counted from its timed actions."""

from __future__ import annotations

from collections.abc import Sequence

from growbridge.archive.models import TimedAction, scheduled_level

MINUTES_PER_DAY = 1440
TOLERANCE_MINUTES = 5  # a sheet within this many minutes of the wanted hours applies them


def minutes_on(actions: Sequence[TimedAction]) -> int:
    """Minutes of the day at a non-zero level; the last action of the day holds until the
    first of the next, as in ``scheduled_level``."""
    return sum(
        1 for minute in range(MINUTES_PER_DAY) if (scheduled_level(actions, minute) or 0) > 0
    )
