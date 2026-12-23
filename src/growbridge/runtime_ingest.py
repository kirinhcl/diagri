"""The tick's first step: copy the received samples into the project archive.

The step runs on the event loop beside the protection rules and the pump's switch-off, so it never
waits for the archive's write lock: while another program holds it, the samples stay where they
were received and the next tick tries again. Those rows and the archive's cursor are the only
queue, so a stop or a crash meanwhile loses nothing and stores nothing twice. A lock that lasts
raises a warning.
"""

import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from growbridge.archive.db import is_busy
from growbridge.archive.source import SourceRewound
from growbridge.workflow.store import FINISHED_STATES

log = logging.getLogger(__name__)

BATCH = 500
BATCHES_PER_TICK = 10
WARN_SECONDS = 60.0  # monotonic; a shorter lock is ordinary and tells nobody
KIND, KEY = "samples_waiting", "archive"
MESSAGE = (
    "Another program is holding the archive database, and new readings have not reached the "
    "archive for over a minute. No reading is lost; they are added once it is free."
)

Context = Callable[[float], tuple[str | None, str | None]]


class SampleIngest:
    """The step and what it remembers between ticks."""

    def __init__(self) -> None:
        self.waiting_since: float | None = None  # monotonic; None while the archive takes samples
        self.alert_open: bool | None = None  # None: unknown, as when the last process left one

    def step(self, runtime: Any) -> None:
        """Archive what was received since the last tick, up to a limit. A lock ends the step
        without an error; any other failure is the tick's to report."""
        context = stage_context(runtime.workflow)
        try:
            for _ in range(BATCHES_PER_TICK):
                stored = runtime.archive.ingest(runtime.source, runtime._device, context, BATCH)
                self._written(runtime)
                if stored < BATCH:
                    return
        except SourceRewound as error:
            params = {"top_rowid": error.top_rowid, "cursor": error.cursor}
            runtime.alert(
                "source_rewound", "legacy_samples", str(error), code="source_rewound", params=params
            )
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise
            self._locked(runtime)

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


def stage_context(workflow: Any) -> Context:
    """Which (experiment, stage) a sample belongs to, by the moment it was received: the active
    stage once that had started, otherwise the stage that ran at that moment and has ended since."""
    active = workflow.active_stage()

    def context(received_at: float) -> tuple[str | None, str | None]:
        if active is not None and active.started_at is not None:
            if received_at >= active.started_at:
                return active.experiment_id, active.stage_id
        past = workflow.store.last_started_before(received_at)
        if past is None or past.state not in FINISHED_STATES or received_at > past.state_at:
            return None, None
        return past.experiment_id, past.stage_id

    return context
