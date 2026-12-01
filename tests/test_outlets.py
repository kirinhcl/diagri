"""Whether one AC5 outlet is on, and whether a switched light is powered, from a raw sample."""

import pytest

from growbridge.outlets import light_powered, outlet_state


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
