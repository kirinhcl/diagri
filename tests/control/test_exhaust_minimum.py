"""The exhaust's controller minimum (design 2026-12-07-exhaust-minimum): the AC5 does not run its
blower between 1 and 24, so the minimum is stated in the settings, listed in the capabilities, and
no level between 0 and it is ever sent."""

import pytest

from growbridge.archive.models import ActionState, Channel, below_minimum

UNSWITCHED_VERSION = "5bbbde88322624c9"  # default wiring, before any minimum existed


def with_minimum(rig, settings, minimum=25):
    rig.bridge.settings = settings.model_copy(update={"exhaust_min_level": minimum})


@pytest.mark.parametrize(
    ("level", "minimum", "below"),
    [(0, 25, False), (1, 25, True), (24, 25, True), (25, 25, False), (100, 25, False), (10, 0, False)],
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
