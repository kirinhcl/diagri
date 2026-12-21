"""Fold confirmed local catalog entries into the packaged catalog.toml and its lock file."""

import contextlib
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from growbridge.vocab.catalog import Catalog, CatalogError, Variable, load_catalog
from growbridge.vocab.merge import CatalogConflict

VERSION_LINE = re.compile(r"^version = \d+[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class FoldResult:
    toml_text: str
    lock: dict[str, Any]
    folded: tuple[str, ...]
    skipped: tuple[CatalogConflict, ...]


def lock_problems(catalog: Catalog, lock: Mapping[str, Any]) -> tuple[str, ...]:
    """The lock rules: the version's digest is locked and unique, every entry's defining digest
    matches, and no locked entry was removed."""
    found: list[str] = []
    versions, entries = lock.get("versions", {}), lock.get("entries", {})
    if versions.get(str(catalog.version)) != catalog.digest:
        found.append(f"version {catalog.version} is not locked with digest {catalog.digest}")
    if len(set(versions.values())) != len(versions):
        found.append("two catalog versions share one digest")
    for variable in catalog.variables:
        if entries.get(variable.id) != variable.defining_digest():
            found.append(f"{variable.id}: its defining fields do not match the lock")
    for removed in sorted(set(entries) - {v.id for v in catalog.variables}):
        found.append(f"{removed}: a locked entry was removed")
    return tuple(found)


def lock_text(lock: Mapping[str, Any]) -> str:
    """The lock file as committed: two-space indent, trailing newline."""
    return json.dumps(lock, indent=2, ensure_ascii=False) + "\n"


def _temporary(path: Path, data: bytes) -> Path:
    """Write data to a new file beside path, flushed to disk, with path's permissions."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(temp, stat.S_IMODE(path.stat().st_mode))
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


def _put(path: Path, data: bytes) -> None:
    temp = _temporary(path, data)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _restore(replaced: Sequence[Path], kept: Sequence[Path], originals, error) -> None:
    """Put the already replaced files back; if that fails, raise an OSError that names which
    files were replaced and which were not, chained from the error that stopped the write."""
    for path in replaced:
        try:
            _put(path, originals[path])
        except OSError as restore_error:
            done = ", ".join(p.name for p in replaced)
            left = ", ".join(p.name for p in kept)
            raise OSError(
                f"{done} was replaced and {left} was not, so the two are out of step "
                f"(putting {path.name} back failed: {restore_error}; the write failed: {error})"
            ) from error


def write_folded(toml_path: Path, lock_path: Path, result: FoldResult) -> None:
    """Write the folded catalog and its lock, both or neither. Both go to temporary files in
    their own directories first and replace the originals only when both are written; if the
    second replace fails or is interrupted, the first file is put back. Raises OSError after
    cleaning up; if putting the first file back fails too, the OSError says the two files are
    out of step."""
    wanted = (
        (toml_path, result.toml_text.encode("utf-8")),
        (lock_path, lock_text(result.lock).encode("utf-8")),
    )
    originals = {path: path.read_bytes() for path, _ in wanted}
    temps: list[tuple[Path, Path]] = []
    try:
        for path, data in wanted:
            temps.append((_temporary(path, data), path))
        replaced: list[Path] = []
        try:
            for temp, path in temps:
                os.replace(temp, path)
                replaced.append(path)
        except BaseException as error:
            kept = [path for _, path in temps if path not in replaced]
            _restore(replaced, kept, originals, error)
            raise
    finally:
        for temp, _ in temps:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)


def _string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _block(variable: Variable) -> str:
    lines = [
        "[[variable]]",
        f"id = {_string(variable.id)}",
        f"kind = {_string(variable.kind)}",
        f"label_en = {_string(variable.label_en)}",
        f"label_zh = {_string(variable.label_zh)}",
        f"quantity = {_string(variable.quantity)}",
        f"unit = {_string(variable.unit)}",
        f"method = {_string(variable.method)}",
    ]
    if variable.min is not None:
        lines.append(f"min = {json.dumps(variable.min)}")
    if variable.max is not None:
        lines.append(f"max = {json.dumps(variable.max)}")
    if variable.applies is not None:
        applies = variable.applies
        lines.append(
            f"applies = {{ channel = {_string(applies.channel.value)}, "
            f"measure = {_string(applies.measure)} }}"
        )
    lines.append("refs = [" + ", ".join(_string(ref) for ref in variable.refs) + "]")
    return "\n".join(lines) + "\n"


def _conflict(entry: Variable, existing: Variable | None, clash: str, detail: str):
    return CatalogConflict(
        variable_id=entry.id,
        clash=clash,
        local_digest=entry.defining_digest(),
        packaged_digest=existing.defining_digest() if existing else None,
        detail=detail,
    )


def _sorted_lock(lock: Mapping[str, Any]) -> dict[str, Any]:
    return {**lock, "entries": dict(sorted(lock.get("entries", {}).items()))}


def fold_entries(
    toml_text: str, lock: Mapping[str, Any], entries: Sequence[Variable]
) -> FoldResult:
    """Append entries not yet in the catalog, in order, against the growing catalog. An entry
    identical to one already there is neither folded nor skipped; a clash on id or alias with a
    different definition is skipped. Raises CatalogError if the result breaks a catalog or lock
    rule."""
    catalog = load_catalog(toml_text)
    present = {v.id: v for v in catalog.variables}
    aliases = {a: v for v in catalog.variables for a in v.aliases}
    added: list[Variable] = []
    skipped: list[CatalogConflict] = []
    for entry in entries:
        existing = present.get(entry.id)
        if existing is not None:
            if existing.defining_digest() != entry.defining_digest():
                detail = f"{entry.id} is already in the catalog with another definition"
                skipped.append(_conflict(entry, existing, "id", detail))
            continue
        if entry.id in aliases:
            detail = f"{entry.id} is an alias of {aliases[entry.id].id}"
            skipped.append(_conflict(entry, aliases[entry.id], "alias", detail))
            continue
        present[entry.id] = entry
        added.append(entry)
    if not added:
        return FoldResult(toml_text, dict(lock), (), tuple(skipped))
    version = catalog.version + 1
    body = VERSION_LINE.sub(f"version = {version}", toml_text, count=1)
    body = body.rstrip("\n") + "\n" + "".join("\n" + _block(v) for v in added)
    folded_lock = _sorted_lock(
        {
            **lock,
            "versions": {
                **lock.get("versions", {}),
                str(version): hashlib.sha256(body.encode("utf-8")).hexdigest(),
            },
            "entries": {
                **lock.get("entries", {}),
                **{v.id: v.defining_digest() for v in added},
            },
        }
    )
    result = load_catalog(body)
    problems = lock_problems(result, folded_lock)
    if result.version != version or problems:
        raise CatalogError("the folded catalog breaks the lock: " + "; ".join(problems))
    return FoldResult(body, folded_lock, tuple(v.id for v in added), tuple(skipped))
