"""Zips of a round or a whole project, written to a spooled temporary file.

The zip is complete and closed before it is handed back; any failure closes the file and
raises, so a caller never sends half a zip.
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import IO

from growbridge.export.bundle import (
    Entry,
    ExportSources,
    project_name,
    round_entries,
    round_name,
)
from growbridge.export.readme import ProjectInfo, missing_text, project_readme
from growbridge.ports import Denied
from growbridge.workflow import denials
from growbridge.workflow.listing import project_detail

__all__ = ["ExportService", "ExportSources", "ZipResult", "slug"]

SPOOL_BYTES = 32 * 1024 * 1024
SLUG_CHARS = 40


@dataclass
class ZipResult:
    filename: str
    file: IO[bytes]  # rewound to 0; the caller closes it
    size: int


def slug(name: str, ident: str) -> str:
    """ASCII for a file name: the name lowercased, other characters as ``-``; else the id."""
    text = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:SLUG_CHARS].strip("-")
    return text or ident.rsplit("_", 1)[-1][:8]


class _Writer:
    """A zip in a spooled file that refuses to grow past ``max_bytes``."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.file = SpooledTemporaryFile(max_size=SPOOL_BYTES)  # noqa: SIM115 - handed back
        self.zip = zipfile.ZipFile(self.file, "w", zipfile.ZIP_DEFLATED)

    def add(self, entries: list[Entry]) -> None:
        for path, data in entries:
            if isinstance(data, Path):
                self.zip.write(data, path)
            else:
                self.zip.writestr(path, data)
            if self.file.tell() > self.max_bytes:
                raise denials.export_too_large(self.max_bytes)

    def finish(self, filename: str) -> ZipResult:
        self.zip.close()
        size = self.file.tell()
        if size > self.max_bytes:
            raise denials.export_too_large(self.max_bytes)
        self.file.seek(0)
        return ZipResult(filename=filename, file=self.file, size=size)

    def discard(self) -> None:
        try:
            self.zip.close()
        except Exception:  # noqa: BLE001 - the original failure is the one that matters
            pass
        self.file.close()


class ExportService:
    def __init__(self, sources: ExportSources, max_bytes: int):
        self.sources = sources
        self.max_bytes = max_bytes

    def _write(self, filename: str, fill) -> ZipResult:
        writer = _Writer(self.max_bytes)
        try:
            fill(writer)
            return writer.finish(filename)
        except BaseException:
            writer.discard()
            raise

    def round_zip(self, round_id: str, lang: str) -> ZipResult:
        store = self.sources.workflow.store
        rnd = store.round(round_id)
        name = slug(project_name(self.sources, rnd.project_id), rnd.project_id)
        filename = f"diagri-{name}-round-{store.round_number(round_id)}.zip"
        entries = round_entries(self.sources, round_id, lang).entries
        return self._write(filename, lambda writer: writer.add(entries))

    def project_zip(self, project_id: str, lang: str, actor_id: str) -> ZipResult:
        detail = project_detail(self.sources.workflow.store, project_id)
        if detail is None:
            raise denials.unknown("project", project_id)
        filename = f"diagri-{slug(detail['name'], project_id)}.zip"
        return self._write(filename, lambda w: self._fill_project(w, detail, lang, actor_id))

    def _fill_project(self, writer: _Writer, detail: dict, lang: str, actor_id: str) -> None:
        rounds = sorted(detail["rounds"], key=lambda r: r["created_at"])
        folders = _folders(rounds)
        info = ProjectInfo(
            project_name=detail["name"],
            exported_at=self.sources.workflow.clock.now(),
            exported_by=self.sources.pseudonym(actor_id) or "",
            rounds=[],
            skipped=[],
        )
        for row, folder in zip(rounds, folders, strict=True):
            self._add_round(writer, row["round_id"], folder, lang, info)
        if not info.rounds:
            raise denials.export_project_not_ready(detail["project_id"])
        writer.add([("README.md", project_readme(info, lang).encode("utf-8"))])

    def _add_round(
        self, writer: _Writer, round_id: str, folder: str, lang: str, info: ProjectInfo
    ) -> None:
        name = round_name(self.sources, round_id, lang)
        try:
            entries = round_entries(self.sources, round_id, lang, prefix=f"{folder}/").entries
        except Denied as refused:
            reason = refused.reason or ""
            known = missing_text(reason, lang) if reason in _ROUND_REASONS else str(refused)
            info.skipped.append((name, known))
            return
        writer.add(entries)
        rnd = self.sources.workflow.store.round(round_id)
        label = _label(entries, folder)
        info.rounds.append((folder, name, rnd.state.value, label))


_ROUND_REASONS = frozenset(
    {
        "export_not_ready",
        "snapshot_invalidated",
        "snapshot_fails_verification",
        "export_holdout_conflict",
    }
)


def _label(entries: list[Entry], folder: str) -> str:
    for path, data in entries:
        if path == f"{folder}/report/report.json" and isinstance(data, bytes):
            return str(json.loads(data).get("label") or "")
    return ""


def _folders(rounds: list[dict]) -> list[str]:
    """``round-<n>``; when two protocols share a number, the protocol id is added."""
    numbers = [r["round_number"] for r in rounds]
    return [
        f"round-{n}"
        if numbers.count(n) == 1
        else f"round-{n}-{slug(r['protocol_id'], r['protocol_id'])}"
        for n, r in zip(numbers, rounds, strict=True)
    ]
