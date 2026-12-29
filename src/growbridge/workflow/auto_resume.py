"""Which pauses the system may end on its own: those an outage, stale readings or a restart caused,
and those a pump-off-unconfirmed recovery left once the pump was confirmed off twice over.

A pause an operator made, or one that came from an unexpected device change, a feedback rule or
an alert, needs a person; resume refuses to overwrite what differs there. A pump-off-unconfirmed
recovery counts when its ``recovery_exit`` row records ``clearance`` ``edge_confirmed`` (the
interlock path's read-back and the edge's report of the run, ``recovery.py``). One left on the
read-back alone (``readback_only``: the edge's report was not in yet) counts once ``cleared``,
the caller's look at the evidence since the recovery's entry row, says it now holds."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import wraps
from typing import Any, TypeVar, cast

from growbridge.ports import Denied
from growbridge.workflow.states import StageState

AUTO_EVENTS = frozenset({"disconnect_affects", "readings_stale"})
OPERATOR_PAUSE = "pause"  # the history event of a pause that an operator asked for
PUMP_OFF_UNCONFIRMED = "pump_off_unconfirmed"  # the history event entering that recovery
EDGE_CONFIRMED, READBACK_ONLY = "edge_confirmed", "readback_only"  # recovery_exit's clearance
PUMP_OFF_CLEARED = "pump_off_cleared"  # the reason of a pause such a cleared recovery left
RECOVERY_REASONS = frozenset({"restart", PUMP_OFF_CLEARED})

Row = Mapping[str, Any]
Cleared = Callable[[Row], bool]  # given a recovery's entry row: the evidence holds now
Order = TypeVar("Order", bound=Callable[..., Awaitable[Any]])


def _never(_entry: Row) -> bool:
    return False


def assumed(_entry: Row) -> bool:
    """A ``Cleared`` for what may still happen: the evidence may come in later."""
    return True


def auto_resume_reason(history: Sequence[Row], cleared: Cleared = _never) -> str | None:
    """The reason the latest pause may be resumed automatically, or None when it may not.

    `history` is store.history rows in time order. The latest row entering paused decides;
    a restart that put a running stage into recovery counts as a reason, and one that put a
    paused stage into recovery defers to the pause before it. A pause that reached its longest
    wait (``max_wait_expired``) stays with a person, also across a later restart. ``cleared``
    is asked about a pump-off-unconfirmed recovery left on the read-back alone."""
    return _outage_reason(history, past_expiry=False, cleared=cleared)


def pause_cause(history: Sequence[Row], cleared: Cleared = _never) -> str | None:
    """The outage, stale readings or restart that caused the latest pause, or None.

    Like ``auto_resume_reason``, but a pause that reached its longest wait still has its
    cause: an operator resuming it may put back what the outage changed, and a restart's
    recovery may leave such differences for that resume."""
    return _outage_reason(history, past_expiry=True, cleared=cleared)


def evidence_entry(history: Sequence[Row]) -> Row | None:
    """When whether the latest pause may end by itself depends on the pump-off evidence (it
    came from a pump-off-unconfirmed recovery left on the read-back alone): that recovery's
    entry row, whose ``at`` the evidence is looked at since. None when the history decides."""
    asked: list[Row] = []

    def assume(entry: Row) -> bool:
        asked.append(entry)
        return True

    reason = _outage_reason(history, past_expiry=False, cleared=assume)
    return asked[-1] if asked and reason is not None else None


def paused_by_operator(history: Sequence[Row]) -> bool:
    """The latest pause is one an operator asked for (history event ``pause``), also once it
    reached its longest wait and across a restart that found the stage paused."""
    return _pause_origin(history, past_expiry=True, kept=True) == OPERATOR_PAUSE


def may_end_by_itself(history: Sequence[Row]) -> bool:
    """Whether the latest pause is one the system may end, now or once the pump-off evidence it
    waits for comes in; by the history alone, so something else may still block it. A person's
    pause of such a stage is a history row of its own (paused to paused, event ``pause``): being
    the latest one, it keeps the stage paused."""
    return auto_resume_reason(history, assumed) is not None


def any_pause(_history: Sequence[Row]) -> bool:
    return True


def before_kept(history: Sequence[Row]) -> Sequence[Row] | None:
    """For a paused stage: the history up to a person's request to keep it paused, made since it
    last entered ``paused``; None without one."""
    for at in range(len(history) - 1, -1, -1):
        row = history[at]
        if (row["from"], row["to"]) != ("paused", "paused"):
            return None
        if row["event"] == OPERATOR_PAUSE:
            return history[:at]
    return None


def given_again_after(overtaken_by: Callable[[Sequence[Row]], bool]) -> Callable[[Order], Order]:
    """Around a person's order to take writing away (only such an order: never one that gives it
    back). When the stage was paused while the order waited, the order was refused because the
    stage changed; it is then given once more, to the stage as it is now, if ``overtaken_by`` says
    so of the stage's history. An order given to a paused stage is not repeated."""

    def wrap(order: Order) -> Order:
        @wraps(order)
        async def run(service: Any, stage_id: str, *args: Any, **kwargs: Any) -> Any:
            before = service.store.find_stage(stage_id)
            try:
                return await order(service, stage_id, *args, **kwargs)
            except Denied as error:
                if error.reason != "stage_changed_concurrently":
                    raise
                was, now = before.state, service.store.stage(stage_id).state
                if was is StageState.PAUSED or now is not StageState.PAUSED:
                    raise
                if not overtaken_by(service.store.history(stage_id)):
                    raise
            return await order(service, stage_id, *args, **kwargs)

        return cast(Order, run)

    return wrap


def _outage_reason(history: Sequence[Row], *, past_expiry: bool, cleared: Cleared) -> str | None:
    origin = _pause_origin(history, past_expiry=past_expiry, cleared=cleared)
    return origin if origin in AUTO_EVENTS or origin in RECOVERY_REASONS else None


def _pause_origin(
    history: Sequence[Row], *, past_expiry: bool, cleared: Cleared = _never, kept: bool = False
) -> str | None:
    """The event that caused the latest pause: ``restart`` for a restart that found the stage
    running, ``pump_off_cleared`` for an edge-confirmed pump-off-unconfirmed recovery that found
    it running, ``recovery_check`` for a recovery another event started, None without a pause.
    Such a restart or cleared recovery that found the stage paused defers to the pause before
    it; ``past_expiry``
    also skips the paused-to-paused rows, such as a pause that reached its longest wait leaves;
    with ``kept`` a person's pause of a paused stage still counts among them."""

    def decides(row: Row) -> bool:
        skipped = past_expiry and row["from"] == "paused"
        return row["to"] == "paused" and (not skipped or (kept and row["event"] == OPERATOR_PAUSE))

    rows = list(history)
    while True:
        entering = next((i for i in range(len(rows) - 1, -1, -1) if decides(rows[i])), None)
        if entering is None:
            return None
        event = str(rows[entering]["event"])
        if event != "recovery_exit":
            return event
        entry = _recovery_entry(rows, entering)
        if entry is None:
            return "recovery_check"
        cause = _recovery_cause(rows[entry], rows[entering], cleared)
        origin = rows[entry]["from"]
        if cause is not None and origin == "running":
            return cause
        if cause is None or origin != "paused":
            return "recovery_check"
        rows = rows[:entry]


def _recovery_cause(entry: Row, exit_row: Row, cleared: Cleared) -> str | None:
    """Whether a recovery that entered at ``entry`` and left at ``exit_row`` may leave what it
    found to the resume path: ``restart`` for a restart, ``pump_off_cleared`` for a
    pump-off-unconfirmed one the read-back and the edge's report cleared, at its exit or, left
    on the read-back alone, since (``cleared``); None for any other."""
    if entry["event"] == "restart":
        return "restart"
    if entry["event"] != PUMP_OFF_UNCONFIRMED:
        return None
    clearance = (exit_row.get("detail") or {}).get("clearance")
    if clearance == EDGE_CONFIRMED or (clearance == READBACK_ONLY and cleared(entry)):
        return PUMP_OFF_CLEARED
    return None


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
