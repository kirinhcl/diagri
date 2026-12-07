"""Switching a power outlet through the control service, with read-back (design 2026-12-07)."""

import pytest

from growbridge.archive.models import ActionState, Channel, RightKind
from growbridge.ports import Denied, RightScope

DEVICE = "SIMULATED"
ALL = (Channel.LIGHT, Channel.EXHAUST, Channel.FAN, Channel.PUMP)


def hand_right(rig, operator="alice"):
    scope = RightScope(device_id=DEVICE, channels=ALL)
    return rig.service.grant(RightKind.HAND, scope, operator=operator)


def key_paths(rig, start=0):
    return [write["params"]["keyPath"] for write in rig.writes()[start:]]


async def test_switching_the_exhaust_outlet_on(rig):
    rig.sim.external_change("outlet", "O2", mOnOff=0, modeType=1)

    record = await rig.service.submit(rig.request(hand_right(rig), Channel.EXHAUST, 1, outlet=2))

    assert record.state is ActionState.CONFIRMED
    assert record.outlet == 2
    assert record.confirmed_level == 1
    assert record.right_kind is RightKind.HAND
    assert key_paths(rig) == [["outlet", "O2"]]
    assert rig.sim.config["outlet"]["O2"]["mOnOff"] == 1
    assert rig.sim.config["outlet"]["O2"]["modeType"] == 0


@pytest.mark.parametrize("on", [True, False])
async def test_an_outlet_switch_is_not_held_to_the_exhausts_running_minimum(rig, settings, on):
    """Outlet on is written as level 1, but that is the mains power, not the blower's level. The
    send-time recheck authorizes again and would void the record, so CONFIRMED covers both."""
    rig.bridge.settings = settings.model_copy(update={"exhaust_min_level": 25})
    rig.sim.external_change("outlet", "O2", mOnOff=int(not on), modeType=1)

    record = await rig.service.submit(
        rig.request(hand_right(rig), Channel.EXHAUST, int(on), outlet=2)
    )

    assert record.state is ActionState.CONFIRMED
    assert record.confirmed_level == int(on)
    assert rig.sim.config["outlet"]["O2"]["mOnOff"] == int(on)


async def test_a_hand_level_write_is_still_held_to_the_exhausts_running_minimum(rig, settings):
    rig.bridge.settings = settings.model_copy(update={"exhaust_min_level": 25})
    sent = len(rig.writes())

    with pytest.raises(Denied) as refused:
        await rig.service.submit(rig.request(hand_right(rig), Channel.EXHAUST, 20))

    assert refused.value.reason == "level_below_minimum"
    assert len(rig.writes()) == sent


async def settle_lost_switch(rig, on, after=None):
    """Switch O2 with every reply lost, optionally change the device, then settle by read-back."""
    rig.sim.lose_replies = True
    await rig.service.submit(rig.request(hand_right(rig), Channel.EXHAUST, int(on), "o", outlet=2))
    rig.sim.lose_replies = False
    if after is not None:
        rig.sim.external_change("outlet", "O2", mOnOff=after)
    await rig.service.reconcile_unsettled()
    return rig.service.receipt("o")


async def test_a_lost_outlet_switch_is_settled_by_the_outlet_not_the_module_level(rig):
    rig.sim.external_change("outlet", "O2", mOnOff=0)  # the exhaust module stays at level 25

    record = await settle_lost_switch(rig, on=True)

    assert record.settled_at is not None
    assert (record.error_code, record.error_params) == ("outlet_settled_applied", {"outlet": 2})


async def test_a_lost_outlet_switch_the_device_did_not_keep_is_settled_not_applied(rig):
    record = await settle_lost_switch(rig, on=False, after=1)

    assert (record.error_code, record.error_params) == ("outlet_settled_not_applied", {"outlet": 2})


async def test_switching_an_outlet_off_leaves_the_module_alone(rig):
    blower = dict(rig.sim.config["device"]["blower"])
    right = hand_right(rig)

    record = await rig.service.submit(rig.request(right, Channel.EXHAUST, 0, outlet=2))

    assert record.state is ActionState.CONFIRMED
    assert rig.sim.config["outlet"]["O2"]["mOnOff"] == 0
    assert rig.sim.config["device"]["blower"] == blower


async def test_a_rejected_outlet_write_changed_nothing(rig):
    rig.sim.reject_keys = {"O2"}

    record = await rig.service.submit(rig.request(hand_right(rig), Channel.EXHAUST, 0, outlet=2))

    assert record.state is ActionState.FAILED
    assert record.error_code == "device_rejected"
    assert rig.sim.config["outlet"]["O2"]["mOnOff"] == 1


async def test_an_outlet_switch_under_a_stage_right_is_refused(rig):
    request = rig.request(rig.stage_right(), Channel.FAN, 0, outlet=3)

    with pytest.raises(Denied) as caught:
        await rig.service.submit(request)

    assert caught.value.reason == "right_wrong_kind"
    assert rig.writes() == []
    assert rig.service.receipt(request.request_id) is None


async def test_the_pump_outlet_is_never_switched(rig):
    with pytest.raises(Denied) as caught:
        await rig.service.submit(rig.request(hand_right(rig), Channel.PUMP, 1, outlet=4))

    assert caught.value.reason == "outlet_not_switchable"
    assert rig.writes() == []


async def test_a_level_write_under_a_hand_right(rig):
    record = await rig.service.submit(rig.request(hand_right(rig), Channel.FAN, 7))

    assert record.state is ActionState.CONFIRMED
    assert record.outlet is None
    assert key_paths(rig) == [["device", "fan"]]


async def test_read_state_reports_the_outlets(rig):
    rig.sim.external_change("outlet", "O2", mOnOff=0)

    state = await rig.service.read_state()

    assert state.outlets == {1: True, 2: False, 3: True, 4: False, 5: False}
