"""Stage plans: what a change of stage state consists of.

Re-exported from ``growbridge.workflow.store``; import them from there.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from growbridge.archive.models import Channel, RightKind, RuleAction, RunSheet
from growbridge.ports import Difference, RightScope, StageEvent, StageEventKind
from growbridge.workflow.states import StageState
from growbridge.workflow.store_rows import StageRow

S = StageState


@dataclass(frozen=True)
class Grant:
    kind: RightKind
    column: str  # the StageRow column that receives the new right number
    operator: str | None = None


Hook = Callable[[StageRow], None]


@dataclass(frozen=True)
class Plan:
    """Enter ``state``: hand over ``handover`` rights first, then grant ``grants``, then save."""

    state: StageState
    event: str
    updates: dict[str, Any] = field(default_factory=dict)
    handover: tuple[int, ...] = ()
    grants: tuple[Grant, ...] = ()
    reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    round_effect: Literal["started", "ended", "stopped", "to_review"] | None = None
    sheet: RunSheet | None = None  # governs the new rights when the run sheet changes
    extra: Hook | None = None  # more records, written inside the same transaction
    check: Callable[[], None] | None = None  # may refuse, first in that transaction


def held(*numbers: int | None) -> tuple[int, ...]:
    return tuple(number for number in numbers if number is not None)


def care_if_missing(stage: StageRow) -> tuple[Grant, ...]:
    return () if stage.care_right is not None else (Grant(RightKind.CARE, "care_right"),)


def describe(diffs: Sequence[Difference]) -> str:
    return ", ".join(f"{d.channel.value}.{d.field} {d.expected} != {d.actual}" for d in diffs)


def right_scope(stage: StageRow, sheet: RunSheet, kind: RightKind) -> RightScope | None:
    hosted: tuple[Channel, ...] = sheet.host_channels()
    base = {"device_id": sheet.device_id, "experiment_id": stage.experiment_id}
    base["stage_id"] = stage.stage_id
    if kind is RightKind.MANUAL:
        return RightScope(**base, channels=hosted)
    if kind is RightKind.STAGE:
        return RightScope(**base, run_sheet_digest=sheet.digest(), channels=hosted)
    steps = [step for rule in sheet.care_rules for step in rule.schedule if step.channel in hosted]
    if not steps:
        return None  # a run sheet without care rules gets no care right
    levels = tuple(dict.fromkeys(RuleAction(channel=s.channel, level=s.level) for s in steps))
    channels = tuple(dict.fromkeys(step.channel for step in steps))
    return RightScope(**base, run_sheet_digest=sheet.digest(), channels=channels, levels=levels)


def pause_plan(stage: StageRow, event: str, now: float) -> Plan:
    updates = {"right_number": None, "paused_at": now}
    return Plan(S.PAUSED, event, updates, handover=held(stage.right_number), reason=event)


def recovery_plan(stage: StageRow, event: str) -> Plan:
    """Old writes or the pump cannot be confirmed: nothing may write until it is checked."""
    cleared = {"right_number": None, "manual_right": None, "care_right": None}
    return Plan(
        S.RECOVERY_CHECK,
        event,
        updates={**cleared, "prior_state": stage.state, "onsite_checked": False},
        handover=held(stage.right_number, stage.manual_right, stage.care_right),
        reason=event,
    )


def end_actions_plan(stage: StageRow, event: StageEvent) -> Plan | None:
    if stage.state is not S.RUNNING or not stage.end_pending:
        return None
    if not event.detail.get("confirmed", False):
        return recovery_plan(stage, event.kind.value)
    return Plan(
        S.ENDED,
        event.kind.value,
        updates={"right_number": None, "end_pending": False},
        handover=held(stage.right_number),
        reason="stage ended",
        detail={"confirmed": True},
        round_effect="ended",
    )


def expiry_plan(outcome: StageState) -> Plan:
    """The longest wait is over: the run sheet says whether the stage stays paused or stops."""
    event = StageEventKind.MAX_WAIT_EXPIRED.value
    if outcome is S.STOPPED:
        updates = {"prior_state": None}
        return Plan(S.STOPPED, event, updates, detail={"on_expiry": "stop"}, round_effect="stopped")
    return Plan(S.PAUSED, event, detail={"on_expiry": "stay_paused"})
