"""Build the training dataset of one snapshot: the CSV tables and ``croissant.json`` as bytes."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from growbridge.archive.models import ManualMeasurement, ResearchProtocol
from growbridge.dataset.croissant import croissant
from growbridge.dataset.csvfmt import write_csv
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.dataset.rows_design import treatment_rows, unit_rows, variable_rows
from growbridge.dataset.rows_records import (
    ALL_OUTCOMES,
    ActionRows,
    MeasurementRows,
    action_rows,
    intervention_rows,
    measurement_rows,
    withheld_rows,
)
from growbridge.dataset.rows_samples import SampleRows, sample_rows
from growbridge.dataset.schema import TABLES
from growbridge.dataset.source import ExportRefused, SnapshotData
from growbridge.research.holdout import Holdout
from growbridge.vocab.catalog import Catalog
from growbridge.vocab.curie import taxon_problems

METADATA_FILE = "croissant.json"
COUNT_NAMES: tuple[str, ...] = (
    "unmapped_variables",
    "unresolved_sensor_keys",
    "non_numeric_values",
    "excluded_at_freeze",
    "withheld_at_export",
    "superseded_records",
    "corrected_after_freeze",
    "notes_dropped",
    "other_triggers",
    "unplaced_measurements",
)


@dataclass(frozen=True)
class ExportInputs:
    data: SnapshotData
    protocol: ResearchProtocol
    round_number: int
    catalog: Catalog
    holdouts: tuple[Holdout, ...]
    keep: Callable[[ManualMeasurement], bool]  # the holdout filter as registered now
    pseudonym: Pseudonymizer
    licence: str
    creator: str
    url: str | None
    corrected_after_freeze: tuple[str, ...]  # snapshot record ids corrected after the freeze
    software_version: str


def croissant_problems(inputs: ExportInputs) -> tuple[str, ...]:
    """What keeps the protocol's crop from being described in Croissant; empty when nothing."""
    return tuple(taxon_problems(inputs.protocol.crop_taxon, inputs.protocol.cultivar))


def _refuse_incomplete(inputs: ExportInputs) -> None:
    protocol = inputs.protocol
    problems = croissant_problems(inputs)
    if problems:
        raise ExportRefused(
            f"Protocol {protocol.id} version {protocol.version} cannot describe the dataset: "
            + "; ".join(problems)
        )
    if not inputs.licence.strip():
        raise ExportRefused("Name the licence the dataset is released under; it is empty.")
    if not inputs.creator.strip():
        raise ExportRefused("Name the creator of the dataset; it is empty.")


def _variable_ids(*row_sets: Iterable[Mapping[str, object]]) -> set[str]:
    return {str(row["variable_id"]) for rows in row_sets for row in rows if row["variable_id"]}


@dataclass(frozen=True)
class DatasetTables:
    tables: dict[str, bytes]  # every file of ``schema.TABLES``
    counts: dict[str, int]  # COUNT_NAMES to value


@dataclass(frozen=True)
class _Parts:
    trusted: SampleRows
    untrusted: SampleRows
    measured: MeasurementRows
    actions: ActionRows
    treatments: tuple[dict, ...]
    withheld: tuple[dict, ...]


def _parts(inputs: ExportInputs) -> _Parts:
    data, catalog, round_number = inputs.data, inputs.catalog, inputs.round_number
    return _Parts(
        trusted=sample_rows(data.samples, round_number, catalog, data.frozen_periods),
        untrusted=sample_rows(data.samples_untrusted, round_number, catalog, data.frozen_periods),
        measured=measurement_rows(
            data.measurements, inputs.keep, inputs.protocol, round_number, catalog, inputs.pseudonym
        ),
        actions=action_rows(data.actions, inputs.pseudonym),
        treatments=treatment_rows(inputs.protocol),
        withheld=withheld_rows(inputs.holdouts, catalog),
    )


def _variables(inputs: ExportInputs, p: _Parts) -> tuple[dict, ...]:
    referenced = _variable_ids(
        p.trusted.sensor, p.untrusted.sensor, p.measured.rows, p.treatments, p.withheld
    ) | set(inputs.protocol.variables)
    referenced.discard(ALL_OUTCOMES)
    return variable_rows(referenced, inputs.data.catalog_record, inputs.catalog)


def _rows(
    inputs: ExportInputs, p: _Parts, variables: tuple[dict, ...]
) -> dict[str, tuple[dict, ...]]:
    return {
        "variables.csv": variables,
        "treatments.csv": p.treatments,
        "units.csv": unit_rows(inputs.protocol),
        "sensor_readings.csv": p.trusted.sensor,
        "sensor_readings_untrusted.csv": p.untrusted.sensor,
        "device_states.csv": p.trusted.device,
        "device_states_untrusted.csv": p.untrusted.device,
        "measurements.csv": p.measured.rows,
        "actions.csv": p.actions.rows,
        "interventions.csv": intervention_rows(inputs.data.interventions, inputs.pseudonym),
        "withheld.csv": p.withheld,
    }


def _counts(inputs: ExportInputs, p: _Parts, variables: tuple[dict, ...]) -> dict[str, int]:
    return {
        "unmapped_variables": sum(not row["mapped"] for row in variables),
        "unresolved_sensor_keys": p.trusted.unresolved_keys + p.untrusted.unresolved_keys,
        "non_numeric_values": p.trusted.non_numeric + p.untrusted.non_numeric,
        "excluded_at_freeze": int(inputs.data.manifest["measurements_excluded"]),
        "withheld_at_export": p.measured.withheld_at_export,
        "superseded_records": p.measured.superseded,
        "corrected_after_freeze": len(set(inputs.corrected_after_freeze)),
        "notes_dropped": p.actions.notes_dropped,
        "other_triggers": p.actions.other_triggers,
        "unplaced_measurements": p.measured.unplaced,
    }


def dataset_tables(inputs: ExportInputs) -> DatasetTables:
    """The tables and their counts, without the licence, creator and taxon a release needs."""
    parts = _parts(inputs)
    variables = _variables(inputs, parts)
    rows = _rows(inputs, parts, variables)
    tables = {t.file: write_csv(t, rows[t.file]) for t in TABLES}
    return DatasetTables(tables=tables, counts=_counts(inputs, parts, variables))


def build_dataset(inputs: ExportInputs) -> dict[str, bytes]:
    """File name to content: every table of ``schema.TABLES`` and ``croissant.json``."""
    _refuse_incomplete(inputs)
    built = dataset_tables(inputs)
    metadata = croissant(built.tables, inputs, built.counts)
    text = json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return {**built.tables, METADATA_FILE: text.encode("utf-8")}
