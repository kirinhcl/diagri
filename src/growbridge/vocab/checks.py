"""Checks of a protocol and of a manual measurement against the variable catalog (spec §6)."""

import math

from growbridge.archive.models import Channel, ManualMeasurement, ResearchProtocol
from growbridge.vocab.catalog import Catalog, Variable

CHANNELS = frozenset(c.value for c in Channel)
EXAMPLES = {"level": "70", "daily_hours": "16"}  # a value of each measure, for the refusal's text


def check_protocol(
    protocol: ResearchProtocol, catalog: Catalog, declared_before: frozenset[str]
) -> list[str]:
    """Every problem found; an empty list means the protocol may be saved."""
    problems: list[str] = []
    if not protocol.variables:
        problems.append("declare the protocol's variables (the `variables` list is empty)")
    seen: set[str] = set()
    for name in protocol.variables:
        if name in seen:
            problems.append(f"variable {name} is listed twice")
        seen.add(name)
        problems.extend(_variable_problems(name, catalog, declared_before))
    problems.extend(_endpoint_problems(protocol.analysis.primary_endpoint, seen, catalog))
    for treatment in protocol.treatments:
        for key, value in treatment.factors.items():
            problems.extend(_factor_problems(treatment.id, key, catalog))
            problems.extend(_value_problems(treatment.id, key, value, catalog))
    return problems


def _value_problems(treatment_id: str, key: str, value: float | str, catalog: Catalog) -> list[str]:
    """A factor the device applies (as ``planning.requirements`` finds them) needs a number:
    nothing can be compared with a text, so nobody could tell whether the device gave it. A level
    must be a whole number, the only levels the device takes; hours a day may be a fraction."""
    entry = catalog.get(key)
    applies = entry.applies if entry is not None else None
    if key not in CHANNELS and applies is None:
        return []
    measure = "level" if key in CHANNELS or applies is None else applies.measure
    if not isinstance(value, str) and math.isfinite(value):
        if measure != "level" or float(value).is_integer():
            return []
        return [
            f"treatment {treatment_id}: factor {key} is a level the device applies, so its value"
            f" must be a whole number such as {EXAMPLES[measure]}, not {value}"
        ]
    return [
        f"treatment {treatment_id}: factor {key} is applied by the device, so its value"
        f' must be a plain number such as {EXAMPLES[measure]}, not "{value}"'
        " (a number typed with extra zeros, such as 70.0, counts as text)"
    ]


def _variable_problems(name: str, catalog: Catalog, declared_before: frozenset[str]) -> list[str]:
    entry = catalog.get(name)
    if entry is None:
        found = catalog.resolve(name)
        if found is not None:
            return [f"variable {name} is an alias: use the standard ID {found.id}"]
        return [f"variable {name} is not in the catalog"]
    if entry.deprecated and name not in declared_before:
        replacement = f": use {entry.replaced_by}" if entry.replaced_by else ""
        return [f"variable {name} is deprecated{replacement}"]
    return []


def _endpoint_problems(endpoint: str, declared: set[str], catalog: Catalog) -> list[str]:
    """The endpoint is analysed from manual measurements only, so it must be a manual variable."""
    problems: list[str] = []
    if endpoint not in declared:
        problems.append(f"the primary endpoint {endpoint} must be listed in variables")
    entry = catalog.get(endpoint)
    if entry is not None and entry.kind != "manual":
        problems.append(
            f"the primary endpoint {endpoint} is a {entry.kind} variable: it must be a manual one"
        )
    return problems


def _factor_problems(treatment_id: str, key: str, catalog: Catalog) -> list[str]:
    entry = catalog.get(key)
    if entry is not None and entry.kind == "factor":
        return []
    found = catalog.resolve(key)
    hint = (
        f" (use the standard ID {found.id})" if found is not None and found.kind == "factor" else ""
    )
    return [f"treatment {treatment_id}: factor {key} is not a factor in the catalog{hint}"]


def check_measurement(
    record: ManualMeasurement, catalog: Catalog, declared: frozenset[str]
) -> list[str]:
    """Every problem found; an empty list means the measurement may be stored.

    The metric must be a variable the experiment's protocol declared, matched exactly. A declared
    variable that has since been deprecated is still accepted: deprecation is not checked at entry.
    """
    if not declared:
        return [
            f"the protocol of experiment {record.experiment_id} declares no variables:"
            " save a protocol version that declares them and run a new round with it first"
        ]
    entry = catalog.get(record.metric) if record.metric in declared else None
    if entry is None:
        names = ", ".join(sorted(declared))
        return [f"metric {record.metric!r} is not a declared variable; declared: {names}"]
    return _entry_problems(record, entry)


def _entry_problems(record: ManualMeasurement, entry: Variable) -> list[str]:
    problems: list[str] = []
    if entry.kind != "manual":
        problems.append(f"variable {entry.id} is a {entry.kind} variable, not a manual one")
    if record.unit != entry.unit:
        problems.append(f"variable {entry.id} is recorded in {entry.unit}, not {record.unit}")
    if entry.min is not None and record.value < entry.min:
        problems.append(f"value {record.value} is below the minimum {entry.min} of {entry.id}")
    if entry.max is not None and record.value > entry.max:
        problems.append(f"value {record.value} is above the maximum {entry.max} of {entry.id}")
    return problems
