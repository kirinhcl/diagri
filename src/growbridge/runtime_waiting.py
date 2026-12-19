"""What the alert for a waiting stage says and carries (split out of ``runtime``)."""

import json
from collections.abc import Mapping
from typing import Any

from growbridge.executor.freshness import AUTO_CHECK_SECONDS
from growbridge.workflow.states import StageState

RECOVERY_EXIT = "recovery_exit"  # the history event of a pause a recovery left


def awaiting_pump_off_report(workflow: Any, item: Mapping[str, Any], now: float) -> bool:
    """A pause a pump-off-unconfirmed recovery left on the read-back alone, less than one
    automatic check (``AUTO_CHECK_SECONDS``) after it left: the edge's report of the run is
    taken after the recovery check in the same tick, so the pause may still end by itself.
    Its ``stage_waiting`` alert waits that long; after it, a stage still paused alerts."""
    return (
        item["state"] == StageState.PAUSED.value
        and item["event"] == RECOVERY_EXIT
        and now - float(item["at"]) < AUTO_CHECK_SECONDS
        and workflow.awaits_pump_off_evidence(item["stage_id"])
    )


def waiting_message(item: Mapping[str, Any]) -> str:
    """Why a stage waits: its state, the event that put it there and what the event carried."""
    detail = {
        name: value
        for name, value in item["detail"].items()
        if name != "right_number" and value != item["event"]
    }
    text = f"Stage {item['stage_id']} is {item['state']} after {item['event']}"
    return f"{text}: {json.dumps(detail, sort_keys=True)}" if detail else text


def waiting_params(item: Mapping[str, Any]) -> dict[str, object]:
    """The params of the ``stage_waiting`` alert: the history entry as stored."""
    return {
        "stage_id": item["stage_id"],
        "entry_id": item["entry"],
        "state": item["state"],
        "event": item["event"],
        "detail": item["detail"],
    }
