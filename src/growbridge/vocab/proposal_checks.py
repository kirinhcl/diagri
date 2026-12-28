"""Field-by-field checks of a proposed catalog entry, built on the catalog's own rules."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping
from typing import Any

from growbridge.archive.models import Channel
from growbridge.vocab.catalog import (
    ID_PATTERN,
    MEASURES,
    Applies,
    Catalog,
    EntryProblem,
    Variable,
    variable_problems,
)

ENTRY_FIELDS = (
    "id",
    "kind",
    "label_en",
    "label_zh",
    "quantity",
    "unit",
    "method",
    "min",
    "max",
    "applies_channel",
    "applies_measure",
)
PROPOSABLE_KINDS = frozenset({"manual", "factor"})
LABEL_CHARS = 80
METHOD_CHARS = 500
UNIT_CHARS = 32

_REQUIRED = ("id", "kind", "label_en", "label_zh", "quantity", "unit")
_LIMITS = {
    "label_en": LABEL_CHARS,
    "label_zh": LABEL_CHARS,
    "method": METHOD_CHARS,
    "unit": UNIT_CHARS,
}
_KINDS = ("manual", "sensor", "factor")


def _text(fields: Mapping[str, Any], name: str) -> str:
    value = fields.get(name)
    return "" if value is None else str(value).strip()


def _number(fields: Mapping[str, Any], name: str) -> tuple[float | None, bool]:
    """The numeric value of a bound (None when unset) and whether it was unreadable."""
    raw = _text(fields, name)
    if not raw:
        return None, False
    if "_" in raw:  # float() reads "1_0" as 10, which is Python's notation and likely a typo
        return None, True
    try:
        number = float(raw)
    except ValueError:
        return None, True
    if not math.isfinite(number):
        return None, True
    return number, False


def _applies(fields: Mapping[str, Any]) -> Applies | None:
    """The device link the flat fields name, or None unless both are known values."""
    channel, measure = _text(fields, "applies_channel"), _text(fields, "applies_measure")
    if channel not in {c.value for c in Channel} or measure not in MEASURES:
        return None
    return Applies(channel=Channel(channel), measure=measure)  # type: ignore[arg-type]


def _candidate(fields: Mapping[str, Any]) -> Variable:
    kind = _text(fields, "kind")
    return Variable(
        id=_text(fields, "id"),
        kind=kind if kind in _KINDS else "manual",  # type: ignore[arg-type]
        label_en=_text(fields, "label_en"),
        label_zh=_text(fields, "label_zh"),
        quantity=_text(fields, "quantity"),
        unit=_text(fields, "unit"),
        method=_text(fields, "method"),
        min=_number(fields, "min")[0],
        max=_number(fields, "max")[0],
        applies=_applies(fields),
    )


def proposed_entry(fields: Mapping[str, Any]) -> Variable:
    """The entry a proposal describes. Call it only once ``proposal_problems`` is empty."""
    return _candidate(fields)


def _factor_problems(fields: Mapping[str, Any], add: Callable[..., None]) -> None:
    channel, measure = _text(fields, "applies_channel"), _text(fields, "applies_measure")
    if not channel and not measure:
        add(
            "kind",
            "factor_deferred",
            "a factor entry needs the channel and the measure the device applies it by",
        )
        return
    for name, value, known in (
        ("applies_channel", channel, {c.value for c in Channel}),
        ("applies_measure", measure, set(MEASURES)),
    ):
        if not value:
            add(name, "required", f"{name} is required")
        elif value not in known:
            add(name, f"{name}_unknown", f"{value} is not a known {name.split('_')[1]}")


def _own_problems(
    fields: Mapping[str, Any], catalog: Catalog, taken: Collection[str]
) -> list[EntryProblem]:
    found: list[EntryProblem] = []

    def add(field: str, code: str, message: str, expected: str | None = None) -> None:
        found.append(EntryProblem(field=field, code=code, message=message, expected=expected))

    for name in _REQUIRED:
        if not _text(fields, name):
            add(name, "required", f"{name} is required")
    for name, limit in _LIMITS.items():
        if len(_text(fields, name)) > limit:
            add(name, "too_long", f"{name} is at most {limit} characters")
    entry_id = _text(fields, "id")
    if entry_id and not ID_PATTERN.match(entry_id):
        add("id", "id_format", f"id must match {ID_PATTERN.pattern}")
    elif entry_id and (catalog.resolve(entry_id) is not None or entry_id in taken):
        add("id", "id_taken", f"{entry_id} is already used")
    kind = _text(fields, "kind")
    if kind == "factor":
        _factor_problems(fields, add)
    elif kind and kind not in PROPOSABLE_KINDS:
        add("kind", "kind_not_allowed", f"only {', '.join(sorted(PROPOSABLE_KINDS))} entries")
    unit = _text(fields, "unit")
    if any(ch.isspace() for ch in unit):
        add("unit", "unit_spaces", "a unit has no spaces")
    if unit in catalog.unit_aliases:
        standard = catalog.unit_aliases[unit]
        add("unit", "unit_alias", f"use {standard}", expected=standard)
    for name in ("min", "max"):
        if _number(fields, name)[1]:
            add(name, "not_a_number", f"{name} must be a number")
    return found


def proposal_problems(
    fields: Mapping[str, Any], catalog: Catalog, taken: Collection[str] = ()
) -> tuple[EntryProblem, ...]:
    """Every problem with a proposal, grouped by field in ``ENTRY_FIELDS`` order."""
    found = _own_problems(fields, catalog, taken)
    flagged = {p.field for p in found}
    ids = {v.id for v in catalog.variables}
    found.extend(p for p in variable_problems(_candidate(fields), ids) if p.field not in flagged)
    order = {name: index for index, name in enumerate(ENTRY_FIELDS)}
    return tuple(sorted(found, key=lambda p: order.get(p.field, len(order))))
