"""Approving a safety configuration refuses two or more protection rules that set one channel to
different levels: when both act, the device would switch between their levels every time each
rule re-asserts itself. The check is conservative: it does not try to tell whether the rules'
conditions can hold at once. A configuration stored before this check still loads and still
protects."""

import pytest

from growbridge.archive.models import STORED, Channel, RuleAction, SafetyConfig
from growbridge.ports import Denied
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_safety


def refused(call) -> Denied:
    with pytest.raises(Denied) as caught:
        call()
    return caught.value


def rule(rule_id: str, channel: Channel, level: int, sensor: str = "temp", unit: str = "C"):
    """The fixture's overheat rule with another id, sensor and action."""
    base = make_safety().rules[0]
    return base.model_copy(
        update={
            "id": rule_id,
            "sensor": sensor,
            "unit": unit,
            "action": RuleAction(channel=channel, level=level),
        }
    )


def nothing_approved(rig) -> bool:
    stored = rig.db.query("SELECT COUNT(*) AS n FROM control_safety")[0]["n"]
    return stored == 0 and rig.service.safety() is None and rig.service.protection_right() is None


async def test_two_rules_setting_one_channel_to_different_levels_are_refused(rig):
    config = make_safety(rules=(rule("hot-off", Channel.LIGHT, 0), rule("dim", Channel.LIGHT, 40)))

    error = refused(lambda: rig.service.approve_safety(config, "alice"))

    assert (error.code, error.reason) == ("approval_invalid", "safety_rules_conflict")
    assert error.params == {"channel": "light", "names": ["hot-off", "dim"]}
    assert "hot-off" in str(error) and "light" in str(error)
    assert nothing_approved(rig)


async def test_every_rule_on_the_conflicting_channel_is_named_in_config_order(rig):
    config = make_safety(
        rules=(
            rule("a", Channel.LIGHT, 0),
            rule("b", Channel.EXHAUST, 100),
            rule("c", Channel.LIGHT, 0, sensor="humi", unit="%"),
            rule("d", Channel.LIGHT, 60),
        )
    )

    error = refused(lambda: rig.service.approve_safety(config, "alice"))

    assert error.params == {"channel": "light", "names": ["a", "c", "d"]}
    assert nothing_approved(rig)


async def test_rules_on_one_channel_with_the_same_level_are_approved(rig):
    config = make_safety(
        rules=(rule("hot", Channel.LIGHT, 0), rule("humid", Channel.LIGHT, 0, "humi", "%"))
    )

    number = rig.service.approve_safety(config, "alice")

    assert rig.service.protection_right() == number
    assert [r.id for r in rig.service.safety().rules] == ["hot", "humid"]


async def test_rules_on_different_channels_with_different_levels_are_approved(rig):
    config = make_safety(rules=(rule("hot", Channel.LIGHT, 0), rule("vent", Channel.EXHAUST, 100)))

    number = rig.service.approve_safety(config, "alice")

    assert rig.service.protection_right() == number


async def test_the_refusal_comes_before_the_host_check(rig, restart):
    """Like the sensor check: the configuration's own fault is named even on another host."""
    other = restart(host_id="another-host")
    config = make_safety(rules=(rule("a", Channel.FAN, 0), rule("b", Channel.FAN, 5)))

    error = refused(lambda: other.approve_safety(config, "alice"))

    assert error.reason == "safety_rules_conflict"


async def test_a_stored_config_with_conflicting_rules_still_loads_and_protects(rig, restart):
    """Stored before the check: read back as stored, and a restart still issues its right."""
    stored = make_safety(rules=(rule("a", Channel.LIGHT, 0), rule("b", Channel.LIGHT, 40)))
    stored = SafetyConfig.model_validate(stored.model_dump(mode="json"), context=STORED)
    rig.service.ledger.save_safety(stored, rig.service.recovery_number(), "alice", 1.0)

    again = restart()
    await again.startup()

    assert again.safety() == stored
    assert again.protection_right() is not None


def test_the_simulated_control_refuses_the_same_way():
    control = FakeControl()
    before, rights = control.safety(), len(control.rights)
    rules = (rule("a", Channel.LIGHT, 0), rule("b", Channel.LIGHT, 40))
    config = make_safety(version=before.version + 1, rules=rules)

    error = refused(lambda: control.approve_safety(config, "alice"))

    assert (error.code, error.reason) == ("approval_invalid", "safety_rules_conflict")
    assert error.params == {"channel": "light", "names": ["a", "b"]}
    assert control.safety() == before and control.highest_safety_version() == before.version
    assert len(control.rights) == rights
