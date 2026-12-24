"""Build the training dataset of one snapshot: the CSV tables and ``croissant.json`` as files.

The result package is built in a thread beside the control loop, and for a stage of weeks the
tables of its samples reach gigabytes, so they go to disk one sample at a time."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from growbridge.archive.ids import CHUNK_BYTES
from growbridge.archive.models import ManualMeasurement, ResearchProtocol, SampleRecord
from growbridge.dataset.croissant import croissant
from growbridge.dataset.csvfmt import TableWriter, write_csv
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.dataset.rows_design import (
    StagePlace,
    stage_rows,
    treatment_rows,
    unit_rows,
    variable_rows,
)
from growbridge.dataset.rows_records import (
    ALL_OUTCOMES,
    ActionRows,
    MeasurementRows,
    action_rows,
    intervention_rows,
    measurement_rows,
    withheld_rows,
)
from growbridge.dataset.rows_samples import sample_rows, time_of
from growbridge.dataset.schema import TABLES, table
from growbridge.dataset.source import ExportRefused, SampleFile, SnapshotData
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
    stages: tuple[StagePlace, ...]  # the experiment's stages, as the workflow recorded them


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


def _stage_ids(*row_sets: Iterable[Mapping[str, object]]) -> set[str]:
    return {str(row["stage_id"]) for rows in row_sets for row in rows if row["stage_id"]}


@dataclass(frozen=True)
class DatasetTables:
    tables: dict[str, Path]  # every file of ``schema.TABLES``
    counts: dict[str, int]  # COUNT_NAMES to value


@dataclass(frozen=True)
class _Written:
    """What is still needed of the samples once their two tables are on disk."""

    variables: frozenset[str]
    stages: frozenset[str]
    unresolved_keys: int
    non_numeric: int


@dataclass(frozen=True)
class _Parts:
    trusted: _Written
    untrusted: _Written
    measured: MeasurementRows
    actions: ActionRows
    treatments: tuple[dict, ...]
    withheld: tuple[dict, ...]


def _row_order(sample: SampleRecord) -> tuple[float, str]:
    """The sort key both sample tables share, down to the rows of one sample."""
    return time_of(sample)[0], sample.id


def _write_samples(
    inputs: ExportInputs, samples: SampleFile, folder: Path, sensor_file: str, device_file: str
) -> _Written:
    variables: set[str] = set()
    stages: set[str] = set()
    unresolved = non_numeric = 0
    options = {"encoding": "utf-8", "newline": "", "buffering": CHUNK_BYTES}
    with (
        open(folder / sensor_file, "w", **options) as sensor_out,
        open(folder / device_file, "w", **options) as device_out,
    ):
        sensor = TableWriter(table(sensor_file), sensor_out)
        device = TableWriter(table(device_file), device_out)
        for sample in samples.in_order(_row_order):
            rows = sample_rows(
                [sample], inputs.round_number, inputs.catalog, inputs.data.frozen_periods
            )
            sensor.write(rows.sensor)
            device.write(rows.device)
            variables |= _variable_ids(rows.sensor)
            stages |= _stage_ids(rows.sensor, rows.device)
            unresolved += rows.unresolved_keys
            non_numeric += rows.non_numeric
    return _Written(frozenset(variables), frozenset(stages), unresolved, non_numeric)


def _parts(inputs: ExportInputs, folder: Path) -> _Parts:
    data, catalog, round_number = inputs.data, inputs.catalog, inputs.round_number
    return _Parts(
        measured=measurement_rows(
            data.measurements, inputs.keep, inputs.protocol, round_number, catalog, inputs.pseudonym
        ),
        actions=action_rows(data.actions, inputs.pseudonym),
        treatments=treatment_rows(inputs.protocol),
        withheld=withheld_rows(inputs.holdouts, catalog),
        trusted=_write_samples(  # last: it takes minutes, and a refusal above takes none
            inputs, data.samples, folder, "sensor_readings.csv", "device_states.csv"
        ),
        untrusted=_write_samples(
            inputs,
            data.samples_untrusted,
            folder,
            "sensor_readings_untrusted.csv",
            "device_states_untrusted.csv",
        ),
    )


def _variables(inputs: ExportInputs, p: _Parts) -> tuple[dict, ...]:
    referenced = _variable_ids(p.measured.rows, p.treatments, p.withheld)
    referenced |= p.trusted.variables | p.untrusted.variables | set(inputs.protocol.variables)
    referenced.discard(ALL_OUTCOMES)
    return variable_rows(referenced, inputs.data.catalog_record, inputs.catalog)


def _rows(
    inputs: ExportInputs, p: _Parts, variables: tuple[dict, ...]
) -> dict[str, tuple[dict, ...]]:
    """The rows of every table but the samples', which are written already."""
    interventions = intervention_rows(inputs.data.interventions, inputs.pseudonym)
    # never from the measurements: a holdout must not show in the stages
    stages = _stage_ids(p.actions.rows, interventions) | p.trusted.stages | p.untrusted.stages
    return {
        "variables.csv": variables,
        "treatments.csv": p.treatments,
        "units.csv": unit_rows(inputs.protocol),
        "stages.csv": stage_rows(stages, inputs.stages),
        "measurements.csv": p.measured.rows,
        "actions.csv": p.actions.rows,
        "interventions.csv": interventions,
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


def dataset_tables(inputs: ExportInputs, folder: Path) -> DatasetTables:
    """The tables, written into ``folder``, and their counts, without the licence, creator and
    taxon a release needs. When it raises, the caller removes what was written."""
    parts = _parts(inputs, folder)
    variables = _variables(inputs, parts)
    for name, rows in _rows(inputs, parts, variables).items():
        (folder / name).write_bytes(write_csv(table(name), rows))
    tables = {t.file: folder / t.file for t in TABLES}
    return DatasetTables(tables=tables, counts=_counts(inputs, parts, variables))


def write_dataset(inputs: ExportInputs, folder: Path) -> None:
    """Write every table of ``schema.TABLES`` and ``croissant.json`` into ``folder``."""
    _refuse_incomplete(inputs)
    built = dataset_tables(inputs, folder)
    metadata = croissant(built.tables, inputs, built.counts)
    text = json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    (folder / METADATA_FILE).write_bytes(text.encode("utf-8"))


def build_dataset(inputs: ExportInputs) -> dict[str, bytes]:
    """The files of ``write_dataset`` as name to content: only for a dataset known to be small."""
    with tempfile.TemporaryDirectory() as folder:
        write_dataset(inputs, Path(folder))
        return {path.name: path.read_bytes() for path in Path(folder).iterdir()}
