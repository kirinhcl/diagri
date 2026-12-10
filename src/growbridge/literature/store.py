"""Content-addressed store for fetched source documents (keyed by sha256)."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

SOURCES_DIR = "sources"
_SHA256 = re.compile(r"[0-9a-f]{64}")


class SourceMissing(LookupError):
    def __init__(self, sha256: str) -> None:
        super().__init__(f"source {sha256} is not in the store")
        self.sha256 = sha256


def _checked(sha256: str) -> str:
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise ValueError("a source id is 64 lowercase hexadecimal characters")
    return sha256


class SourceStore:
    def __init__(self, root: Path, *, writable: bool = True) -> None:
        self._root = Path(root)
        self._writable = writable

    def path(self, sha256: str) -> Path:
        return self._root / _checked(sha256)

    def has(self, sha256: str) -> bool:
        return self.path(sha256).is_file()

    def get(self, sha256: str) -> bytes:
        try:
            return self.path(sha256).read_bytes()
        except FileNotFoundError:
            raise SourceMissing(sha256) from None

    def put(self, data: bytes) -> str:
        sha256 = hashlib.sha256(data).hexdigest()
        target = self.path(sha256)
        if target.is_file():
            return sha256
        if not self._writable:
            raise PermissionError("this source store is read-only")
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self._root, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return sha256
