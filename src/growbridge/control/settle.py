"""Settling an action whose result is unknown from one read-back of the device."""

from typing import Any

from growbridge.archive.models import ActionRecord
from growbridge.ports import DeviceState


def readback_verdict(record: ActionRecord, state: DeviceState) -> tuple[bool, dict[str, Any], str]:
    """Whether the read-back shows the request took effect, its ``error_code`` and
    ``error_params``, and what the read-back showed.

    A power outlet switch is judged by the outlet's on/off, never by the level of the module the
    outlet powers: the module keeps its level while its outlet is switched.
    """
    if record.outlet is not None:
        on = state.outlets.get(record.outlet)
        applied = on is not None and on == (record.planned_level == 1)
        coded = {
            "error_code": "outlet_settled_applied" if applied else "outlet_settled_not_applied",
            "error_params": {"outlet": record.outlet},
        }
        seen = "unread" if on is None else "on" if on else "off"
        return applied, coded, f"O{record.outlet} {seen}"
    level, mode = state.levels.get(record.channel), state.modes.get(record.channel)
    applied = level == record.planned_level and mode == 0
    params: dict[str, Any] = {"channel": record.channel.value, "level": level}
    if not applied:
        params["mode"] = mode
    coded = {
        "error_code": "settled_applied" if applied else "settled_not_applied",
        "error_params": params,
    }
    return applied, coded, f"level {level}, mode {mode}"
