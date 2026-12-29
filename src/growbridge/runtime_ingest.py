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
from growbridge.archive.source import device_cursor_key
from growbridge.ports import WHOLE_FILE, RawSample

log = logging.getLogger(__name__)

BATCH = 500
BATCHES_PER_TICK = 10
WARN_SECONDS = 60.0  # monotonic; a shorter lock is ordinary and tells nobody
KIND, KEY = "samples_waiting", "archive"
# Earlier versions raised it and stopped archiving when the collection file had been replaced; one
# may still be open. It is closed once per process, when no reading waits any more.
OLD_ALERT = ("source_rewound", "legacy_samples")
MESSAGE = (
    "Another program is holding the archive database, and new readings have not reached the "
    "archive for over a minute. No reading is lost; they are added once it is free."
)


class SampleIngest:
    """The step and what it remembers between ticks."""

    def __init__(self) -> None:
        self.waiting_since: float | None = None  # monotonic; None while the archive takes samples
        self.alert_open: bool | None = None  # None: unknown, as when the last process left one
        self.old_alert_closed = False  # ``OLD_ALERT``, which this program never raises

    def step(self, runtime: Any, cell: Any = None) -> None:
        """Archive what was received since the last tick, up to a limit. A lock on the archive
        ends the step without an error; any other failure is the tick's to report."""
        stored_any, locked, none_waiting = False, False, False
        multi = bool(cell is not None and getattr(runtime, "is_multi_device", False))
        device_id = runtime._device if cell is None else cell.device_id
        source = runtime.source if cell is None else cell.source
        scope = ("device", device_id) if multi else None
        try:
            progress = runtime.archive.progress
            for _ in range(BATCHES_PER_TICK):
                after = (
                    progress.reached(source, device_id=device_id)
                    if multi
                    else progress.reached(source)
                )
                cursor_key = device_cursor_key(device_id) if multi else WHOLE_FILE
                unmatched = 0 if after else progress.lines().get(cursor_key, 0)
                batch = source.read_after(after, BATCH)
                locked = not self._store(runtime, batch, device_id, per_device=multi)
                if locked:
                    break
                stored_any = True
                if unmatched and batch:  # once: the batch has moved the line
                    log.warning(
                        "the collection file does not match the archive's progress (row %d); "
                        "archiving went on from the first row the file has",
                        unmatched,
                    )
                if len(batch) < BATCH:
                    none_waiting = True
                    break
        finally:  # each alert once a step: closing it may wait for the alert database
            if stored_any:
                self._written(runtime, scope)
            if none_waiting and not self.old_alert_closed:
                self.old_alert_closed = runtime.resolve_alert(*OLD_ALERT)
        if locked:
            self._locked(runtime, scope)

    @staticmethod
    def _store(
        runtime: Any, batch: Sequence[RawSample], device_id: str, *, per_device: bool = False
    ) -> bool:
        """False while another program holds the archive's lock. What the batch needs from other
        databases is read by now, so no other lock is taken for that one."""
        try:
            if per_device:
                runtime.archive.ingest(batch, device_id, per_device=True)
            else:
                runtime.archive.ingest(batch, device_id)
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise
            return False
        return True

    def _written(self, runtime: Any, scope: tuple[str, str] | None = None) -> None:
        if self.waiting_since is not None:
            waited = runtime.clock.monotonic() - self.waiting_since
            log.info("the archive database is free again; samples waited %.0f s", waited)
            self.waiting_since = None
        if self.alert_open is not False and runtime.resolve_alert(KIND, KEY, scope):
            self.alert_open = False

    def _locked(self, runtime: Any, scope: tuple[str, str] | None = None) -> None:
        now = runtime.clock.monotonic()
        if self.waiting_since is None:
            log.warning("the archive database is locked; new samples wait to be archived")
            self.waiting_since = now
        if self.alert_open is not True and now - self.waiting_since >= WARN_SECONDS:
            # ``_alert``, since ``alert`` does not tell whether it was stored
            stored = runtime._alert(KIND, KEY, MESSAGE, "warning", scope, code=KIND)
            self.alert_open = True if stored else None
