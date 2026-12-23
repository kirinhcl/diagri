"""Zips of a round or a whole project, written to a spooled temporary file.

The zip is complete and closed before it is handed back; any failure closes the file and
raises, so a caller never sends half a zip.
"""

from __future__ import annotations

import re
import shutil
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import IO

from growbridge.dataset.pseudonym import Pseudonymizer, load_or_create_key
from growbridge.export.bundle import (
    TABLES_PREFIX,
    Entry,
    ExportSources,
    project_name,
    round_name,
    write_round,
)
from growbridge.export.readme import ProjectInfo, missing_text, project_readme
from growbridge.ports import Denied
from growbridge.workflow import denials
from growbridge.workflow.listing import project_detail

__all__ = ["ExportService", "ExportSources", "LazyPseudonym", "ZipResult", "slug"]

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


class LazyPseudonym:
    """The installation's pseudonym key, read (or made) on the first export rather than when the
    daemon starts, so a broken key file stops only the export."""

    def __init__(self, path: Path):
        self.path = path
        self._inner: Pseudonymizer | None = None
        self._lock = threading.Lock()

    def __call__(self, name: str | None) -> str | None:
        with self._lock:
            if self._inner is None:
                self._inner = Pseudonymizer(load_or_create_key(self.path))
        return self._inner(name)


class _Writer:
    """A zip in a spooled file that refuses to grow past ``max_bytes``."""

    def __init__(self, max_bytes: int, tmp_dir: Path | None):
        self.max_bytes = max_bytes
        if tmp_dir is not None:
            tmp_dir.mkdir(parents=True, exist_ok=True)
        folder = None if tmp_dir is None else str(tmp_dir)
        self.file = SpooledTemporaryFile(max_size=SPOOL_BYTES, dir=folder)  # noqa: SIM115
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
    """Builds one export at a time: a second waits, so the temporary files never double up."""

    def __init__(self, sources: ExportSources, max_bytes: int, tmp_dir: Path | None = None):
        self.sources = sources
        self.max_bytes = max_bytes
        self.tmp_dir = tmp_dir  # where a large zip spills to disk; None: the system default
        self._one_at_a_time = threading.Lock()

    def _remove_leftovers(self) -> None:
        """Tables a process that was killed left behind; no other export runs now."""
        if self.tmp_dir is not None:
            for left in self.tmp_dir.glob(f"{TABLES_PREFIX}*"):
                shutil.rmtree(left, ignore_errors=True)

    def _write(self, filename: str, fill) -> ZipResult:
        with self._one_at_a_time:
            self._remove_leftovers()
            writer = _Writer(self.max_bytes, self.tmp_dir)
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
        return self._write(
            filename,
            lambda w: write_round(self.sources, round_id, lang, w.add, tmp_dir=self.tmp_dir),
        )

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
        try:  # a refusal comes before the round's first file, so nothing of it is left behind
            place = {"prefix": f"{folder}/", "tmp_dir": self.tmp_dir}
            label = write_round(self.sources, round_id, lang, writer.add, **place)
        except Denied as refused:
            if refused.reason not in _ROUND_REASONS:
                raise  # the zip itself failed (too large): the whole export is refused
            info.skipped.append((name, missing_text(refused.reason, lang)))
            return
        rnd = self.sources.workflow.store.round(round_id)
        info.rounds.append((folder, name, rnd.state.value, label or ""))


_ROUND_REASONS = frozenset(
    {
        "export_not_ready",
        "snapshot_invalidated",
        "snapshot_fails_verification",
        "export_holdout_conflict",
    }
)


def _folders(rounds: list[dict]) -> list[str]:
    """``round-<n>``; when two protocols share a number, the protocol id is added."""
    numbers = [r["round_number"] for r in rounds]
    return [
        f"round-{n}"
        if numbers.count(n) == 1
        else f"round-{n}-{slug(r['protocol_id'], r['protocol_id'])}"
        for n, r in zip(numbers, rounds, strict=True)
    ]
