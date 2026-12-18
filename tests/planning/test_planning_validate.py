import pytest

from growbridge.archive.models import (
    LEVEL_RANGES,
    CareRule,
    Channel,
    ChannelPlan,
    Condition,
    ManualTask,
    Ownership,
    ProtectionRule,
    RuleAction,
    SamplingPlan,
    TimedAction,
)
from growbridge.planning.validate import protection_sensor_findings, validate_run_sheet
from growbridge.ports import Capabilities
from growbridge.sim.fixtures import humidity_rule, make_run_sheet, make_safety
from growbridge.vocab import load_catalog, packaged_text

CAPS = Capabilities(
    version="test",
    sensors={"humi": "%", "temp": "C"},
    level_ranges=dict(LEVEL_RANGES),
    outlets={},
)


def codes(findings, *, blocking=None):
    return [f.code for f in findings if blocking is None or f.blocking is blocking]


def sheet_with_plan(channel, **plan):
    base = make_run_sheet()
    others = tuple(p for p in base.channels if p.channel is not channel)
    return base.model_copy(update={"channels": (*others, ChannelPlan(channel=channel, **plan))})


def test_default_run_sheet_has_no_blocking_findings():
    findings = validate_run_sheet(make_run_sheet(), CAPS, make_safety())
    assert codes(findings, blocking=True) == []


def test_default_run_sheet_reports_missing_tolerance_as_hint():
    findings = validate_run_sheet(make_run_sheet(), CAPS)
    assert "missing_tolerance" in codes(findings, blocking=False)


def test_valid_feedback_rule_passes():
    sheet = make_run_sheet(feedback_rules=(humidity_rule(),))
    assert codes(validate_run_sheet(sheet, CAPS), blocking=True) == []


def test_unknown_sensor_blocks():
    sheet = make_run_sheet(feedback_rules=(humidity_rule(sensor="co2"),))
    assert "unknown_sensor" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_unit_mismatch_blocks():
    sheet = make_run_sheet(feedback_rules=(humidity_rule(unit="C"),))
    assert "unit_mismatch" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_safety_rule_with_unknown_sensor_or_unit_blocks():
    rule = make_safety().rules[0]
    bad_sensor = make_safety(rules=(rule.model_copy(update={"sensor": "co2"}),))
    bad_unit = make_safety(rules=(rule.model_copy(update={"unit": "F"}),))
    assert "unknown_sensor" in codes(validate_run_sheet(make_run_sheet(), CAPS, bad_sensor))
    assert "unit_mismatch" in codes(validate_run_sheet(make_run_sheet(), CAPS, bad_unit))


def test_the_protection_sensor_check_runs_on_a_safety_configuration_alone():
    """Approving a safety configuration (control) uses this, with no run sheet at hand."""
    rule = make_safety().rules[0]
    safety = make_safety(
        rules=(
            rule.model_copy(update={"id": "x", "sensor": "co2"}),
            rule.model_copy(update={"id": "y", "unit": "F"}),
            rule,
        )
    )

    found = protection_sensor_findings(safety, CAPS.sensors)

    assert [(f.code, f.params["rule"]) for f in found] == [
        ("unknown_sensor", "x"),
        ("unit_mismatch", "y"),
    ]
    sensor_codes = {"unknown_sensor", "unit_mismatch"}
    in_sheet = validate_run_sheet(make_run_sheet(), CAPS, safety)
    assert found == [f for f in in_sheet if f.code in sensor_codes]


def test_planning_action_on_device_managed_channel_blocks():
    sheet = sheet_with_plan(Channel.LIGHT, ownership=Ownership.DEVICE)
    findings = validate_run_sheet(sheet, CAPS)
    assert "device_owned_write" in codes(findings, blocking=True)


def test_device_owned_channel_without_actions_is_fine():
    sheet = sheet_with_plan(Channel.FAN, ownership=Ownership.DEVICE)
    assert "device_owned_write" not in codes(validate_run_sheet(sheet, CAPS))


def test_pump_owned_by_device_blocks():
    sheet = sheet_with_plan(Channel.PUMP, ownership=Ownership.DEVICE)
    assert "pump_device_owned" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_other_device_owned_channels_do_not_trip_the_pump_check():
    sheet = sheet_with_plan(Channel.FAN, ownership=Ownership.DEVICE)
    assert "pump_device_owned" not in codes(validate_run_sheet(sheet, CAPS))


def test_host_owned_pump_does_not_trip_the_pump_check():
    sheet = sheet_with_plan(Channel.PUMP, ownership=Ownership.HOST)
    assert "pump_device_owned" not in codes(validate_run_sheet(sheet, CAPS))


def test_sheet_without_a_pump_plan_blocks():
    base = make_run_sheet()
    channels = tuple(plan for plan in base.channels if plan.channel is not Channel.PUMP)
    sheet = base.model_copy(update={"channels": channels})
    assert "pump_device_owned" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_feedback_action_on_device_channel_blocks():
    sheet = sheet_with_plan(Channel.EXHAUST, ownership=Ownership.DEVICE).model_copy(
        update={"feedback_rules": (humidity_rule(),)}
    )
    assert "device_owned_write" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_action_on_channel_missing_from_plan_blocks():
    base = make_run_sheet()
    channels = tuple(p for p in base.channels if p.channel is not Channel.LIGHT)
    sheet = base.model_copy(update={"channels": channels})
    assert "device_owned_write" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_planning_pump_start_blocks():
    pump_on = TimedAction(id="pump-on", channel=Channel.PUMP, at="08:00", level=1)
    sheet = make_run_sheet(timed_actions=(*make_run_sheet().timed_actions, pump_on))
    assert "pump_action" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_pump_start_via_feedback_end_care_or_safety_blocks():
    pump = RuleAction(channel=Channel.PUMP, level=1)
    feedback = make_run_sheet(feedback_rules=(humidity_rule(action=pump, release=None),))
    ending = make_run_sheet(end_actions=(pump,))
    care = make_run_sheet(
        care_rules=(
            CareRule(
                id="care",
                channel=Channel.PUMP,
                schedule=(TimedAction(id="c1", channel=Channel.PUMP, at="01:00", level=1),),
            ),
        )
    )
    protection = ProtectionRule(
        id="p",
        sensor="temp",
        unit="C",
        validity_seconds=20,
        trigger=Condition(op=">", value=35),
        duration_seconds=30,
        action=pump,
    )
    for sheet, safety in (
        (feedback, None),
        (ending, None),
        (care, None),
        (make_run_sheet(), make_safety(rules=(protection,))),
    ):
        assert "pump_action" in codes(validate_run_sheet(sheet, CAPS, safety), blocking=True)


def test_pump_off_is_allowed():
    off = TimedAction(id="pump-off", channel=Channel.PUMP, at="08:00", level=0)
    sheet = make_run_sheet(timed_actions=(*make_run_sheet().timed_actions, off))
    assert "pump_action" not in codes(validate_run_sheet(sheet, CAPS))


def test_humidity_feedback_changing_light_is_blocked():
    rule = humidity_rule(action=RuleAction(channel=Channel.LIGHT, level=20), release=None)
    sheet = make_run_sheet(feedback_rules=(rule,))
    assert "humidity_exhaust_only" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_humidity_feedback_release_on_other_channel_is_blocked():
    rule = humidity_rule(release=RuleAction(channel=Channel.FAN, level=1))
    sheet = make_run_sheet(feedback_rules=(rule,))
    assert "humidity_exhaust_only" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


MOIST = load_catalog(
    packaged_text()
    + """
[[variable]]
id = "leaf_air_moisture"
kind = "sensor"
label_en = "Leaf air moisture"
label_zh = "叶面空气湿度"
quantity = "relative_humidity"
unit = "%"
aliases = ["moist"]
"""
)


def _light_rule(sensor):
    return humidity_rule(
        sensor=sensor, action=RuleAction(channel=Channel.LIGHT, level=20), release=None
    )


def test_catalog_humidity_name_is_exhaust_only():
    sheet = make_run_sheet(feedback_rules=(_light_rule("moist"),))
    assert "humidity_exhaust_only" in codes(
        validate_run_sheet(sheet, CAPS, catalog=MOIST), blocking=True
    )


def test_substring_rule_still_blocks_unknown_names():
    sheet = make_run_sheet(feedback_rules=(_light_rule("rh"),))
    assert "humidity_exhaust_only" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_catalog_never_unblocks():
    sheet = make_run_sheet(feedback_rules=(_light_rule("humi"),))
    assert "humidity_exhaust_only" in codes(validate_run_sheet(sheet, CAPS), blocking=True)
    assert "humidity_exhaust_only" in codes(
        validate_run_sheet(sheet, CAPS, catalog=MOIST), blocking=True
    )


def test_temperature_feedback_may_change_light():
    rule = humidity_rule(
        id="t",
        sensor="temp",
        unit="C",
        action=RuleAction(channel=Channel.LIGHT, level=30),
        release=RuleAction(channel=Channel.LIGHT, level=60),
    )
    sheet = make_run_sheet(feedback_rules=(rule,))
    assert "humidity_exhaust_only" not in codes(validate_run_sheet(sheet, CAPS))


def test_same_channel_same_priority_different_level_is_conflict():
    a = humidity_rule(id="a")
    b = humidity_rule(id="b", action=RuleAction(channel=Channel.EXHAUST, level=60))
    sheet = make_run_sheet(feedback_rules=(a, b))
    assert "rule_conflict" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_conflict_resolved_by_priority_or_equal_level():
    a = humidity_rule(id="a", priority=1)
    b = humidity_rule(id="b", action=RuleAction(channel=Channel.EXHAUST, level=60))
    same = humidity_rule(id="c")
    by_priority = make_run_sheet(feedback_rules=(a, b))
    equal_level = make_run_sheet(feedback_rules=(humidity_rule(id="a"), same))
    assert "rule_conflict" not in codes(validate_run_sheet(by_priority, CAPS))
    assert "rule_conflict" not in codes(validate_run_sheet(equal_level, CAPS))


def test_feedback_overlapping_protection_with_other_level_is_safety_conflict():
    rule = humidity_rule(
        id="warm",
        sensor="temp",
        unit="C",
        trigger=Condition(op=">", value=30),
        recover=Condition(op="<", value=25),
        action=RuleAction(channel=Channel.LIGHT, level=80),
        release=None,
    )
    sheet = make_run_sheet(feedback_rules=(rule,))
    findings = validate_run_sheet(sheet, CAPS, make_safety())
    assert "safety_conflict" in codes(findings, blocking=True)


def test_feedback_with_disjoint_range_from_protection_is_not_conflict():
    rule = humidity_rule(
        id="cool",
        sensor="temp",
        unit="C",
        trigger=Condition(op="<", value=20),
        recover=Condition(op=">", value=24),
        action=RuleAction(channel=Channel.LIGHT, level=80),
        release=None,
    )
    sheet = make_run_sheet(feedback_rules=(rule,))
    assert "safety_conflict" not in codes(validate_run_sheet(sheet, CAPS, make_safety()))


def release_rule(recover: Condition):
    """Dims the light to protection's own 0 when warm, so only its release can clash."""
    return humidity_rule(
        id="warm-dim",
        sensor="temp",
        unit="C",
        trigger=Condition(op=">", value=25),
        recover=recover,
        action=RuleAction(channel=Channel.LIGHT, level=0),
        release=RuleAction(channel=Channel.LIGHT, level=60),
    )


def test_validate_blocks_a_release_that_contradicts_a_protection():
    sheet = make_run_sheet(feedback_rules=(release_rule(Condition(op="<", value=38)),))

    found = [
        f for f in validate_run_sheet(sheet, CAPS, make_safety()) if f.code == "safety_conflict"
    ]

    assert [(f.blocking, f.variant) for f in found] == [(True, "release")]
    assert found[0].params == {
        "rule": "warm-dim",
        "protection": "overheat-light-off",
        "channel": "light",
        "level": 60,
        "protection_level": 0,
    }


def test_validate_allows_a_release_that_cannot_meet_the_protection():
    sheet = make_run_sheet(feedback_rules=(release_rule(Condition(op="<", value=20)),))
    assert "safety_conflict" not in codes(validate_run_sheet(sheet, CAPS, make_safety()))


def test_validate_allows_a_rule_on_another_sensor_on_the_protected_channel():
    rule = humidity_rule(
        id="humid-light",
        action=RuleAction(channel=Channel.LIGHT, level=80),
        release=RuleAction(channel=Channel.LIGHT, level=60),
    )
    sheet = make_run_sheet(feedback_rules=(rule,))
    assert "safety_conflict" not in codes(validate_run_sheet(sheet, CAPS, make_safety()))


def test_sampling_problems_block():
    for plan in (
        SamplingPlan(interval_seconds=0, max_gap_seconds=120),
        SamplingPlan(interval_seconds=60, max_gap_seconds=30),
    ):
        sheet = make_run_sheet(sampling=plan)
        assert "sampling" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_rule_validity_shorter_than_sampling_interval_blocks():
    sheet = make_run_sheet(
        sampling=SamplingPlan(interval_seconds=60, max_gap_seconds=300),
        feedback_rules=(humidity_rule(validity_seconds=20),),
    )
    assert "sampling" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_non_positive_duration_blocks():
    sheet = make_run_sheet(duration_seconds=0)
    assert "duration" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_non_positive_rule_duration_blocks():
    sheet = make_run_sheet(feedback_rules=(humidity_rule(duration_seconds=0),))
    assert "duration" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_non_positive_wait_blocks():
    sheet = make_run_sheet(max_wait_seconds=0)
    assert "wait" in codes(validate_run_sheet(sheet, CAPS), blocking=True)


def test_manual_task_is_a_hint_not_a_block():
    task = ManualTask(id="water", kind="irrigation", at="09:00")
    findings = validate_run_sheet(make_run_sheet(manual_tasks=(task,)), CAPS)
    manual = [f for f in findings if f.code == "manual_task"]
    assert len(manual) == 1
    assert manual[0].blocking is False
    assert "water" in manual[0].message


def test_tolerance_given_removes_hint_for_that_channel():
    base = make_run_sheet()
    channels = tuple(p.model_copy(update={"max_tolerance_seconds": 600}) for p in base.channels)
    findings = validate_run_sheet(base.model_copy(update={"channels": channels}), CAPS)
    assert "missing_tolerance" not in codes(findings)


def test_level_outside_device_range_blocks():
    narrow = CAPS.model_copy(update={"level_ranges": {**CAPS.level_ranges, Channel.LIGHT: (0, 50)}})
    findings = validate_run_sheet(make_run_sheet(), narrow)
    assert "level_range" in codes(findings, blocking=True)


# --- the controller's minimum (design 2026-12-07-exhaust-minimum) -------------------------------

MIN_25 = CAPS.model_copy(update={"min_running_levels": {Channel.EXHAUST: 25}})


def with_exhaust_at(level):
    action = TimedAction(id="exhaust-step", channel=Channel.EXHAUST, at="08:00", level=level)
    return make_run_sheet(timed_actions=(*make_run_sheet().timed_actions, action))


def test_an_exhaust_level_below_the_controller_minimum_blocks():
    findings = validate_run_sheet(with_exhaust_at(20), MIN_25)

    assert codes(findings, blocking=True).count("level_below_minimum") == 1


def test_a_release_below_the_controller_minimum_blocks():
    rule = humidity_rule(release=RuleAction(channel=Channel.EXHAUST, level=20))

    findings = validate_run_sheet(make_run_sheet(feedback_rules=(rule,)), MIN_25)

    found = [f for f in findings if f.code == "level_below_minimum"]
    assert [(f.params["source_kind"], f.params["level"]) for f in found] == [
        ("feedback_release", 20)
    ]


@pytest.mark.parametrize("level", [0, 25])
def test_an_exhaust_off_or_at_the_minimum_is_not_flagged(level):
    findings = validate_run_sheet(with_exhaust_at(level), MIN_25)

    assert "level_below_minimum" not in codes(findings)


def test_without_a_minimum_a_low_exhaust_is_not_flagged():
    findings = validate_run_sheet(with_exhaust_at(20), CAPS)

    assert "level_below_minimum" not in codes(findings)


# --- the device's pump limit (design 2026-12-18-run-sheet-pump-limit-finding) -------------------

PUMP_5 = CAPS.model_copy(update={"max_pump_seconds": 5.0})


def with_irrigation(**task):
    return make_run_sheet(
        manual_tasks=(ManualTask(id="water", kind="irrigation", at="09:00", **task),)
    )


def test_an_irrigation_longer_than_the_pump_limit_blocks():
    findings = validate_run_sheet(with_irrigation(seconds=10), PUMP_5)

    found = [f for f in findings if f.code == "irrigation_too_long"]
    assert len(found) == 1
    assert found[0].blocking is True
    assert found[0].params == {
        "task_id": "water",
        "at_local": "09:00",
        "seconds": 10,
        "max_seconds": 5,
    }


def test_an_automatic_irrigation_longer_than_the_pump_limit_blocks():
    findings = validate_run_sheet(with_irrigation(seconds=10, automatic=True), PUMP_5)

    assert codes(findings, blocking=True).count("irrigation_too_long") == 1


@pytest.mark.parametrize(
    ("task", "caps"),
    [
        ({"seconds": 5}, PUMP_5),  # at the limit: the control service allows it
        ({}, PUMP_5),  # watering by hand runs no pump
        ({"seconds": 10}, CAPS),  # no limit stated (test doubles only)
    ],
)
def test_an_irrigation_within_or_without_a_limit_is_not_flagged(task, caps):
    findings = validate_run_sheet(with_irrigation(**task), caps)

    assert "irrigation_too_long" not in codes(findings)


def test_validation_does_not_mutate_inputs():
    sheet = make_run_sheet(feedback_rules=(humidity_rule(),))
    before = sheet.digest()
    validate_run_sheet(sheet, CAPS, make_safety())
    assert sheet.digest() == before
