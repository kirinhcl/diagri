"""A light whose mains outlet DiAGRI switches (design 2026-12-01-light-outlet-power): it reads
as off while that outlet is off, and a light action switches the outlet with the dimmer."""

from types import SimpleNamespace

import pytest

from growbridge.archive.models import ActionState, Channel
from growbridge.control.device import DeviceIO, changed_nothing


def device(switched=True):
    settings = SimpleNamespace(pump_outlet=4, light_outlet=1, switch_light_outlet=switched)
    return DeviceIO(SimpleNamespace(settings=settings))


def status(o1):
    outlets = {"O4": {"on": 0}} if o1 is None else {"O1": o1, "O4": {"on": 0}}
    return {"light": {"on": 1, "level": 50}, "outlet": outlets}


# --- read-back ----------------------------------------------------------------------------------


def test_a_switched_light_reads_0_while_its_outlet_is_off():
    assert device().levels_from(status({"on": 0}))[Channel.LIGHT] == 0
    assert device().levels_from(status({"on": 1}))[Channel.LIGHT] == 50


@pytest.mark.parametrize("o1", [None, {"on": "x"}, {}])
def test_a_switched_light_with_an_unreadable_outlet_is_left_out(o1):
    assert Channel.LIGHT not in device().levels_from(status(o1))


def test_an_unswitched_light_ignores_its_outlet():
    assert device(switched=False).levels_from(status({"on": 0}))[Channel.LIGHT] == 50


def config(o1):
    outlets = {"O4": {"modeType": 0}} if o1 is None else {"O1": o1, "O4": {"modeType": 0}}
    return {"device": {"light": {"modeType": 0}}, "outlet": outlets}


def test_light_mode_reports_an_outlet_in_its_own_program():
    assert device().modes_from(config({"modeType": 1}))[Channel.LIGHT] == 1
    assert device().modes_from(config({"modeType": 0}))[Channel.LIGHT] == 0
    assert Channel.LIGHT not in device().modes_from(config({"mOnOff": 1}))
    assert Channel.LIGHT not in device().modes_from(config(None))
    assert device(switched=False).modes_from(config({"modeType": 1}))[Channel.LIGHT] == 0


# --- writing ------------------------------------------------------------------------------------


def dark(rig, settings, switched=True):
    """The light's outlet switched (or not) and off, as on the RTX3090 on 2026-12-01."""
    rig.bridge.settings = settings.model_copy(update={"switch_light_outlet": switched})
    rig.sim.external_change("outlet", "O1", mOnOff=0)


def paths_since(rig, start):
    return [w["params"]["keyPath"] for w in rig.writes()[start:]]


async def set_light(rig, level, right, request_id=None):
    start = len(rig.writes())
    record = await rig.service.submit(rig.request(right, Channel.LIGHT, level, request_id))
    return record, paths_since(rig, start)


async def test_turning_the_light_on_dims_first_then_powers_the_outlet(rig, settings):
    dark(rig, settings)

    record, paths = await set_light(rig, 50, rig.stage_right())

    assert record.state is ActionState.CONFIRMED
    assert paths == [["device", "light"], ["outlet", "O1"]]
    assert rig.sim.config["outlet"]["O1"]["mOnOff"] == 1
    assert rig.sim.config["device"]["light"]["mLevel"] == 50


async def test_turning_the_light_off_cuts_power_first(rig, settings):
    dark(rig, settings)
    right = rig.stage_right()
    await set_light(rig, 50, right)

    record, paths = await set_light(rig, 0, right)

    assert record.state is ActionState.CONFIRMED
    assert paths == [["outlet", "O1"], ["device", "light"]]
    assert rig.sim.config["outlet"]["O1"]["mOnOff"] == 0


async def test_a_refused_outlet_after_the_dimmer_is_a_partial_write(rig, settings):
    dark(rig, settings)
    rig.sim.reject_keys = {"O1"}

    record, paths = await set_light(rig, 50, rig.stage_right())

    assert paths == [["device", "light"], ["outlet", "O1"]]
    assert record.state is ActionState.FAILED
    assert record.error_code == "partial_write"
    assert record.error_params == {"channel": "light"}
    assert changed_nothing(record.state, record.error, record.error_code) is False


async def test_a_refused_first_step_changes_nothing_and_skips_the_second(rig, settings):
    dark(rig, settings)
    rig.sim.reject_keys = {"light"}

    record, paths = await set_light(rig, 50, rig.stage_right())

    assert record.state is ActionState.FAILED and record.error_code == "device_rejected"
    assert paths == [["device", "light"]]


async def test_a_dimmer_that_does_not_take_never_powers_the_lamp(rig, settings):
    dark(rig, settings)
    rig.sim.ignore_writes = True

    record, paths = await set_light(rig, 50, rig.stage_right())

    assert record.state is ActionState.FAILED and record.error_code == "readback_level"
    assert ["outlet", "O1"] not in paths


async def test_an_unanswered_dimmer_write_stops_and_settles_by_the_powered_reading(rig, settings):
    dark(rig, settings)
    rig.sim.lose_replies = True

    record, paths = await set_light(rig, 50, rig.stage_right(), request_id="lost")
    rig.sim.lose_replies = False

    assert record.state is ActionState.UNKNOWN
    assert paths == [["device", "light"]]
    assert await rig.service.reconcile_unsettled() == ()
    assert rig.service.receipt("lost").error_code == "settled_not_applied"


async def test_an_unswitched_light_never_touches_its_outlet(rig, settings):
    dark(rig, settings, switched=False)

    record, paths = await set_light(rig, 50, rig.stage_right())

    assert record.state is ActionState.CONFIRMED
    assert paths == [["device", "light"]]
    assert rig.sim.config["outlet"]["O1"]["mOnOff"] == 0


async def test_the_light_reads_back_off_while_its_outlet_is_off(rig, settings):
    dark(rig, settings)
    rig.sim.external_change("device", "light", mLevel=50)

    found = await rig.service.differences({Channel.LIGHT: 50})

    assert [(d.field, d.expected, d.actual) for d in found] == [("level", 50, 0)]
