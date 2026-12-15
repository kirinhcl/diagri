"""Reading an AC5 outlet's on/off from a raw device sample, and whether a switched light has power.

One place decides "is the lamp powered" (design 2026-12-01-light-outlet-power): the control
read-back, the treatment check and the workbench reading all use ``light_powered``.
"""

import math
from collections.abc import Mapping
from typing import Any


def outlet_on(block: object) -> bool | None:
    """An outlet block's ``on``: a bool, or a finite number (non-zero is on); else ``None``."""
    if not isinstance(block, dict):
        return None
    value = block.get("on")
    if isinstance(value, bool):
        return value
    if not isinstance(value, int | float):
        return None
    try:
        return value != 0 if math.isfinite(value) else None
    except OverflowError:  # an int beyond float range
        return None


def outlet_state(data: Mapping[str, Any], number: int) -> bool | None:
    """Whether outlet ``O<number>`` is on in a status; ``None`` when the sample does not say."""
    outlets = data.get("outlet")
    if not isinstance(outlets, dict):
        return None
    return outlet_on(outlets.get(f"O{number}"))


def light_powered(data: Mapping[str, Any], outlet: int | None) -> bool | None:
    """Whether the light has mains power: always when its outlet is not switched (``None``),
    else that outlet's state, ``None`` when the sample does not say."""
    if outlet is None:
        return True
    return outlet_state(data, outlet)


def light_level(data: Mapping[str, Any], outlet: int | None) -> int | None:
    """The light level a sample shows, counted as the control read-back counts it: the light
    block's ``level`` while it is on (0 when it gives none), else 0, and 0 while its switched
    outlet is off. ``None`` when the sample has no light block, the outlet does not say, or the
    level is not a finite number (where the read-back would fail)."""
    block = data.get("light")
    if not isinstance(block, dict):
        return None
    powered = light_powered(data, outlet)
    if powered is None:
        return None
    if not block.get("on") or not powered:
        return 0
    level = block.get("level", 0)
    if isinstance(level, bool) or not isinstance(level, int | float):
        return None
    try:
        return int(level) if math.isfinite(level) else None
    except OverflowError:  # an int beyond float range
        return None


def with_powered_light(data: Mapping[str, Any], outlet: int | None) -> dict[str, Any]:
    """A copy of a sample's data whose ``light`` block shows the light it gave: off while its
    switched outlet is off, unknown (``None``) when the sample does not say. The raw sample is
    never changed; an unswitched or powered light is copied as it is."""
    powered = light_powered(data, outlet)
    block = data.get("light")
    if powered is True or not isinstance(block, dict):
        return dict(data)
    shown = {"on": 0, "level": 0} if powered is False else {"on": None, "level": None}
    return {**data, "light": {**block, **shown}}
