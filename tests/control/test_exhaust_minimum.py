"""The exhaust's controller minimum (design 2026-12-07-exhaust-minimum): the AC5 does not run its
blower between 1 and 24, so the minimum is stated in the settings, listed in the capabilities, and
no level between 0 and it is ever sent."""

import pytest

from growbridge.archive.models import (
    ActionState,
    Channel,
    Condition,
    ProtectionRule,
    RightKind,
    RuleAction,
    below_minimum,
)
from growbridge.ports import Denied, RightScope
from growbridge.sim.fixtures import make_safety

UNSWITCHED_VERSION = "5bbbde88322624c9"  # default wiring, before any minimum existed


def with_minimum(rig, settings, minimum=25):
    rig.bridge.settings = settings.model_copy(update={"exhaust_min_level": minimum})


@pytest.mark.parametrize(
    ("level", "minimum", "below"),
    [
        (0, 25, False),
        (1, 25, True),
        (24, 25, True),
        (25, 25, False),
        (100, 25, False),
        (10, 0, False),
    ],
)
def test_a_level_is_below_the_minimum_only_while_running_under_it(level, minimum, below):
    assert below_minimum(level, minimum) is below


async def test_the_simulated_blower_runs_at_its_minimum_when_written_below_it(rig):
    """The 2026-12-07 rehearsal: exhaust 20 read back as 25, so the write failed; 40 held."""
    rig.sim.blower_min_level = 25
    right = rig.stage_right()

    low = await rig.service.submit(rig.request(right, Channel.EXHAUST, 20))
    high = await rig.service.submit(rig.request(right, Channel.EXHAUST, 40))

    assert low.state is ActionState.FAILED and low.error_code == "readback_level"
    assert high.state is ActionState.CONFIRMED


async def test_without_a_minimum_the_capabilities_keep_their_version(rig):
    caps = rig.service.capabilities()

    assert caps.min_running_levels == {}
    assert caps.version == UNSWITCHED_VERSION


async def test_a_stated_minimum_is_a_capability(rig, settings):
    with_minimum(rig, settings)

    caps = rig.service.capabilities()

    assert caps.min_running_levels == {Channel.EXHAUST: 25}
    assert caps.version != UNSWITCHED_VERSION


# --- the control layer never sends a level the controller would not hold ------------------------


async def test_a_level_below_the_minimum_is_refused_before_anything_is_sent(rig, settings):
    with_minimum(rig, settings)
    right = rig.stage_right()
    sent = len(rig.writes())

    with pytest.raises(Denied) as refused:
        await rig.service.submit(rig.request(right, Channel.EXHAUST, 20))

    assert refused.value.reason == "level_below_minimum"
    assert refused.value.params == {"channel": "exhaust", "level": 20, "min": 25}
    assert len(rig.writes()) == sent


@pytest.mark.parametrize("level", [0, 25])
async def test_the_exhaust_off_or_at_its_minimum_is_written(rig, settings, level):
    with_minimum(rig, settings)

    record = await rig.service.submit(rig.request(rig.stage_right(), Channel.EXHAUST, level))

    assert record.state is ActionState.CONFIRMED


async def test_a_device_test_restore_is_not_held_to_the_minimum(rig, settings):
    """A restore writes the controller's own block back, whatever level it read."""
    rig.sim.external_change("device", "blower", modeType=2, mLevel=20)
    snapshot = await rig.service.snapshot(Channel.EXHAUST)
    with_minimum(rig, settings)
    scope = RightScope(device_id="SIMULATED", channels=(Channel.EXHAUST,))
    number = rig.service.grant(RightKind.TEST, scope, operator="alice")
    await rig.service.submit(rig.request(number, Channel.EXHAUST, 100))

    request = rig.request(number, Channel.EXHAUST, snapshot.level or 0, "restore-1")
    record = await rig.service.restore(request, snapshot)

    assert snapshot.level == 20
    assert record.state is ActionState.CONFIRMED
    assert rig.sim.config["device"]["blower"] == snapshot.block


# --- a safety rule the controller would not hold is not approved (final review, finding 1) -------


def damp_vent(level):
    return ProtectionRule(
        id="damp-vent",
        sensor="humi",
        unit="%",
        validity_seconds=20,
        trigger=Condition(op=">", value=85),
        duration_seconds=30,
        action=RuleAction(channel=Channel.EXHAUST, level=level),
    )


async def test_a_safety_rule_below_the_minimum_is_not_approved(rig, settings):
    with_minimum(rig, settings)

    with pytest.raises(Denied) as refused:
        rig.service.approve_safety(make_safety(rules=(damp_vent(20),)), "alice")

    assert refused.value.reason == "safety_below_minimum"
    assert refused.value.params == {"names": ["damp-vent"], "channel": "exhaust", "min": 25}
    assert rig.service.safety() is None


@pytest.mark.parametrize("level", [0, 25])
async def test_a_safety_rule_off_or_at_the_minimum_is_approved(rig, settings, level):
    with_minimum(rig, settings)

    rig.service.approve_safety(make_safety(rules=(damp_vent(level),)), "alice")

    assert rig.service.safety().rules[0].action.level == level
