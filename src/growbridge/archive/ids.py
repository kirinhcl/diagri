"""Stable identifiers and content digests for archive records."""

import hashlib
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

CHUNK_BYTES = 1 << 20


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def canonical_json(obj: Any) -> str:
    """One JSON text per value: sorted keys, no padding, unicode kept readable."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def json_lines(text: str) -> list[str]:
    """The lines of JSON-lines text, ended by a newline only. ``str.splitlines`` also splits at
    U+2028, U+2029 and U+0085, which JSON text may hold unescaped, and would cut a record."""
    lines = text.split("\n")
    return lines if lines[-1] else lines[:-1]


def iter_json_lines(path: Path | str) -> Iterator[str]:
    """``json_lines`` of a file too long to hold in memory, one line at a time.

    The buffer is large on purpose: with small reads in a thread the event loop is held up for
    longer (measured), probably because each read gives up the interpreter lock and takes it
    back."""
    with open(path, "rb", buffering=CHUNK_BYTES) as handle:
        for line in handle:  # a binary file is split at b"\n" only
            yield line.removesuffix(b"\n").decode("utf-8")


def content_digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode()).hexdigest()


def file_digest(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()
