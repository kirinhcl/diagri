"""What the memory reads from (design 2026-11-17): the stores a model's history is computed from."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from growbridge.research.notes import TEXT_LANGUAGE


@dataclass(frozen=True)
class MemorySources:
    workflow: Any  # WorkflowService (only ``.store`` is read)
    archive: Any  # Archive
    book: Any  # AlertBook or None
    notes: Any  # DeviceNotes or None
    holdout: Any  # HoldoutRegistry or None
    clock: Any
    timezone: str
    device_id: str | None
    multi_user: bool
    # the language names are written in (a protocol's); a model task's own replaces it
    language: str = TEXT_LANGUAGE
    # Optional multi-chamber list owned by the project's owner; empty falls back to ``device_id``.
    device_ids: tuple[str, ...] = ()

    def all_device_ids(self) -> tuple[str, ...]:
        """All device IDs this memory context covers (preserving single-device default)."""
        if self.device_ids:
            return tuple(dict.fromkeys(d for d in self.device_ids if d))
        return (self.device_id,) if self.device_id is not None else ()
