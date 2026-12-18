"""The device's pump limit is a capability (design 2026-12-18-run-sheet-pump-limit-finding): the
run sheet check reads it from there, and a limit other than the default changes the version, so a
stage approved under another limit is renewed by a person before it goes on."""

from growbridge.config import Settings

UNSWITCHED_VERSION = "5bbbde88322624c9"  # default settings: the version before the limit was listed


def with_limit(rig, settings, seconds):
    rig.bridge.settings = settings.model_copy(update={"max_pump_seconds": seconds})


async def test_the_default_limit_is_listed_and_keeps_the_version(rig):
    caps = rig.service.capabilities()

    assert caps.max_pump_seconds == Settings.model_fields["max_pump_seconds"].default == 5
    assert caps.version == UNSWITCHED_VERSION


async def test_a_stated_limit_is_listed_and_changes_the_version(rig, settings):
    with_limit(rig, settings, 10)

    caps = rig.service.capabilities()

    assert caps.max_pump_seconds == 10
    assert caps.version != UNSWITCHED_VERSION


async def test_a_lower_and_a_higher_limit_give_different_versions(rig, settings):
    with_limit(rig, settings, 3)
    lower = rig.service.capabilities()
    with_limit(rig, settings, 10)
    higher = rig.service.capabilities()

    assert (lower.max_pump_seconds, higher.max_pump_seconds) == (3, 10)
    assert len({lower.version, higher.version, UNSWITCHED_VERSION}) == 3
