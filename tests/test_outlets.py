"""Whether one AC5 outlet is on, and whether a switched light is powered, from a raw sample."""

from types import SimpleNamespace

import pytest

from growbridge.archive.models import Channel
from growbridge.control.device import DeviceIO
from growbridge.outlets import light_level, light_powered, outlet_state, with_powered_light


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"outlet": {"O1": {"on": 1}}}, True),
        ({"outlet": {"O1": {"on": 0}}}, False),
        ({"outlet": {"O1": {"on": "x"}}}, None),
        ({"outlet": {"O2": {"on": 1}}}, None),
        ({"outlet": None}, None),
        ({}, None),
    ],
)
def test_outlet_state_reads_one_outlet(data, expected):
    assert outlet_state(data, 1) is expected


def test_an_unswitched_light_is_always_powered():
    assert light_powered({}, None) is True


def test_a_switched_light_follows_its_outlet():
    assert light_powered({"outlet": {"O1": {"on": 0}}}, 1) is False
    assert light_powered({"outlet": {"O1": {"on": 1}}}, 1) is True
    assert light_powered({"light": {"on": 1, "level": 50}}, 1) is None


def sample(o1):
    outlets = {} if o1 is None else {"O1": {"on": o1}}
    return {"light": {"on": 1, "level": 70}, "blower": {"on": 1, "level": 25}, "outlet": outlets}


def test_with_powered_light_shows_the_effective_light():
    dark, lit, unknown = sample(0), sample(1), sample(None)

    assert with_powered_light(dark, 1)["light"] == {"on": 0, "level": 0}
    assert with_powered_light(lit, 1)["light"] == {"on": 1, "level": 70}
    assert with_powered_light(unknown, 1)["light"] == {"on": None, "level": None}
    assert with_powered_light(dark, None) == dark  # unswitched: the dimmer is the light
    assert with_powered_light(dark, 1)["blower"] == {"on": 1, "level": 25}
    assert dark["light"] == {"on": 1, "level": 70}  # the raw sample is never changed


def _device(switched):
    settings = SimpleNamespace(pump_outlet=4, light_outlet=1, switch_light_outlet=switched)
    return DeviceIO(SimpleNamespace(settings=settings))


@pytest.mark.parametrize("switched", [False, True])
@pytest.mark.parametrize(
    "data",
    [
        {"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 1}}},
        {"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 0}}},
        {"light": {"on": 1, "level": 50}, "outlet": {}},
        {"light": {"on": 0, "level": 50}, "outlet": {"O1": {"on": 1}}},
        {"light": {"on": 1}, "outlet": {"O1": {"on": 1}}},
        {"outlet": {"O1": {"on": 1}}},
    ],
)
def test_light_level_matches_the_control_read_back(data, switched):
    expected = _device(switched).levels_from(data).get(Channel.LIGHT)
    assert light_level(data, 1 if switched else None) == expected


@pytest.mark.parametrize("level", ["x", True, float("nan"), None])
def test_light_level_is_unknown_for_a_level_that_is_not_a_number(level):
    assert light_level({"light": {"on": 1, "level": level}}, None) is None
