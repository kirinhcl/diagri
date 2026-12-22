"""Pure helpers for timed schedules: which step is in force, and the names its write goes by."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from growbridge.archive.models import Channel, RunSheet, TimedAction


def due_action(
    actions: Iterable[TimedAction], channel: Channel, minute: int
) -> tuple[TimedAction, int]:
    """The action in force at ``minute`` of the day and how many days back it was due."""
    ordered = sorted((a for a in actions if a.channel is channel), key=lambda a: a.minute)
    due = [action for action in ordered if action.minute <= minute]
    return (due[-1], 0) if due else (ordered[-1], 1)


def care_steps(sheet: RunSheet) -> list[TimedAction]:
    """Every care step with its care rule's id in front of its own, ``<care id>/<step id>``.

    A step id is unique only within its care rule, and the id goes into the write's cause and so
    into its request id: two care rules with an ``on`` step on one channel at one level would
    otherwise share a request id on a day, and the second write would be filed as a retry of the
    first. Planning names a care step the same way in its findings."""
    return [
        step.model_copy(update={"id": f"{rule.id}/{step.id}"})
        for rule in sheet.care_rules
        for step in rule.schedule
    ]


def slot_day(sheet: RunSheet, at: float, days_back: int) -> str:
    local = datetime.fromtimestamp(at, ZoneInfo(sheet.timezone))
    return (local.date() - timedelta(days=days_back)).isoformat()
