"""Rows for variables.csv, treatments.csv, units.csv and stages.csv."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from growbridge.archive.models import ResearchProtocol
from growbridge.dataset.source import ExportRefused
from growbridge.vocab.catalog import Catalog, Variable


def _entry(variable_id: str, catalog_record: Mapping[str, Any], current: Catalog) -> Variable:
    """The entry the snapshot froze, else the current one; defining fields cannot differ."""
    for raw in catalog_record.get("variables", ()):
        if raw.get("id") == variable_id:
            return Variable.model_validate(raw)
    found = current.get(variable_id)
    if found is None:
        raise ExportRefused(
            f"Variable {variable_id} is in neither the snapshot's catalog nor the current one."
        )
    return found


def variable_rows(
    referenced: Iterable[str], catalog_record: Mapping[str, Any], current: Catalog
) -> tuple[dict, ...]:
    rows = []
    for variable_id in sorted(set(referenced)):
        entry = _entry(variable_id, catalog_record, current)
        now = current.get(variable_id)
        refs = now.refs if now else ()
        rows.append(
            {
                "variable_id": entry.id,
                "kind": entry.kind,
                "label_en": entry.label_en,
                "quantity": entry.quantity,
                "unit_ucum": entry.unit,
                "unit_uo": current.unit_refs.get(entry.unit),
                "method": entry.method,
                "min": entry.min,
                "max": entry.max,
                "refs": " ".join(refs),
                "mapped": bool(refs),
                "local": entry.id in current.local_ids,
            }
        )
    return tuple(rows)


def treatment_rows(protocol: ResearchProtocol) -> tuple[dict, ...]:
    rows = []
    for treatment in protocol.treatments:
        base = {
            "treatment_id": treatment.id,
            "name": treatment.name,
            "is_control": treatment.id == protocol.control_treatment_id,
        }
        factors = sorted(treatment.factors.items()) or [(None, None)]
        rows.extend({**base, "variable_id": key, "value": value} for key, value in factors)
    return tuple(rows)


def unit_rows(protocol: ResearchProtocol) -> tuple[dict, ...]:
    return tuple(
        {"round": a.round, "block": a.block, "unit": a.unit, "treatment_id": a.treatment_id}
        for a in protocol.allocations
    )


@dataclass(frozen=True)
class StagePlace:
    """A stage the workflow knows. ``protocol_stage`` and ``name`` are None when not recorded,
    ``is_snapshot_stage`` when no single stage matches the snapshot's window."""

    stage_id: str
    protocol_stage: int | None
    name: str | None
    is_snapshot_stage: bool | None


def stage_rows(referenced: Iterable[str | None], places: Sequence[StagePlace]) -> tuple[dict, ...]:
    """One row for each stage the exported rows name and for the snapshot's own stage. The other
    stages of ``places`` are left out: a run sheet filed after the freeze must not change the
    export. A stage the workflow does not know has a row too, so every ``stage_id`` is found."""
    known = {place.stage_id: place for place in places}
    frozen = {place.stage_id for place in places if place.is_snapshot_stage}
    rows = []
    for stage_id in sorted({s for s in referenced if s} | frozen):
        place = known.get(stage_id)
        rows.append(
            {
                "stage_id": stage_id,
                "protocol_stage": place.protocol_stage if place else None,
                "protocol_stage_name": place.name if place else None,
                "is_snapshot_stage": stage_id in frozen if frozen else None,
            }
        )
    return tuple(rows)
