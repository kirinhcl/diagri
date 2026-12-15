"""Outlet roles and the outlet switch request checks (manual device panel, design 2026-12-07)."""

import pytest

from growbridge.archive.models import LEVEL_RANGES, Channel, RightKind
from growbridge.control import rights
from growbridge.control.outlet_roles import OUTLET_COUNT, OutletRole, outlet_roles, switchable
from growbridge.ports import ActionRequest, Capabilities, Denied, RightScope

DEVICE = "SIMULATED"
ALL = (Channel.LIGHT, Channel.EXHAUST, Channel.FAN, Channel.PUMP)


def caps(light_power: int | None = 1) -> Capabilities:
    return Capabilities(
        version="v",
        sensors={},
        level_ranges=dict(LEVEL_RANGES),
        outlets={Channel.LIGHT: 1, Channel.EXHAUST: 2, Channel.FAN: 3, Channel.PUMP: 4},
        light_power_outlet=light_power,
    )


def right(kind: RightKind = RightKind.HAND, operator: str | None = "alice"):
    scope = RightScope(device_id=DEVICE, channels=ALL)
    built = rights.build_right(kind, scope, operator, 1, 0.0)
    return built.model_copy(update={"number": 7})


def request(channel: Channel = Channel.EXHAUST, level: int = 1, outlet: int = 2) -> ActionRequest:
    return ActionRequest(
        request_id="r1", right_number=7, channel=channel, level=level, trigger="t", outlet=outlet
    )


def test_production_tent_roles():
    assert OUTLET_COUNT == 5
    assert outlet_roles(caps()) == (
        OutletRole(1, "with_light", Channel.LIGHT),
        OutletRole(2, "switch", Channel.EXHAUST),
        OutletRole(3, "switch", Channel.FAN),
        OutletRole(4, "pump", Channel.PUMP),
        OutletRole(5, "none", None),
    )


def test_an_unswitched_light_outlet_is_a_switch():
    unswitched = caps(light_power=None)

    assert outlet_roles(unswitched)[0] == OutletRole(1, "switch", Channel.LIGHT)
    assert switchable(unswitched, 1).channel is Channel.LIGHT
    assert switchable(unswitched, 4) is None
    assert switchable(caps(), 1) is None


def test_check_outlet_accepts_a_hand_right_and_a_manual_right():
    rights.check_outlet(right(), request(), caps())
    rights.check_outlet(right(RightKind.MANUAL), request(level=0), caps())


REFUSALS = [
    (RightKind.STAGE, request(), "right_wrong_kind", {"right_id": 7}),
    (
        RightKind.HAND,
        request(Channel.PUMP, 1, 4),
        "outlet_not_switchable",
        {"outlet": 4, "role": "pump"},
    ),
    (
        RightKind.HAND,
        request(Channel.LIGHT, 1, 1),
        "outlet_not_switchable",
        {"outlet": 1, "role": "with_light"},
    ),
    (
        RightKind.HAND,
        request(Channel.EXHAUST, 1, 5),
        "outlet_not_switchable",
        {"outlet": 5, "role": "none"},
    ),
    (
        RightKind.HAND,
        request(level=2),
        "right_value",
        {"right_id": 7, "channel": "exhaust", "level": 2},
    ),
    (
        RightKind.HAND,
        request(Channel.FAN, 1, 2),
        "right_value",
        {"right_id": 7, "channel": "fan", "level": 1},
    ),
]


@pytest.mark.parametrize(("kind", "req", "reason", "params"), REFUSALS)
def test_check_outlet_refusals(kind, req, reason, params):
    operator = None if kind is RightKind.STAGE else "alice"
    with pytest.raises(Denied) as caught:
        rights.check_outlet(right(kind, operator), req, caps())

    assert caught.value.reason == reason
    assert caught.value.params == params


def test_an_outlet_beyond_the_controller_is_not_switchable():
    with pytest.raises(Denied) as caught:
        rights.check_outlet(right(), request(outlet=6), caps())

    assert caught.value.params == {"outlet": 6, "role": "none"}


def test_a_hand_right_needs_an_operator():
    with pytest.raises(Denied) as caught:
        right(RightKind.HAND, operator=None)

    assert caught.value.reason == "right_needs_operator"


def test_a_hand_right_is_an_ordinary_operator_right():
    assert RightKind.HAND.value == "hand"
    assert RightKind.HAND in rights.ORDINARY_KINDS
    assert RightKind.HAND in rights.OPERATOR_KINDS
    assert rights.OUTLET_KINDS == (RightKind.MANUAL, RightKind.HAND)


def test_intent_keeps_the_outlet():
    record = rights.intent(request(), right(), 1, 5.0)

    assert record.outlet == 2
    assert record.channel is Channel.EXHAUST


def test_a_level_request_has_no_outlet():
    plain = ActionRequest(request_id="r", right_number=1, channel=Channel.FAN, level=3, trigger="t")

    assert plain.outlet is None
    assert rights.intent(plain, right(), 3, 0.0).outlet is None
