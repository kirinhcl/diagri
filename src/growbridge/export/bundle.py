"""The files of one round's export, as (path in the zip, bytes or a file on disk).

Only a refusal of the whole round raises: no frozen snapshot, an invalidated or changed one, or
held-out outcomes in the data. Anything else that is missing is left out and named in the
round's README.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from growbridge.archive.models import Snapshot
from growbridge.archive.store import Archive
from growbridge.dataset.build import croissant_problems, dataset_tables
from growbridge.dataset.command import assemble_inputs
from growbridge.dataset.croissant import croissant
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.dataset.source import ExportRefused
from growbridge.export.readiness import check_exportable, round_snapshots
from growbridge.export.readme import RoundInfo, missing_text, purpose, round_readme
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


@dataclass
class RoundEntries:
    entries: list[Entry]
    withheld: int


@dataclass
class _Parts:
    """What one round's export collects before its README is written."""

    entries: list[Entry] = field(default_factory=list)
    files: list[tuple[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    withheld: int = 0


def project_name(src: ExportSources, project_id: str) -> str:
    detail = project_detail(src.workflow.store, project_id)
    return "" if detail is None else str(detail["name"])


def round_name(src: ExportSources, round_id: str, lang: str) -> str:
    rnd = src.workflow.store.round(round_id)
    n = src.workflow.store.round_number(round_id)
    return ROUND_NAME[lang].format(n=n, protocol_id=rnd.protocol_id)


def _folder(stage: int, snap: Snapshot) -> str:
    return f"stage-{stage}-{snap.id.removeprefix('snap_')[:8]}"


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
    parts.entries += [("report/report.json", data), ("report/report.md", text.encode("utf-8"))]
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
    parts.entries.append((f"data/{folder}/croissant.json", text.encode("utf-8")))


def _data(src: ExportSources, stage: int, snap: Snapshot, info: dict, parts: _Parts) -> None:
    """The tables of one snapshot, their spreadsheet copies and croissant.json."""
    folder, lang = _folder(stage, snap), info["lang"]
    try:
        inputs = assemble_inputs(
            src.archive,
            src.workflow.store,
            src.holdout,
            src.pseudonym,
            snap.id,
            licence=LICENCE,
            creator=info["project_name"],
            url=None,
            software_version=src.software_version,
            catalog=src.workflow.catalog,
        )
        built = dataset_tables(inputs)
    except ExportRefused as refused:
        parts.missing.append(missing_text("dataset_refused", lang, detail=str(refused)))
        return
    parts.withheld += built.counts["withheld_at_export"]
    for name, data in built.tables.items():
        parts.entries.append((f"data/{folder}/{name}", data))
        parts.entries.append((f"spreadsheet/{folder}/{name}", spreadsheet_copy(name, data)))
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
    parts.entries.append((f"{base}/run.json", json.dumps(meta, indent=2).encode("utf-8")))
    script = src.runner.script_bytes(record.script_sha256) if src.runner else None
    if script is not None:
        parts.entries.append((f"{base}/script.py", script))
    printed = [record.folder / name for name in ("stdout.txt", "stderr.txt")]
    if all(p.is_file() for p in printed):
        parts.entries += [(f"{base}/{p.name}", p) for p in printed]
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
    parts.entries += [(f"{base}/outputs/{p.relative_to(root).as_posix()}", p) for p in outputs]


def _analysis(src: ExportSources, snaps: list[Snapshot], lang: str, parts: _Parts) -> None:
    records = [r for s in snaps for r in (src.runner.run_records(s.id) if src.runner else ())]
    if not records:
        parts.missing.append(missing_text("no_analysis_run", lang))
        return
    for record in records:
        _run_files(src, record, lang, parts)
        parts.files.append((f"analysis/{record.id}/", purpose("run", lang)))


def _cited(src: ExportSources, report: dict | None, own: set[str], lang: str) -> list:
    """Snapshots the report names that this round did not freeze, with their round."""
    chain = (report or {}).get("evidence_chain") or []
    ids = {
        str(e).split()[0].removeprefix("snapshot:") for e in chain if str(e).startswith("snapshot:")
    }
    cited = []
    for snapshot_id in sorted(ids - own):
        snap = src.archive.snapshot(snapshot_id)
        rounds = src.workflow.store.round_ids_of_experiment(snap.experiment_id) if snap else ()
        name = round_name(src, rounds[0], lang) if rounds else "?"
        cited.append((snapshot_id, name))
    return cited


def _protocol(src: ExportSources, round_id: str, lang: str, parts: _Parts) -> None:
    rnd = src.workflow.store.round(round_id)
    protocol = src.workflow.store.protocol(rnd.protocol_id, rnd.protocol_version)
    if protocol is not None:
        parts.entries.append(("protocol.json", protocol.model_dump_json(indent=2).encode("utf-8")))
        parts.files.append(("protocol.json", purpose("protocol", lang)))


def _collect(src: ExportSources, round_id: str, lang: str) -> tuple[_Parts, RoundInfo]:
    check_exportable(src.workflow.store, src.archive, round_id)
    rnd = src.workflow.store.round(round_id)
    found = round_snapshots(src.workflow.store, src.archive, round_id)
    info = {"lang": lang, "project_name": project_name(src, rnd.project_id)}
    parts = _Parts(files=[("README.md", purpose("readme", lang))])
    report = _report(src, round_id, lang, parts)
    _protocol(src, round_id, lang, parts)
    for stage, snap in found.included:
        _data(src, stage, snap, info, parts)
    _analysis(src, [s for _, s in found.included], lang, parts)
    for snapshot_id, reason in found.skipped:
        why = missing_text(reason, lang)
        parts.missing.append(
            missing_text("snapshot_skipped", lang, snapshot_id=snapshot_id, reason=why)
        )
    own = {s.id for _, s in found.included}
    readme = RoundInfo(
        project_name=info["project_name"],
        round_name=round_name(src, round_id, lang),
        round_state=rnd.state.value,
        snapshots=[(n, s.id, s.coverage) for n, s in found.included],
        label=None if report is None else report.get("label"),
        files=parts.files,
        missing=parts.missing,
        cited_elsewhere=_cited(src, report, own, lang),
    )
    return parts, readme


def round_entries(src: ExportSources, round_id: str, lang: str, prefix: str = "") -> RoundEntries:
    parts, info = _collect(src, round_id, lang)
    if parts.withheld > 0:
        raise denials.export_holdout_conflict(round_id)
    readme = ("README.md", round_readme(info, lang).encode("utf-8"))
    entries = [(prefix + path, data) for path, data in [readme, *parts.entries]]
    return RoundEntries(entries=entries, withheld=parts.withheld)
