"""A light whose mains outlet DiAGRI switches (design 2026-12-01-light-outlet-power): it reads
as off while that outlet is off, and a light action switches the outlet with the dimmer."""

from types import SimpleNamespace

import pytest

from growbridge.archive.models import Channel
from growbridge.control.device import DeviceIO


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
