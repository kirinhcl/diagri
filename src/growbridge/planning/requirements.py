"""What a treatment asks of a device channel, and in which way (a level, or hours a day)."""

from __future__ import annotations

from typing import Literal

from growbridge.archive.models import Channel, Model, Treatment
from growbridge.vocab import Catalog

CHANNELS = frozenset(c.value for c in Channel)


class Requirement(Model):
    factor: str
    channel: Channel
    measure: Literal["level", "daily_hours"]
    value: float


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def requirements(treatment: Treatment, catalog: Catalog | None) -> tuple[Requirement, ...]:
    """The factors of ``treatment`` a run sheet can be checked against, in factor order.

    A key that names a channel and holds a number is a level, whatever the catalog says. Any
    other key counts only when the catalog says which channel applies it and how; without a
    catalog, or for a key it does not know, nothing is asked.
    """
    found: list[Requirement] = []
    for key, value in treatment.factors.items():
        if not _number(value):
            continue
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
