"""The files of one round's export, as (path in the zip, bytes or a file on disk).

Only a refusal of the whole round raises: no frozen snapshot, an invalidated or changed one, or
held-out outcomes in the data. Anything else that is missing is left out and named in the
round's README.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from growbridge.archive.models import Snapshot
from growbridge.archive.store import Archive
from growbridge.dataset.build import croissant_problems, dataset_tables
from growbridge.dataset.command import assemble_inputs
from growbridge.dataset.croissant import croissant
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.dataset.source import ExportRefused
from growbridge.export.readiness import StageLabel, check_exportable, round_snapshots
from growbridge.export.readme import RoundInfo, missing_text, purpose, round_readme, stage_text
from growbridge.export.report_md import report_markdown
from growbridge.export.spreadsheet import spreadsheet_copy
from growbridge.ports import Denied
from growbridge.research.analysis import ConfirmatoryRunner, RunRecord
from growbridge.research.holdout import HoldoutRegistry
from growbridge.workbench.rounds import _report_artifact, _report_path
from growbridge.workflow import denials
from growbridge.workflow.listing import project_detail
from growbridge.workflow.service import WorkflowService

LICENCE = "Not released: internal export from DiAGRI"
ROUND_NAME = {"en": "Round {n} of {protocol_id}", "zh": "{protocol_id} 第 {n} 轮"}
TABLES_PREFIX = "tables-"  # of the temporary folder that holds one snapshot's tables
Entry = tuple[str, "bytes | Path"]


@dataclass(frozen=True)
class ExportSources:
    workflow: WorkflowService
    archive: Archive
    runner: ConfirmatoryRunner | None
    holdout: HoldoutRegistry | None
    pseudonym: Pseudonymizer
    software_version: str
    max_run_output_bytes: int


Sink = Callable[[list[Entry]], None]


@dataclass
class _Parts:
    """One round being written: entries go to ``add`` at once; the README notes are kept."""

    add: Sink
    prefix: str = ""
    tmp_dir: Path | None = None  # where tables wait for the zip; None: the system default
    files: list[tuple[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def put(self, entries: list[Entry]) -> None:
        self.add([(self.prefix + path, data) for path, data in entries])


def project_name(src: ExportSources, project_id: str) -> str:
    detail = project_detail(src.workflow.store, project_id)
    return "" if detail is None else str(detail["name"])


def round_name(src: ExportSources, round_id: str, lang: str) -> str:
    rnd = src.workflow.store.round(round_id)
    n = src.workflow.store.round_number(round_id)
    return ROUND_NAME[lang].format(n=n, protocol_id=rnd.protocol_id)


def _folder(stage: StageLabel, snap: Snapshot) -> str:
    """Named by the protocol's stage when it is recorded, else by the run sheet's number."""
    short = snap.id.removeprefix("snap_")[:8]
    if stage.stage_index is not None:
        return f"stage-{stage.stage_index}-{short}"
    return f"run-sheet-{stage.sheet_number or 'unknown'}-{short}"


def _report(src: ExportSources, round_id: str, lang: str, parts: _Parts) -> dict | None:
    """report.json as archived and report.md; None (and a note) when there is none to trust."""
    rnd = src.workflow.store.round(round_id)
    try:
        artifact = _report_artifact(src.archive, round_id, rnd.report_artifact_id)
    except Denied:
        parts.missing.append(missing_text("report_unpublished", lang))
        return None
    try:
        data = _report_path(src.archive, round_id, artifact).read_bytes()
        body = json.loads(data)
    except (Denied, OSError, ValueError):
        parts.missing.append(missing_text("report_unreadable", lang))
        return None
    text = report_markdown(
        body,
        label=artifact.label,
        sha256=artifact.sha256,
        round_name=round_name(src, round_id, lang),
        lang=lang,
    )
    parts.put([("report/report.json", data), ("report/report.md", text.encode("utf-8"))])
    parts.files += [("report/report.md", purpose("report_md", lang))]
    parts.files += [("report/report.json", purpose("report_json", lang))]
    return body


def _croissant(inputs, built, folder: str, lang: str, parts: _Parts) -> None:
    problems = croissant_problems(inputs)
    if problems:
        parts.missing.append(missing_text("croissant_skipped", lang, detail="; ".join(problems)))
        return
    metadata = croissant(built.tables, inputs, built.counts)
    text = json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    parts.put([(f"data/{folder}/croissant.json", text.encode("utf-8"))])


def _inputs(src: ExportSources, snap: Snapshot, creator: str):
    return assemble_inputs(
        src.archive,
        src.workflow.store,
        src.holdout,
        src.pseudonym,
        snap.id,
        licence=LICENCE,
        creator=creator,
        url=None,
        software_version=src.software_version,
        catalog=src.workflow.catalog,
    )


def _withheld(inputs) -> int:
    """Measurements the holdout filter keeps out now, counted as ``measurement_rows`` does."""
    records = inputs.data.measurements
    corrected = {m.corrects for m in records if m.corrects is not None}
    return sum(1 for m in records if m.id not in corrected and not inputs.keep(m))


def _check_holdouts(src: ExportSources, snaps: list[Snapshot], round_id: str) -> None:
    """Before anything is written: a round whose data holds held-out outcomes is refused."""
    for snap in snaps:
        try:
            withheld = _withheld(_inputs(src, snap, ""))
        except ExportRefused:
            continue  # its tables cannot be built either; the README will say so
        if withheld > 0:
            raise denials.export_holdout_conflict(round_id)


def _data(src: ExportSources, stage: StageLabel, snap: Snapshot, info: dict, parts: _Parts) -> None:
    """The tables of one snapshot, their spreadsheet copies and croissant.json. Only this
    snapshot's tables are on disk meanwhile; they are never held in memory."""
    folder, lang = _folder(stage, snap), info["lang"]
    with TemporaryDirectory(prefix=TABLES_PREFIX, dir=parts.tmp_dir) as made:
        try:
            inputs = _inputs(src, snap, info["project_name"])
            built = dataset_tables(inputs, Path(made))
        except ExportRefused as refused:
            parts.missing.append(missing_text("dataset_refused", lang, detail=str(refused)))
            return
        if built.counts["withheld_at_export"] > 0:  # checked before writing; never reached
            raise denials.export_holdout_conflict(info["round_id"])
        sheet = Path(made) / "spreadsheet"
        for name, path in built.tables.items():
            spreadsheet_copy(name, path, sheet)
            parts.put([(f"data/{folder}/{name}", path), (f"spreadsheet/{folder}/{name}", sheet)])
        _croissant(inputs, built, folder, lang, parts)
    parts.files += [(f"data/{folder}/", purpose("data", lang))]
    parts.files += [(f"spreadsheet/{folder}/", purpose("spreadsheet", lang))]


def _outputs(folder: Path) -> list[Path]:
    """Regular files under ``out/``, never through a link that leads elsewhere."""
    root = folder / "out"
    if not root.is_dir() or root.is_symlink():
        return []
    found = [p for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()]
    return [p for p in found if p.resolve().is_relative_to(root.resolve())]


def _run_files(src: ExportSources, record: RunRecord, lang: str, parts: _Parts) -> None:
    base = f"analysis/{record.id}"
    meta = record.model_dump(mode="json", exclude={"folder"})
    parts.put([(f"{base}/run.json", json.dumps(meta, indent=2).encode("utf-8"))])
    script = src.runner.script_bytes(record.script_sha256) if src.runner else None
    if script is not None:
        parts.put([(f"{base}/script.py", script)])
    printed = [record.folder / name for name in ("stdout.txt", "stderr.txt")]
    if all(p.is_file() for p in printed):
        parts.put([(f"{base}/{p.name}", p) for p in printed])
    else:
        parts.missing.append(missing_text("output_not_saved", lang, run_id=record.id))
    outputs = _outputs(record.folder)
    if sum(p.stat().st_size for p in outputs) > src.max_run_output_bytes:
        limit_mb = src.max_run_output_bytes // 1_000_000
        parts.missing.append(
            missing_text("outputs_over_limit", lang, run_id=record.id, limit_mb=limit_mb)
        )
        return
    root = record.folder / "out"
    parts.put([(f"{base}/outputs/{p.relative_to(root).as_posix()}", p) for p in outputs])


def _analysis(src: ExportSources, snaps: list[Snapshot], lang: str, parts: _Parts) -> None:
    records = [r for s in snaps for r in (src.runner.run_records(s.id) if src.runner else ())]
    if not records:
        parts.missing.append(missing_text("no_analysis_run", lang))
        return
    for record in records:
        _run_files(src, record, lang, parts)
        parts.files.append((f"analysis/{record.id}/", purpose("run", lang)))


def _cited(src: ExportSources, report: dict | None, own: set[str], info: dict) -> list:
    """Snapshots of this project the report names that this round did not freeze, with their
    round. The chain is partly the model's own text: an id from anywhere else is never looked
    up further or named."""
    chain = (report or {}).get("evidence_chain") or []
    ids = {
        str(e).split()[0].removeprefix("snapshot:") for e in chain if str(e).startswith("snapshot:")
    }
    store, cited = src.workflow.store, []
    for snapshot_id in sorted(ids - own):
        snap = src.archive.snapshot(snapshot_id)
        if snap is None or info["project_id"] not in store.projects_of_experiment(
            snap.experiment_id
        ):
            continue
        rounds = store.round_ids_of_experiment(snap.experiment_id)
        if rounds:
            cited.append((snapshot_id, round_name(src, rounds[0], info["lang"])))
    return cited


def _protocol(src: ExportSources, round_id: str, lang: str, parts: _Parts) -> None:
    rnd = src.workflow.store.round(round_id)
    protocol = src.workflow.store.protocol(rnd.protocol_id, rnd.protocol_version)
    if protocol is not None:
        parts.put([("protocol.json", protocol.model_dump_json(indent=2).encode("utf-8"))])
        parts.files.append(("protocol.json", purpose("protocol", lang)))


def _skipped_notes(found, lang: str) -> list[str]:
    names = [stage_text(label, lang) for label in found.unfrozen]
    notes = [missing_text("stage_not_frozen", lang, stage=name) for name in names]
    for snapshot_id, reason in found.skipped:
        why = missing_text(reason, lang)
        notes.append(missing_text("snapshot_skipped", lang, snapshot_id=snapshot_id, reason=why))
    return notes


def _readme(src: ExportSources, round_id: str, info: dict, found, report, parts) -> RoundInfo:
    own = {s.id for _, s in found.included}
    return RoundInfo(
        project_name=info["project_name"],
        round_name=round_name(src, round_id, info["lang"]),
        round_state=src.workflow.store.round(round_id).state.value,
        snapshots=[(stage_text(n, info["lang"]), s.id, s.coverage) for n, s in found.included],
        label=None if report is None else report.get("label"),
        files=parts.files,
        missing=[*parts.missing, *_skipped_notes(found, info["lang"])],
        cited_elsewhere=_cited(src, report, own, info),
    )


def write_round(
    src: ExportSources,
    round_id: str,
    lang: str,
    add: Sink,
    prefix: str = "",
    tmp_dir: Path | None = None,
) -> str | None:
    """Write one round's files through ``add``, the README last; the report's label.
    ``add`` takes in each file at once: a file in ``tmp_dir`` is gone afterwards.

    Every refusal of the whole round comes before the first file is written."""
    check_exportable(src.workflow.store, src.archive, round_id)
    found = round_snapshots(src.workflow.store, src.archive, round_id)
    snaps = [s for _, s in found.included]
    _check_holdouts(src, snaps, round_id)
    project_id = src.workflow.store.round(round_id).project_id
    info = {"lang": lang, "round_id": round_id, "project_id": project_id}
    info["project_name"] = project_name(src, project_id)
    files = [("README.md", purpose("readme", lang))]
    parts = _Parts(add=add, prefix=prefix, tmp_dir=tmp_dir, files=files)
    report = _report(src, round_id, lang, parts)
    _protocol(src, round_id, lang, parts)
    for stage, snap in found.included:
        _data(src, stage, snap, info, parts)
    _analysis(src, snaps, lang, parts)
    readme = _readme(src, round_id, info, found, report, parts)
    parts.put([("README.md", round_readme(readme, lang).encode("utf-8"))])
    return readme.label
