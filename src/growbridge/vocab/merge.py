"""Merge confirmed local entries into the packaged catalog."""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from growbridge.archive.ids import canonical_json
from growbridge.archive.models import Model
from growbridge.vocab.catalog import (
    Catalog,
    CatalogError,
    Variable,
    check_entries,
    check_unit_refs,
)


class CatalogConflict(Model):
    variable_id: str
    clash: Literal["id", "alias", "invalid"]
    local_digest: str
    packaged_digest: str | None
    detail: str = ""


@dataclass(frozen=True)
class MergeResult:
    catalog: Catalog
    conflicts: tuple[CatalogConflict, ...]
    released: frozenset[str]


def merged_catalog(base: Catalog, local: Sequence[Variable]) -> MergeResult:
    """The packaged catalog plus the local entries that still fit it. A local entry equal to its
    packaged namesake is released; one that clashes keeps winning and is reported."""
    kept: list[Variable] = []
    conflicts: list[CatalogConflict] = []
    released: set[str] = set()
    variables = {v.id: v for v in base.variables}
    for entry in local:
        packaged = variables.get(entry.id)
        if packaged is not None and packaged.defining_digest() == entry.defining_digest():
            released.add(entry.id)
            continue
        trial = dict(variables)
        clash: CatalogConflict | None = None
        if packaged is not None:
            del trial[entry.id]
            clash = CatalogConflict(
                variable_id=entry.id,
                clash="id",
                local_digest=entry.defining_digest(),
                packaged_digest=packaged.defining_digest(),
            )
        else:
            owner = next((v for v in trial.values() if entry.id in v.aliases), None)
            if owner is not None:
                aliases = tuple(a for a in owner.aliases if a != entry.id)
                trial[owner.id] = owner.model_copy(update={"aliases": aliases})
                clash = CatalogConflict(
                    variable_id=entry.id,
                    clash="alias",
                    local_digest=entry.defining_digest(),
                    packaged_digest=None,
                )
        try:
            candidate = [*trial.values(), *kept, entry]
            check_entries(candidate)
            check_unit_refs(dict(base.unit_refs), candidate)
        except CatalogError as err:
            conflicts.append(
                CatalogConflict(
                    variable_id=entry.id,
                    clash="invalid",
                    local_digest=entry.defining_digest(),
                    packaged_digest=None,
                    detail=str(err),
                )
            )
            continue
        variables = trial
        kept.append(entry)
        if clash is not None:
            conflicts.append(clash)
    if not kept:
        return MergeResult(base, tuple(conflicts), frozenset(released))
    ordered = sorted(kept, key=lambda v: v.id)
    payload = canonical_json([v.model_dump(mode="json") for v in ordered])
    digest = hashlib.sha256(f"{base.digest}\n{payload}".encode()).hexdigest()
    everything = tuple(sorted([*variables.values(), *kept], key=lambda v: v.id))
    catalog = Catalog(
        base.version,
        digest,
        base.unit_aliases,
        everything,
        unit_refs=base.unit_refs,
        local_ids=frozenset(v.id for v in kept),
    )
    return MergeResult(catalog, tuple(conflicts), frozenset(released))
