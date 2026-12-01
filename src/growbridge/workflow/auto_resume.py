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
    paused stage into recovery defers to the pause before it. A pause that reached its longest
    wait (``max_wait_expired``) stays with a person, also across a later restart."""
    return _outage_reason(history, past_expiry=False)


def pause_cause(history: Sequence[Row]) -> str | None:
    """The outage, stale readings or restart that caused the latest pause, or None.

    Like ``auto_resume_reason``, but a pause that reached its longest wait still has its
    cause: an operator resuming it may put back what the outage changed, and a restart's
    recovery may leave such differences for that resume."""
    return _outage_reason(history, past_expiry=True)


def _outage_reason(history: Sequence[Row], *, past_expiry: bool) -> str | None:
    rows = list(history)
    while True:
        entering = next(
            (
                i
                for i in range(len(rows) - 1, -1, -1)
                if rows[i]["to"] == "paused" and not (past_expiry and rows[i]["from"] == "paused")
            ),
            None,
        )
        if entering is None:
            return None
        event = rows[entering]["event"]
        if event in AUTO_EVENTS:
            return str(event)
        if event != "recovery_exit":
            return None
        restart = _recovery_entry(rows, entering)
        if restart is None or rows[restart]["event"] != "restart":
            return None
        origin = rows[restart]["from"]
        if origin == "running":
            return "restart"
        if origin != "paused":
            return None
        rows = rows[:restart]


def recovery_entry_event(history: Sequence[Row]) -> str | None:
    """For a stage now in recovery_check: the event of the row that moved it in, looking back
    over chained recovery_check entries; None when no such row exists."""
    rows = list(history)
    entry = _recovery_entry(rows, len(rows))
    return None if entry is None else str(rows[entry]["event"])


def _recovery_entry(rows: Sequence[Row], exit_at: int) -> int | None:
    """The row that moved the stage into recovery_check before the exit row at `exit_at`;
    chained entries (a second restart while checking) lead back to the first one."""
    entry = next((i for i in range(exit_at - 1, -1, -1) if rows[i]["to"] == "recovery_check"), None)
    while entry is not None and rows[entry]["from"] == "recovery_check":
        entry = next(
            (i for i in range(entry - 1, -1, -1) if rows[i]["to"] == "recovery_check"), None
        )
    return entry


def pause_gap_seconds(history: Sequence[Row]) -> float | None:
    """The outage length the latest pause row records, when it records one."""
    for row in reversed(history):
        if row["to"] == "paused":
            seconds = (row.get("detail") or {}).get("seconds")
            return float(seconds) if isinstance(seconds, (int, float)) else None
    return None
