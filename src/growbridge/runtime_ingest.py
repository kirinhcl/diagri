"""The tick's first step: copy the received samples into the project archive.

The step runs on the event loop beside the protection rules and the pump's switch-off, so it never
waits for the archive's write lock: while another program holds it, the samples stay where they
were received and the next tick tries again. Those rows and the archive's cursor are the only
queue, so a stop or a crash meanwhile loses nothing and stores nothing twice. A lock that lasts
raises a warning. Which device and stage a sample belongs to was stored with its row when it was
received; the step only copies it.
"""

import logging
import sqlite3
from collections.abc import Sequence
from typing import Any

from growbridge.archive.db import is_busy
from growbridge.archive.source import SourceRewound
from growbridge.ports import RawSample
from growbridge.workflow.store import WorkflowStore

log = logging.getLogger(__name__)

BATCH = 500
BATCHES_PER_TICK = 10
WARN_SECONDS = 60.0  # monotonic; a shorter lock is ordinary and tells nobody
KIND, KEY = "samples_waiting", "archive"
MESSAGE = (
    "Another program is holding the archive database, and new readings have not reached the "
    "archive for over a minute. No reading is lost; they are added once it is free."
)


def stage_under_way(stages: WorkflowStore, device_id: str) -> tuple[str | None, str | None]:
    """(experiment, stage) that a reading of the device received at this moment belongs to: from
    the moment a stage's start is stored until its round is delivered or aborted. The bridge asks
    for every reading, and stores the answer with it; no clock takes part."""
    stage = stages.active()
    if stage is None or stage.device_id != device_id:
        return None, None
    return stage.experiment_id, stage.stage_id


class SampleIngest:
    """The step and what it remembers between ticks."""

    def __init__(self) -> None:
        self.waiting_since: float | None = None  # monotonic; None while the archive takes samples
        self.alert_open: bool | None = None  # None: unknown, as when the last process left one

    def step(self, runtime: Any) -> None:
        """Archive what was received since the last tick, up to a limit. A lock on the archive
        ends the step without an error; any other failure is the tick's to report."""
        stored_any, locked = False, False
        try:
            for _ in range(BATCHES_PER_TICK):
                batch = runtime.source.read_after(runtime.archive.cursor(), BATCH)
                stored = self._store(runtime, batch)
                locked = stored is None
                if locked:
                    break
                stored_any = True
                if stored < BATCH:
                    break
        except SourceRewound as error:
            params = {"top_rowid": error.top_rowid, "cursor": error.cursor}
            runtime.alert(
                "source_rewound", "legacy_samples", str(error), code="source_rewound", params=params
            )
        finally:
            if stored_any:  # once a step: closing the alert may wait for the alert database
                self._written(runtime)
        if locked:
            self._locked(runtime)

    @staticmethod
    def _store(runtime: Any, batch: Sequence[RawSample]) -> int | None:
        """New records stored, or None while another program holds the archive's lock. What the
        batch needs from other databases is read by now, so no other lock is taken for that one."""
        try:
            return runtime.archive.ingest(ReadBatch(batch), runtime._device, BATCH)
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise
            return None

    def _written(self, runtime: Any) -> None:
        if self.waiting_since is not None:
            waited = runtime.clock.monotonic() - self.waiting_since
            log.info("the archive database is free again; samples waited %.0f s", waited)
            self.waiting_since = None
        if self.alert_open is not False and runtime.resolve_alert(KIND, KEY):
            self.alert_open = False

    def _locked(self, runtime: Any) -> None:
        now = runtime.clock.monotonic()
        if self.waiting_since is None:
            log.warning("the archive database is locked; new samples wait to be archived")
            self.waiting_since = now
        if self.alert_open is not True and now - self.waiting_since >= WARN_SECONDS:
            # ``_alert``, since ``alert`` does not tell whether it was stored
            stored = runtime._alert(KIND, KEY, MESSAGE, "warning", code=KIND)
            self.alert_open = True if stored else None


class ReadBatch:
    """A ``SampleSource`` of rows that are read already."""

    def __init__(self, rows: Sequence[RawSample]) -> None:
        self.rows = rows

    def read_after(self, cursor: int, limit: int) -> Sequence[RawSample]:
        return self.rows
