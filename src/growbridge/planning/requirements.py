"""What a treatment asks of a device channel, and in which way (a level, or hours a day)."""

from __future__ import annotations

import math
from typing import Literal

from growbridge.archive.models import Channel, Model, Treatment
from growbridge.vocab import Catalog

CHANNELS = frozenset(c.value for c in Channel)


class Requirement(Model):
    factor: str
    channel: Channel
    measure: Literal["level", "daily_hours"]
    value: float | str  # a text: the treatment gives no number, so nothing can be shown to meet it

    @property
    def comparable(self) -> bool:
        return not isinstance(self.value, str)

    @property
    def quoted(self) -> str:
        """The value as a finding or a note shows it when it is no number."""
        return f'"{self.value}"'

    @property
    def settable(self) -> bool:
        """Whether the device can be set to exactly this value: a level is a whole number."""
        if isinstance(self.value, str):
            return False
        return self.measure != "level" or float(self.value).is_integer()

    @property
    def level(self) -> int | float | str:
        """A level as it is compared and shown: whole as 70, else as it is (70.5), a text quoted."""
        if isinstance(self.value, str):
            return self.quoted
        return int(self.value) if self.settable else self.value


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def requirements(treatment: Treatment, catalog: Catalog | None) -> tuple[Requirement, ...]:
    """The factors of ``treatment`` the device applies, in factor order.

    A key that names a channel is a level, whatever the catalog says. Any other key counts only
    when the catalog says which channel applies it and how; without a catalog, or for a key it
    does not know, nothing is asked. A value that is not a finite number is kept as text and is
    not ``comparable``: a new protocol may not hold one, one stored earlier may.
    """
    found: list[Requirement] = []
    for key, raw in treatment.factors.items():
        value = raw if _number(raw) else str(raw)
        if key in CHANNELS:
            found.append(
                Requirement(factor=key, channel=Channel(key), measure="level", value=value)
            )
            continue
        variable = catalog.get(key) if catalog is not None else None
        if variable is not None and variable.applies is not None:
            applies = variable.applies
            found.append(
                Requirement(
                    factor=key, channel=applies.channel, measure=applies.measure, value=value
                )
            )
    return tuple(found)
