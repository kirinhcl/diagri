"""Loading and checking the variable catalog (``catalog.toml``).

The catalog is append-only: an entry's defining fields never change once released, which
``catalog.lock.json`` pins. Names resolve exactly, with no fuzzy matching.
"""

import functools
import hashlib
import re
import tomllib
from collections.abc import Collection, Iterable, Mapping, Sequence
from importlib import resources
from types import MappingProxyType
from typing import Any, Literal

from pydantic import SerializerFunctionWrapHandler, ValidationError, model_serializer

from growbridge.archive.ids import content_digest
from growbridge.archive.models import Channel, Model
from growbridge.vocab.curie import curie_prefix

QUANTITIES = frozenset(
    {
        "temperature",
        "relative_humidity",
        "pressure",
        "concentration",
        "photon_flux_density",
        "area_growth_rate",
        "length",
        "mass",
        "level",
        "duration",
        "count",
        "score",
    }
)
MEASURES = ("level", "daily_hours")
DEFINING_FIELDS = ("id", "kind", "quantity", "unit", "method", "min", "max")
ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,62}$")


class CatalogError(ValueError):
    pass


class Applies(Model):
    """How the device applies a factor: which channel carries it, and as what."""

    channel: Channel
    measure: Literal["level", "daily_hours"]


class Variable(Model):
    id: str
    kind: Literal["manual", "sensor", "factor"]
    label_en: str
    label_zh: str
    quantity: str
    unit: str
    method: str = ""
    min: float | None = None
    max: float | None = None
    aliases: tuple[str, ...] = ()
    deprecated: bool = False
    replaced_by: str | None = None
    refs: tuple[str, ...] = ()
    applies: Applies | None = None

    @model_serializer(mode="wrap")
    def _without_empty_applies(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """An entry without ``applies`` dumps and digests exactly as it did before the field."""
        dumped = handler(self)
        if self.applies is None:
            dumped.pop("applies", None)
        return dumped

    def defining_digest(self) -> str:
        defining: dict[str, Any] = {name: getattr(self, name) for name in DEFINING_FIELDS}
        if self.applies is not None:
            defining["applies"] = self.applies.model_dump(mode="json")
        return content_digest(defining)


class Catalog:
    """An immutable, validated catalog. Build it with ``load_catalog``."""

    __slots__ = (
        "_by_alias",
        "_by_id",
        "digest",
        "local_ids",
        "unit_aliases",
        "unit_refs",
        "variables",
        "version",
    )

    def __init__(
        self,
        version: int,
        digest: str,
        unit_aliases: Mapping[str, str],
        variables: tuple[Variable, ...],
        *,
        unit_refs: Mapping[str, str] | None = None,
        local_ids: frozenset[str] = frozenset(),
    ) -> None:
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "digest", digest)
        object.__setattr__(self, "unit_aliases", MappingProxyType(dict(unit_aliases)))
        object.__setattr__(self, "unit_refs", MappingProxyType(dict(unit_refs or {})))
        object.__setattr__(self, "local_ids", local_ids)
        object.__setattr__(self, "variables", variables)
        object.__setattr__(self, "_by_id", {v.id: v for v in variables})
        object.__setattr__(self, "_by_alias", {a: v for v in variables for a in v.aliases})

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Catalog is immutable")

    def get(self, variable_id: str) -> Variable | None:
        return self._by_id.get(variable_id)

    def resolve(self, name: str) -> Variable | None:
        return self._by_id.get(name) or self._by_alias.get(name)

    def canonical(self, name: str) -> str | None:
        variable = self.resolve(name)
        return variable.id if variable else None

    def current(self, name: str) -> Variable | None:
        """The variable ``name`` stands for today: resolve it, then follow ``replaced_by`` to
        the end. None when the name is unknown or the replacements loop back."""
        variable = self.resolve(name)
        seen: set[str] = set()
        while variable is not None and variable.replaced_by is not None:
            if variable.id in seen:
                return None
            seen.add(variable.id)
            variable = self.get(variable.replaced_by)
        return variable

    def same(self, a: str, b: str) -> bool:
        first, second = self.canonical(a), self.canonical(b)
        if first is None and second is None:
            return a == b
        return first == second

    def snapshot_record(self, names: Iterable[str]) -> dict[str, Any]:
        """What a snapshot keeps of this catalog: its version and digest, the full entry of each
        distinct variable the names resolve to, and the names that resolve to nothing."""
        found: dict[str, Variable] = {}
        unresolved: set[str] = set()
        for name in names:
            variable = self.resolve(name)
            if variable is None:
                unresolved.add(name)
            else:
                found[variable.id] = variable
        record: dict[str, Any] = {
            "version": self.version,
            "digest": self.digest,
            "variables": [found[i].model_dump(mode="json") for i in sorted(found)],
            "unresolved": sorted(unresolved),
        }
        local = sorted(found.keys() & self.local_ids)
        if local:
            record["local"] = local
        return record


def _entry(raw: Any, index: int) -> Variable:
    label = raw.get("id", f"entry #{index}") if isinstance(raw, dict) else f"entry #{index}"
    try:
        return Variable.model_validate(raw)
    except ValidationError as exc:
        raise CatalogError(f"{label}: {exc}") from exc


def check_entries(variables: Sequence[Variable]) -> None:
    ids: set[str] = set()
    for variable in variables:
        if not ID_PATTERN.match(variable.id):
            raise CatalogError(f"{variable.id}: id must match {ID_PATTERN.pattern}")
        if variable.id in ids:
            raise CatalogError(f"{variable.id}: duplicate id")
        ids.add(variable.id)
    aliases: set[str] = set()
    for variable in variables:
        _check_variable(variable, ids)
        for alias in variable.aliases:
            if alias in ids:
                raise CatalogError(f"{variable.id}: alias {alias} equals a variable id")
            if alias in aliases:
                raise CatalogError(f"{variable.id}: duplicate alias {alias}")
            aliases.add(alias)


class EntryProblem(Model):
    """One broken rule: the field it belongs under, a stable code, and the catalog's wording.
    ``expected`` is the value the rule wants instead, when there is exactly one (the standard
    spelling of a unit written as an alias)."""

    field: str
    code: str
    message: str
    expected: str | None = None


def variable_problems(variable: Variable, ids: Collection[str]) -> tuple[EntryProblem, ...]:
    """Every per-entry rule the catalog holds, in the order ``load_catalog`` reports them."""
    found: list[EntryProblem] = []

    def add(field: str, code: str, message: str) -> None:
        found.append(EntryProblem(field=field, code=code, message=message))

    if variable.quantity not in QUANTITIES:
        add("quantity", "quantity_unknown", f"unknown quantity {variable.quantity}")
    if variable.kind == "manual" and not variable.method:
        add("method", "method_required", "a manual entry needs a method")
    if variable.aliases and variable.kind != "sensor":
        add("aliases", "aliases_not_sensor", "only sensor entries have aliases")
    if variable.replaced_by is not None:
        if not variable.deprecated:
            add(
                "replaced_by", "replaced_by_needs_deprecated", "replaced_by needs deprecated = true"
            )
        if variable.replaced_by not in ids:
            add(
                "replaced_by",
                "replaced_by_unknown",
                f"replaced_by {variable.replaced_by} is not in the catalog",
            )
    if variable.min is not None and variable.max is not None and variable.min > variable.max:
        add("max", "min_above_max", "min is above max")
    for ref in variable.refs:
        if curie_prefix(ref) is None:
            add("refs", "ref_unknown", f"ref {ref} is not a CURIE with a known prefix")
    _applies_problems(variable, found)
    return tuple(found)


def _applies_problems(variable: Variable, found: list[EntryProblem]) -> None:
    applies = variable.applies
    if applies is None:
        return
    if variable.kind != "factor":
        found.append(
            EntryProblem(
                field="applies_measure",
                code="applies_not_factor",
                message="only a factor entry can say how the device applies it",
            )
        )
        return
    quantity, unit = ("duration", "h/d") if applies.measure == "daily_hours" else ("level", "%")
    if variable.quantity != quantity:
        found.append(
            EntryProblem(
                field="quantity",
                code="applies_quantity",
                message=f"a {applies.measure} factor has quantity {quantity}",
                expected=quantity,
            )
        )
    if variable.unit != unit:
        found.append(
            EntryProblem(
                field="unit",
                code="applies_unit",
                message=f"a {applies.measure} factor has unit {unit}",
                expected=unit,
            )
        )
    if applies.measure == "daily_hours":
        if variable.min is not None and variable.min < 0:
            found.append(
                EntryProblem(
                    field="min", code="applies_range", message="daily hours cannot be below 0"
                )
            )
        if variable.max is not None and variable.max > 24:
            found.append(
                EntryProblem(
                    field="max", code="applies_range", message="daily hours cannot be above 24"
                )
            )


def _check_variable(variable: Variable, ids: Collection[str]) -> None:
    problems = variable_problems(variable, ids)
    if problems:
        raise CatalogError(f"{variable.id}: {problems[0].message}")


def check_unit_refs(unit_refs: Any, variables: Sequence[Variable]) -> dict[str, str]:
    if not isinstance(unit_refs, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in unit_refs.items()
    ):
        raise CatalogError("unit_refs must map text to text")
    used = {v.unit for v in variables}
    for key, value in unit_refs.items():
        if key not in used:
            raise CatalogError(f"unit_refs: {key} is not a unit any entry uses")
        if curie_prefix(value) != "UO":
            raise CatalogError(f"unit_refs: {key} must map to a UO term")
    return unit_refs


def load_catalog(text: str) -> Catalog:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CatalogError(f"catalog is not valid TOML: {exc}") from exc
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise CatalogError("catalog version must be a positive integer")
    units = data.get("unit_aliases", {})
    if not isinstance(units, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in units.items()
    ):
        raise CatalogError("unit_aliases must map text to text")
    entries = data.get("variable", [])
    if not isinstance(entries, list):
        raise CatalogError("variable must be an array of tables")
    variables = [_entry(raw, index) for index, raw in enumerate(entries, start=1)]
    check_entries(variables)
    unit_refs = check_unit_refs(data.get("unit_refs", {}), variables)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return Catalog(
        version,
        digest,
        units,
        tuple(sorted(variables, key=lambda v: v.id)),
        unit_refs=unit_refs,
    )


def packaged_text() -> str:
    return resources.files("growbridge.vocab").joinpath("catalog.toml").read_text("utf-8")


@functools.cache
def packaged_catalog() -> Catalog:
    return load_catalog(packaged_text())
