"""Whether a run sheet needs the host to write to the device at all."""

from collections.abc import Iterator

from growbridge.archive.models import Channel, RuleAction, RunSheet


def _actions(sheet: RunSheet) -> Iterator[RuleAction | object]:
    yield from sheet.timed_actions
    for rule in sheet.feedback_rules:
        yield rule.action
        if rule.release is not None:
            yield rule.release
    for care in sheet.care_rules:
        yield from care.schedule
    yield from sheet.end_actions


def needs_device_writes(sheet: RunSheet) -> bool:
    """True when the host will write: any timed, feedback, care or end action on a channel the
    host owns (a pump-off end action only makes sure the pump is off, so it does not count),
    or a planned irrigation with a duration. A sheet that only observes needs no writes."""
    hosted = set(sheet.host_channels())
    for action in _actions(sheet):
        if action.channel not in hosted:
            continue
        if action.channel is Channel.PUMP and action.level == 0 and action in sheet.end_actions:
            continue
        return True
    return any(task.seconds is not None for task in sheet.manual_tasks)


def has_automatic_irrigation(sheet: RunSheet) -> bool:
    """True when a planned irrigation on the sheet is to be started by the host itself."""
    return any(task.automatic for task in sheet.manual_tasks)
