"""The device conditions an automatic action needs that cost no device read, named once.

AutoResume and AutoIrrigation both look at them every tick before they read the device; a
condition that fails is named with the same word in an auto_resume_expired alert, a not_run task
record and an auto_irrigation_missed alert.
"""

import pytest

from growbridge import readiness
from growbridge.ports import Reading

MONO = 100.0
MAX_GAP = 30.0


class Control:
    """The control port as the readiness check sees it: everything holds unless changed."""

    def __init__(self, **fields):
        self.enabled = fields.get("controls_enabled", True)
        self.automatic = fields.get("auto_irrigation", True)
        self.up = fields.get("connected", True)
        self.locked = fields.get("interlocked", False)
        self.newest = fields.get("newest", MONO - 1)

    def controls_enabled(self) -> bool:
        return self.enabled

    def auto_irrigation_enabled(self) -> bool:
        return self.automatic

    def connected(self) -> bool:
        return self.up

    def interlocked(self) -> bool:
        return self.locked

    def readings(self) -> tuple[Reading, ...]:
        if self.newest is None:
            return ()
        reading = Reading(sensor="air_temperature", value=21.5, unit="C", at=1000.0, mono=0.0)
        return (reading.model_copy(update={"mono": self.newest}),)


def unready(control: Control, writes: bool = True) -> str | None:
    return readiness.device_unready(control, MONO, MAX_GAP, writes=writes)


def test_nothing_fails_when_everything_holds():
    assert unready(Control()) is None


@pytest.mark.parametrize(
    ("fields", "condition"),
    [
        ({"controls_enabled": False}, "controls_disabled"),
        ({"connected": False}, "link_down"),
        ({"newest": None}, "readings_stale"),
        ({"newest": MONO - MAX_GAP - 1}, "readings_stale"),
        ({"interlocked": True}, "interlocked"),
    ],
)
def test_each_condition_is_named(fields, condition):
    assert unready(Control(**fields)) == condition


def test_the_device_control_switch_is_named_first():
    # a switch only a restart changes says more than a link that may come back by itself
    control = Control(controls_enabled=False, connected=False, interlocked=True, newest=None)

    assert unready(control) == "controls_disabled"


def test_device_control_does_not_count_when_nothing_is_written():
    assert unready(Control(controls_enabled=False), writes=False) is None


def test_the_automatic_irrigation_switch_counts_only_for_automatic_irrigation():
    off = Control(auto_irrigation=False, connected=False)

    assert (
        readiness.device_unready(off, MONO, MAX_GAP, automatic=True) == "auto_irrigation_disabled"
    )
    assert unready(off) == "link_down"


def test_the_switches_alone_are_what_only_a_restart_changes():
    both_off = Control(controls_enabled=False, auto_irrigation=False, connected=False)

    assert readiness.switch_off(both_off, writes=True, automatic=True) == "controls_disabled"
    assert (
        readiness.switch_off(both_off, writes=False, automatic=True) == "auto_irrigation_disabled"
    )
    assert readiness.switch_off(Control(connected=False), writes=True, automatic=True) is None


def test_the_names_are_the_ones_both_watchers_use():
    from growbridge.auto_irrigation import CONDITIONS as IRRIGATION
    from growbridge.runtime_auto import CONDITIONS as RESUME

    assert set(readiness.CONDITIONS) <= set(IRRIGATION) & set(RESUME)
