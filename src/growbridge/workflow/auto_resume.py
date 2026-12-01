"""Which pauses the system may end on its own: those an outage, stale readings or a restart caused.

A pause an operator made, or one that came from an unexpected device change, a feedback rule or
an alert, needs a person; resume refuses to overwrite what differs there."""

from collections.abc import Mapping, Sequence
from typing import Any

AUTO_EVENTS = frozenset({"disconnect_affects", "readings_stale"})

Row = Mapping[str, Any]


def auto_resume_reason(history: Sequence[Row]) -> str | None:
    """The reason the latest pause may be resumed automatically, or None when it may not.

    `history` is store.history rows in time order. The latest row entering paused decides;
    a restart that put a running stage into recovery counts as a reason, and one that put a
    paused stage into recovery defers to the pause before it."""
    rows = list(history)
    while True:
        entering = next(
            (i for i in range(len(rows) - 1, -1, -1) if rows[i]["to"] == "paused"), None
        )
        if entering is None:
            return None
        event = rows[entering]["event"]
        if event in AUTO_EVENTS:
            return str(event)
        if event != "recovery_exit":
            return None
        restart = next(
            (i for i in range(entering - 1, -1, -1) if rows[i]["event"] == "restart"), None
        )
        if restart is None:
            return None
        origin = rows[restart]["from"]
        if origin == "running":
            return "restart"
        if origin != "paused":
            return None
        rows = rows[:restart]


def pause_gap_seconds(history: Sequence[Row]) -> float | None:
    """The outage length the latest pause row records, when it records one."""
    for row in reversed(history):
        if row["to"] == "paused":
            seconds = (row.get("detail") or {}).get("seconds")
            return float(seconds) if isinstance(seconds, (int, float)) else None
    return None
