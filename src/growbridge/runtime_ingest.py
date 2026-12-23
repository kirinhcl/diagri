"""The tick's first step: copy the received samples into the project archive.

The step runs on the event loop beside the protection rules and the pump's switch-off, so it never
waits for the archive's write lock: while another program holds it, the samples stay where they
were received and the next tick tries again. Those rows and the archive's cursor are the only
queue, so a stop or a crash meanwhile loses nothing and stores nothing twice. A lock that lasts
raises a warning.
"""

import logging
import sqlite3
from collections.abc import Sequence
from itertools import pairwise
from math import inf
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import is_busy
from growbridge.archive.source import SourceRewound
from growbridge.ports import RawSample
from growbridge.workflow.store import FINISHED_STATES

log = logging.getLogger(__name__)

BATCH = 500
BATCHES_PER_TICK = 10
WARN_SECONDS = 60.0  # monotonic; a shorter lock is ordinary and tells nobody
CLOCK_DRIFT_SECONDS = 0.05  # between two ticks; a wall clock further behind was set back
KIND, KEY = "samples_waiting", "archive"
MESSAGE = (
    "Another program is holding the archive database, and new readings have not reached the "
    "archive for over a minute. No reading is lost; they are added once it is free."
)

Owner = tuple[str | None, str | None]  # (experiment, stage)
NOBODY: Owner = (None, None)


class SampleIngest:
    """The step and what it remembers between ticks."""

    def __init__(self) -> None:
        self.waiting_since: float | None = None  # monotonic; None while the archive takes samples
        self.alert_open: bool | None = None  # None: unknown, as when the last process left one
        self.clock_seen: tuple[float, float] | None = None  # (now, monotonic) at the last step
        self.went_back_from = -inf  # the latest date the clock showed before it was set back

    def _watch_clock(self, clock: Clock) -> None:
        now, mono = clock.now(), clock.monotonic()
        if self.clock_seen is not None:
            expected = self.clock_seen[0] + mono - self.clock_seen[1]
            if now < expected - CLOCK_DRIFT_SECONDS:
                self.went_back_from = max(self.went_back_from, expected)
        self.clock_seen = (now, mono)

    def step(self, runtime: Any) -> None:
        """Archive what was received since the last tick, up to a limit. A lock on the archive
        ends the step without an error; any other failure is the tick's to report."""
        stored_any, locked = False, False
        self._watch_clock(runtime.clock)
        try:
            owners = Owners(runtime, self.went_back_from)
            for _ in range(BATCHES_PER_TICK):
                batch = runtime.source.read_after(runtime.archive.cursor(runtime._device), BATCH)
                stored = self._store(runtime, batch, [owners.owner(row) for row in batch])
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
    def _store(runtime: Any, batch: Sequence[RawSample], owners: list[Owner]) -> int | None:
        """New records stored, or None while another program holds the archive's lock. What the
        batch needs from other databases is read by now, so no other lock is taken for that one."""
        owner = iter(owners)
        try:
            return runtime.archive.ingest(
                ReadBatch(batch), runtime._device, lambda _received_at: next(owner), BATCH
            )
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


class Owners:
    """Which (experiment, stage) each waiting sample belongs to, by the moment it was received:
    the active stage once that had started, otherwise the device's stage that ran at that moment
    and has ended since.

    Samples and stages are dated by the host's clock, which may be set back; then one date stands
    for two moments. Rows are numbered in the order they came in, so a row dated before an
    earlier one tells of it, also after a restart. ``went_back_from`` is what this process saw of
    it itself. When the date does not settle the stage, the sample belongs to no experiment:

    - a waiting row that is followed by one dated before the active stage's start is not that
      stage's, whatever its own date;
    - no stage that has ended is considered unless the waiting rows and all rows before them came
      in the order of their dates, and all waiting ones later than the clock was set back from;
      nor while the device's latest stage is dated later than the clock now.
    """

    def __init__(self, runtime: Any, went_back_from: float) -> None:
        self.store = runtime.workflow.store
        self.device = runtime._device
        self.active = runtime.workflow.active_stage()
        cursor = runtime.archive.cursor(self.device)
        waiting, highest = _received(runtime.source.store.db, cursor)
        start = None if self.active is None else self.active.started_at
        self.start = start
        self.before_start = max(
            (row for row, at in waiting if start is not None and at < start), default=cursor
        )
        dates = [max(highest, went_back_from), *(at for _, at in waiting)]
        in_order = all(earlier <= later for earlier, later in pairwise(dates))
        latest = self.store.last_started_on(self.device)
        dated = -inf if latest is None else max(latest.started_at, latest.state_at)
        self.may_look_back = in_order and dated <= runtime.clock.now()

    def owner(self, row: RawSample) -> Owner:
        if self.start is not None and row.received_at >= self.start:
            if row.cursor > self.before_start:
                return self.active.experiment_id, self.active.stage_id
            return NOBODY
        if not self.may_look_back:
            return NOBODY
        past = self.store.last_started_before(self.device, row.received_at)
        if past is None or past.state not in FINISHED_STATES or row.received_at > past.state_at:
            return NOBODY
        return past.experiment_id, past.stage_id


def _received(db: sqlite3.Connection, cursor: int) -> tuple[list[tuple[int, float]], float]:
    """Row and date of the samples this step may archive, and the latest date before them."""
    waiting = db.execute(
        "SELECT rowid, at FROM samples WHERE rowid > ? ORDER BY rowid LIMIT ?",
        (cursor, BATCH * BATCHES_PER_TICK),
    ).fetchall()
    # ``+``: walk the index on ``at`` from its end instead of reading every archived row
    before = db.execute(
        "SELECT at FROM samples WHERE +rowid <= ? ORDER BY at DESC LIMIT 1", (cursor,)
    ).fetchone()
    return waiting, -inf if before is None else before[0]
