"""One accepted pump run of the control service (service.py), held until its pump-off is done."""

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from growbridge.archive.models import ActionState

if TYPE_CHECKING:
    from growbridge.archive.models import ActionRecord


@dataclass(eq=False)
class PumpRun:
    """One accepted pump run, run in its own task so no caller's cancel reaches its pump-off.
    ``ended`` is its end marker; ``why`` says why it was ended (text, task_end code, params)."""

    request_id: str
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    why: tuple[str, str, dict[str, Any]] | None = None
    task: "asyncio.Task[ActionRecord] | None" = None
    caller_left: bool = False  # the caller was cancelled: nobody takes the run's result


def void_update(run: PumpRun) -> dict[str, Any]:
    """The record update for ``run`` ended before its pump-on was written: VOID, with the code
    of the path that ended it."""
    reason, code, _ = run.why or ("ended", "other", {})
    return {
        "state": ActionState.VOID,
        "error": f"ended before the pump was switched on: {reason}",
        "error_code": "void_cycle_ended",
        "error_params": {"end_code": code},
    }
