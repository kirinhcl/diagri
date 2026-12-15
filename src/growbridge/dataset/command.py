"""The ``export-dataset`` command: resolve the inputs from the data directory, write the files."""

from __future__ import annotations

import csv
import io
import json
import secrets
import shutil
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from growbridge.archive import store as archive_store
from growbridge.archive.clock import SystemClock
from growbridge.archive.db import Database
from growbridge.archive.models import ManualMeasurement, ResearchProtocol
from growbridge.archive.store import Archive
from growbridge.dataset.build import COUNT_NAMES, METADATA_FILE, ExportInputs, build_dataset
from growbridge.dataset.pseudonym import Pseudonymizer, load_or_create_key
from growbridge.dataset.schema import TABLES
from growbridge.dataset.source import ExportRefused, SnapshotData, read_snapshot
from growbridge.research import holdout as holdout_module
from growbridge.research.holdout import HoldoutRegistry
from growbridge.vocab import Catalog, packaged_catalog
from growbridge.vocab.merge import merged_catalog
from growbridge.vocab.proposals import read_confirmed_entries
from growbridge.workflow import store as workflow_store
from growbridge.workflow.store import WorkflowStore

DATABASES = ("archive", "workflow", "agents")
# the namespaces the constructors used below migrate, per database
NAMESPACES: dict[str, dict[str, int]] = {
    "archive": {archive_store.NAMESPACE: len(archive_store.STEPS)},
    "workflow": {workflow_store.NAMESPACE: len(workflow_store.STEPS)},
    "agents": {"research_holdout": len(holdout_module.STEPS)},
}
BUSY = "The data directory is busy ({error}); try again."
UNREADABLE = "SQLite could not read the data directory: {error}."
# SQLITE_BUSY and SQLITE_LOCKED; an extended code keeps its primary code in the low byte
LOCK_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
LOCK_TEXTS = ("database is locked", "database table is locked", "database schema is locked")
OLD_SCHEMA = (
    "The schema of {name}.sqlite3 is older than this growbridge ({what}). "
    "Start the daemon once with this version, then export."
)


@dataclass(frozen=True)
class ExportSummary:
    out: Path
    rows: Mapping[str, int]
    counts: Mapping[str, int]


def _check_out(data_dir: Path, out: Path) -> None:
    if out.exists():
        raise ExportRefused(f"{out} already exists; name a directory that does not.")
    if not out.parent.is_dir():
        raise ExportRefused(f"The parent of {out} does not exist.")
    resolved = out.resolve()
    root = data_dir.resolve()
    if resolved == root or root in resolved.parents:
        raise ExportRefused(f"{out} lies inside the data directory {data_dir}; write it elsewhere.")


def _check_databases(data_dir: Path) -> None:
    for name in DATABASES:
        if not (data_dir / f"{name}.sqlite3").is_file():
            raise ExportRefused(
                f"{name}.sqlite3 is missing from {data_dir}; this is not a daemon data directory "
                "(it would be created empty, and a missing holdout registry exports no holdouts)."
            )


def _is_lock(error: sqlite3.Error) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None and code & 0xFF in LOCK_CODES:
        return True
    return str(error).startswith(LOCK_TEXTS)


def _refusal(error: sqlite3.DatabaseError) -> ExportRefused:
    """Only a lock is worth trying again; anything else names what SQLite found."""
    return ExportRefused((BUSY if _is_lock(error) else UNREADABLE).format(error=error))


def _lag(name: str) -> str | None:
    """What is behind in one database, read without writing; None when it is current."""
    path = Path(name)
    # as_uri escapes '#', '?' and '%', which would otherwise cut or decode the URI and lose mode=ro
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            return f"journal mode {mode}"
        try:
            rows = connection.execute("SELECT namespace, step FROM schema_steps").fetchall()
        except sqlite3.OperationalError as error:
            if not str(error).startswith("no such table"):
                raise
            return "no schema recorded"
    finally:
        connection.close()
    done = {(namespace, step) for namespace, step in rows}
    for namespace, count in NAMESPACES[path.stem].items():
        missing = [i for i in range(count) if (namespace, i) not in done]
        if missing:
            return f"{namespace} lacks step {missing[0]}"
    return None


def _check_schema(data_dir: Path) -> None:
    try:
        for name in DATABASES:
            lag = _lag(str(data_dir / f"{name}.sqlite3"))
            if lag:
                raise ExportRefused(OLD_SCHEMA.format(name=name, what=lag))
    except sqlite3.ProgrammingError:
        raise  # a fault in growbridge, not in the data directory
    except sqlite3.DatabaseError as error:
        raise _refusal(error) from error


def _only(found: Sequence[object], what: str, experiment_id: str) -> object:
    if len(found) != 1:
        listed = ", ".join(str(item) for item in found) or "none"
        raise ExportRefused(
            f"Experiment {experiment_id} must run under exactly one {what}; found {listed}."
        )
    return found[0]


def _corrected_after_freeze(
    archive: Archive, experiment_id: str, data: SnapshotData
) -> tuple[str, ...]:
    frozen = {m.id for m in data.measurements}
    return tuple(
        sorted(
            m.corrects
            for m in archive.measurements(experiment_id, include_corrected=True)
            if m.corrects in frozen and m.id not in frozen
        )
    )


def _row_counts(files: Mapping[str, bytes]) -> dict[str, int]:
    """Data rows of each table, read back from the CSV so quoted newlines count once."""
    text = {t.file: files[t.file].decode("utf-8") for t in TABLES}
    return {file: len(list(csv.reader(io.StringIO(t, newline="")))) - 1 for file, t in text.items()}


def _counts(files: Mapping[str, bytes]) -> dict[str, int]:
    metadata = json.loads(files[METADATA_FILE])
    values = {p["name"]: p["value"] for p in metadata["additionalProperty"]}
    return {name: int(values[name]) for name in COUNT_NAMES}


def _write(files: Mapping[str, bytes], out: Path) -> None:
    partial = out.parent / f".{out.name}.partial-{secrets.token_hex(4)}"
    try:
        partial.mkdir()
        for name, content in files.items():
            (partial / name).write_bytes(content)
        partial.rename(out)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise


def _opened(stack: ExitStack, path: Path) -> Database:
    db = Database(path)
    stack.callback(db.close)
    return db


def _keep_all(_record: ManualMeasurement) -> bool:
    return True


def _round_protocol(store: WorkflowStore, experiment_id: str) -> tuple[str, int, ResearchProtocol]:
    """Project id, round number and protocol the experiment runs under."""
    project_id = str(_only(store.projects_of_experiment(experiment_id), "project", experiment_id))
    protocol_id, version = _only(
        store.protocol_versions_of(experiment_id), "protocol version", experiment_id
    )  # type: ignore[misc]
    round_id = str(_only(store.round_ids_of_experiment(experiment_id), "round", experiment_id))
    protocol = store.protocol(protocol_id, version)
    if protocol is None:
        raise ExportRefused(f"Protocol {protocol_id} version {version} is not saved.")
    return project_id, store.round_number(round_id), protocol


def assemble_inputs(
    archive: Archive,
    store: WorkflowStore,
    holdouts: HoldoutRegistry | None,
    pseudonym: Pseudonymizer,
    snapshot_id: str,
    *,
    licence: str,
    creator: str,
    url: str | None,
    software_version: str,
    catalog: Catalog | None = None,
) -> ExportInputs:
    """One snapshot's dataset inputs; no registry exports no holdouts, no catalog the packaged."""
    data = read_snapshot(archive, snapshot_id)
    project_id, round_number, protocol = _round_protocol(store, data.snapshot.experiment_id)
    return ExportInputs(
        data=data,
        protocol=protocol,
        round_number=round_number,
        catalog=catalog or packaged_catalog(),
        holdouts=holdouts.holdouts(project_id) if holdouts else (),
        keep=holdouts.development_filter(project_id) if holdouts else _keep_all,
        pseudonym=pseudonym,
        licence=licence,
        creator=creator,
        url=url,
        corrected_after_freeze=_corrected_after_freeze(archive, data.snapshot.experiment_id, data),
        software_version=software_version,
    )


def _inputs(
    data_dir: Path, snapshot_id: str, dbs: Mapping[str, Database], extra: Mapping[str, object]
) -> ExportInputs:
    archive = Archive(dbs["archive"], data_dir / "archive", SystemClock())
    catalog = merged_catalog(packaged_catalog(), read_confirmed_entries(dbs["workflow"])).catalog
    holdouts = HoldoutRegistry(dbs["agents"], SystemClock(), None, catalog)
    key = load_or_create_key(data_dir / "export" / "pseudonym.key")
    return assemble_inputs(
        archive,
        WorkflowStore(dbs["workflow"]),
        holdouts,
        Pseudonymizer(key),
        snapshot_id,
        catalog=catalog,
        **extra,  # type: ignore[arg-type]
    )


def export_dataset(
    data_dir: Path,
    snapshot_id: str,
    out: Path,
    licence: str,
    creator: str,
    url: str | None,
    software_version: str,
) -> ExportSummary:
    _check_out(data_dir, out)
    _check_databases(data_dir)
    _check_schema(data_dir)
    extra = {
        "licence": licence,
        "creator": creator,
        "url": url,
        "software_version": software_version,
    }
    try:
        with ExitStack() as stack:
            dbs = {name: _opened(stack, data_dir / f"{name}.sqlite3") for name in DATABASES}
            files = build_dataset(_inputs(data_dir, snapshot_id, dbs, extra))
    except sqlite3.ProgrammingError:
        raise  # a fault in growbridge, not in the data directory
    except sqlite3.DatabaseError as error:
        raise _refusal(error) from error
    _write(files, out)
    return ExportSummary(out=out, rows=_row_counts(files), counts=_counts(files))
