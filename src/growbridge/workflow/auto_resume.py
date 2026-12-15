"""Which pauses the system may end on its own: those an outage, stale readings or a restart caused,
and those a pump-off-unconfirmed recovery left once the pump was confirmed off twice over.

A pause an operator made, or one that came from an unexpected device change, a feedback rule or
an alert, needs a person; resume refuses to overwrite what differs there. A pump-off-unconfirmed
recovery counts only when its ``recovery_exit`` row records ``clearance`` ``edge_confirmed``
(the interlock path's read-back and the edge's report of the run, ``recovery.py``)."""

from collections.abc import Mapping, Sequence
from typing import Any

AUTO_EVENTS = frozenset({"disconnect_affects", "readings_stale"})
OPERATOR_PAUSE = "pause"  # the history event of a pause that an operator asked for
PUMP_OFF_UNCONFIRMED = "pump_off_unconfirmed"  # the history event entering that recovery
EDGE_CONFIRMED, READBACK_ONLY = "edge_confirmed", "readback_only"  # recovery_exit's clearance
PUMP_OFF_CLEARED = "pump_off_cleared"  # the reason of a pause such a cleared recovery left
RECOVERY_REASONS = frozenset({"restart", PUMP_OFF_CLEARED})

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


def paused_by_operator(history: Sequence[Row]) -> bool:
    """The latest pause is one an operator asked for (history event ``pause``), also once it
    reached its longest wait and across a restart that found the stage paused."""
    return _pause_origin(history, past_expiry=True) == OPERATOR_PAUSE


def _outage_reason(history: Sequence[Row], *, past_expiry: bool) -> str | None:
    origin = _pause_origin(history, past_expiry=past_expiry)
    return origin if origin in AUTO_EVENTS or origin in RECOVERY_REASONS else None


def _pause_origin(history: Sequence[Row], *, past_expiry: bool) -> str | None:
    """The event that caused the latest pause: ``restart`` for a restart that found the stage
    running, ``pump_off_cleared`` for an edge-confirmed pump-off-unconfirmed recovery that found
    it running, ``recovery_check`` for a recovery another event started, None without a pause.
    Such a restart or cleared recovery that found the stage paused defers to the pause before
    it; ``past_expiry``
    also skips the paused-to-paused rows a pause that reached its longest wait leaves."""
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
        event = str(rows[entering]["event"])
        if event != "recovery_exit":
            return event
        entry = _recovery_entry(rows, entering)
        if entry is None:
            return "recovery_check"
        cause = _recovery_cause(rows[entry], rows[entering])
        origin = rows[entry]["from"]
        if cause is not None and origin == "running":
            return cause
        if cause is None or origin != "paused":
            return "recovery_check"
        rows = rows[:entry]


def _recovery_cause(entry: Row, exit_row: Row) -> str | None:
    """Whether a recovery that entered at ``entry`` and left at ``exit_row`` may leave what it
    found to the resume path: ``restart`` for a restart, ``pump_off_cleared`` for a
    pump-off-unconfirmed one the read-back and the edge's report cleared; None for any other."""
    if entry["event"] == "restart":
        return "restart"
    cleared = (exit_row.get("detail") or {}).get("clearance") == EDGE_CONFIRMED
    return PUMP_OFF_CLEARED if entry["event"] == PUMP_OFF_UNCONFIRMED and cleared else None


def recovery_entry_event(history: Sequence[Row]) -> str | None:
    """For a stage now in recovery_check: the event of the row that moved it in, looking back
    over chained recovery_check entries; None when no such row exists."""
    entry = recovery_entry(history)
    return None if entry is None else str(entry["event"])


def recovery_entry(history: Sequence[Row]) -> Row | None:
    """For a stage now in recovery_check: the row that moved it in (its ``at`` is when), looking
    back over chained recovery_check entries; None when no such row exists."""
    rows = list(history)
    entry = _recovery_entry(rows, len(rows))
    return None if entry is None else rows[entry]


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
