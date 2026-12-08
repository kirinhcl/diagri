"""The device conditions an automatic action needs that cost no device read, named once.

``AutoResume`` (``runtime_auto.py``) and ``AutoIrrigation`` (``auto_irrigation.py``) look at them
every tick before they read the device. A condition that does not hold is named with the same word
wherever it shows: the ``condition`` of an ``auto_resume_expired`` alert, the ``not_run_reason``
of a ``not_run`` task record and of its ``auto_irrigation_missed`` alert. A device that cannot be
read (the read comes after these) is ``DEVICE_UNREADABLE`` in both.
"""

from growbridge.executor.freshness import readings_fresh
from growbridge.ports import ControlPort

CONTROLS_DISABLED = "controls_disabled"  # the local switch for device control is off
AUTO_IRRIGATION_DISABLED = "auto_irrigation_disabled"  # the local automatic-irrigation switch
LINK_DOWN = "link_down"  # the link to the device is down
READINGS_STALE = "readings_stale"  # no fresh reading arrived from the device
INTERLOCKED = "interlocked"  # the pump interlock is set: an earlier pump-off was not confirmed
DEVICE_UNREADABLE = "device_unreadable"  # the device state could not be read
CONDITIONS = (
    CONTROLS_DISABLED,
    AUTO_IRRIGATION_DISABLED,
    LINK_DOWN,
    READINGS_STALE,
    INTERLOCKED,
    DEVICE_UNREADABLE,
)


def switch_off(control: ControlPort, *, writes: bool, automatic: bool) -> str | None:
    """The local switch that is needed and off, or None: device control when ``writes``, then
    automatic irrigation when ``automatic``. Only a restart changes one."""
    if writes and not control.controls_enabled():
        return CONTROLS_DISABLED
    if automatic and not control.auto_irrigation_enabled():
        return AUTO_IRRIGATION_DISABLED
    return None


def device_unready(
    control: ControlPort,
    mono: float,
    max_gap_seconds: float,
    *,
    writes: bool = True,
    automatic: bool = False,
) -> str | None:
    """The first of these that does not hold, or None: the switches (``switch_off``: named before
    what may come back by itself), the link, a valid reading at most ``max_gap_seconds`` before
    ``mono``, no pump interlock."""
    switch = switch_off(control, writes=writes, automatic=automatic)
    if switch is not None:
        return switch
    if not control.connected():
        return LINK_DOWN
    if not readings_fresh(control.readings(), mono, max_gap_seconds):
        return READINGS_STALE
    if control.interlocked():
        return INTERLOCKED
    return None
