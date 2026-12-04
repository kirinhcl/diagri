"""Whether the device's readings are fresh, and how often the auto-resume check reads the device.

The executor pauses a running stage whose readings went stale (``readings_stale``); the runtime's
auto-resume step uses the same test before it lets a paused stage run again. Both measure on the
monotonic clock, so a wall-clock step cannot make an old reading look new.
"""

from collections.abc import Sequence

from growbridge.ports import Reading

AUTO_CHECK_SECONDS = 30.0  # the auto-resume check reads the device at most this often


def newest_valid(readings: Sequence[Reading]) -> float | None:
    """Monotonic time of the newest reading with a value and quality "ok"; None when none."""
    return max(
        (r.mono for r in readings if r.value is not None and r.quality == "ok"), default=None
    )


def readings_fresh(readings: Sequence[Reading], mono: float, limit: float) -> bool:
    """A valid reading arrived at most ``limit`` seconds before ``mono`` (both monotonic)."""
    newest = newest_valid(readings)
    return newest is not None and mono - newest <= limit
