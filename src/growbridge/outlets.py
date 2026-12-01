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
