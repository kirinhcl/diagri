"""What each AC5 power outlet is for, and which an operator may switch (design 2026-12-07, 5.3).

``switch``: the outlet powers a channel and nothing else switches it (the exhaust's and the fan's,
and the light's when the light does not switch it). ``with_light``: the light's outlet while the
light switches it (``switch_light_outlet``). ``pump``: only an irrigation runs it. ``none``: no
device is assigned to it. Switching the fans' outlets with their level would only add roles here.
"""

from typing import NamedTuple

from growbridge.archive.models import Channel
from growbridge.ports import Capabilities

OUTLET_COUNT = 5  # O1..O5 on the AC5


class OutletRole(NamedTuple):
    number: int
    role: str  # switch, with_light, pump or none
    channel: Channel | None


def _role(capabilities: Capabilities, number: int) -> OutletRole:
    owners = [channel for channel, outlet in capabilities.outlets.items() if outlet == number]
    if not owners:
        return OutletRole(number, "none", None)
    channel = owners[0]
    if channel is Channel.PUMP:
        return OutletRole(number, "pump", channel)
    if channel is Channel.LIGHT and capabilities.light_power_outlet == number:
        return OutletRole(number, "with_light", channel)
    return OutletRole(number, "switch", channel)


def outlet_roles(capabilities: Capabilities) -> tuple[OutletRole, ...]:
    """O1..O5 in order, each with its role."""
    return tuple(_role(capabilities, number) for number in range(1, OUTLET_COUNT + 1))


def switchable(capabilities: Capabilities, number: int) -> OutletRole | None:
    """The outlet's role when an operator may switch it; ``None`` otherwise."""
    found = _role(capabilities, number)
    return found if found.role == "switch" else None
