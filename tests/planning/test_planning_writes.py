from growbridge.archive.models import (
    CareRule,
    Channel,
    ChannelPlan,
    ManualTask,
    Ownership,
    RuleAction,
    TimedAction,
)
from growbridge.planning.writes import needs_device_writes
from growbridge.sim.fixtures import humidity_rule, make_run_sheet


def observe_only(**fields):
    """Light, exhaust and fan stay with the device; the pump is the host's but only ever off."""
    base = {
        "channels": (
            ChannelPlan(channel=Channel.LIGHT, ownership=Ownership.DEVICE),
            ChannelPlan(channel=Channel.EXHAUST, ownership=Ownership.DEVICE),
            ChannelPlan(channel=Channel.FAN, ownership=Ownership.DEVICE),
            ChannelPlan(channel=Channel.PUMP, ownership=Ownership.HOST, retained_level=0),
        ),
        "timed_actions": (),
    }
    return make_run_sheet(**{**base, **fields})


def test_host_timed_action_needs_writes():
    assert needs_device_writes(make_run_sheet())


def test_host_feedback_or_care_rule_needs_writes():
    feedback = observe_only(
        channels=(
            ChannelPlan(channel=Channel.LIGHT, ownership=Ownership.DEVICE),
            ChannelPlan(channel=Channel.EXHAUST, ownership=Ownership.HOST, retained_level=30),
            ChannelPlan(channel=Channel.FAN, ownership=Ownership.DEVICE),
            ChannelPlan(channel=Channel.PUMP, ownership=Ownership.HOST, retained_level=0),
        ),
        feedback_rules=(humidity_rule(),),
    )
    care = observe_only(
        channels=(
            ChannelPlan(channel=Channel.LIGHT, ownership=Ownership.HOST, retained_level=0),
            ChannelPlan(channel=Channel.EXHAUST, ownership=Ownership.DEVICE),
            ChannelPlan(channel=Channel.FAN, ownership=Ownership.DEVICE),
            ChannelPlan(channel=Channel.PUMP, ownership=Ownership.HOST, retained_level=0),
        ),
        care_rules=(
            CareRule(
                id="care",
                channel=Channel.LIGHT,
                schedule=(TimedAction(id="s1", channel=Channel.LIGHT, at="06:00", level=0),),
            ),
        ),
    )
    assert needs_device_writes(feedback)
    assert needs_device_writes(care)


def test_planned_irrigation_needs_writes():
    task = ManualTask(id="water", kind="irrigation", at="09:00", seconds=5)
    assert needs_device_writes(observe_only(manual_tasks=(task,)))


def test_device_owned_sheet_without_tasks_needs_no_writes():
    task = ManualTask(id="photo", kind="photo", at="09:00")
    assert not needs_device_writes(observe_only(manual_tasks=(task,)))


def test_pump_off_end_action_alone_needs_no_writes():
    sheet = observe_only(end_actions=(RuleAction(channel=Channel.PUMP, level=0),))
    assert not needs_device_writes(sheet)
