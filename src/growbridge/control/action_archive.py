"""The archive's copy of the action records, kept complete.

The ledger is the truth: it holds each request's present record. The archive gets a row per state,
written before the device command goes out, so a copy that fails is only noted here and never
holds the command back. ``step``, once a tick, compares and writes what is missing. Nothing about
it is stored: every process checks the whole ledger once, which also finds what a crash, or an
earlier version, left out. It reads the ledger, writes to the archive (and notes in the ledger's
events what came late) and never sends anything to a device.
"""

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from growbridge.archive.clock import Clock
from growbridge.archive.models import ActionRecord, ActionState
from growbridge.control.ledger import Ledger
from growbridge.ports import ActionKey, RecordSink

log = logging.getLogger(__name__)

STEP_SECONDS = 0.1  # how long one step may keep the event loop; it always does one record
CATCH_UP_SECONDS = 0.01  # the same in ``catch_up``: a device command may meet many of its steps
CHECK_ROWS = 100  # ledger rows read at a time: few, since a step may use only some of them
ERROR_CHARS = 300
SENT = 1  # the ``_progress`` of an action whose command may have gone out
FINAL = 2  # of one that has ended, though how is unknown
KNOWN_END = 4  # and of one whose end is known: above an unknown one, settled (3) or not (2)
# the error codes ControlService.startup and bump_recovery close an action with, and nothing else
LOST_RECEIPT = "lost_receipt"
VOID_RESTART = "void_restart"
VOID_RECOVERY_CHANGED = "void_recovery_changed"
CLOSED_UNFINISHED = frozenset({LOST_RECEIPT, VOID_RESTART, VOID_RECOVERY_CHANGED})
LATE_EVENT = "actions_archived_late"


@dataclass(frozen=True)
class Waiting:
    """A request whose present record has to be compared with the archive, and written."""

    experiment_id: str | None
    created_at: float | None  # None when the ledger's row cannot be read


@dataclass(frozen=True)
class Refusal:
    """A record the archive does not take."""

    experiment_id: str | None
    created_at: float | None
    error: str


class ActionArchive:
    def __init__(
        self,
        ledger: Ledger,
        sink: RecordSink | None,
        clock: Clock,
        timer: Callable[[], float] = time.monotonic,
    ):
        self.ledger = ledger
        self.sink = sink
        self.clock = clock
        self.timer = timer
        # both by request id, which the ledger holds once
        self.waiting: dict[str, Waiting] = {}  # oldest first
        self.refused: dict[str, Refusal] = {}  # tried again with its next state or a new process
        self.missed: set[str] = set()  # copies that failed and that no alert has told of yet
        self.stuck = False  # the archive took nothing the last time it was tried
        self.error = ""  # of the last failure
        self.checked = sink is None  # the whole ledger was compared since the process started
        self._rowid = 0  # the last ledger row compared

    def publish(self, records: Iterable[ActionRecord]) -> None:
        """Copy the records now. Never raises, and while others wait it does not even try: a device
        command may be the next thing to happen. Only for the records that a start or a new
        recovery number closed, and for settled ones, does it look at the archive first: they are
        never the record of a command about to be sent."""
        if self.sink is None:
            return
        for record in records:
            if self.waiting:
                self.waiting[record.request_id] = _waiting(record)
                if self.stuck:
                    self.missed.add(record.request_id)
                continue
            try:
                if not _written_afterwards(record) or self._is_missing(record):
                    self.sink.append_action(record)
            except Exception as error:
                self._failed(error)
                self.waiting[record.request_id] = _waiting(record)
                self.missed.add(record.request_id)
            else:
                self.refused.pop(record.request_id, None)

    def step(self, limit: float | None = None) -> bool:
        """Write what waits, then go on with the check of the ledger, for about ``limit`` seconds
        (``STEP_SECONDS`` when None).
        The check only reads, so it goes on while the archive takes nothing: what is missing is
        then known in full. True when there is more to do at once; False when all is done or the
        archive cannot be used now. Raises only when the ledger cannot be read."""
        if self.sink is None:
            return False
        deadline = self.timer() + (STEP_SECONDS if limit is None else limit)
        late: list[str] = []
        blocked = False  # a write failed in this step; the next step tries again
        try:
            while not self.checked or (self.waiting and not blocked):
                if self.waiting and not blocked:
                    blocked = not self._write(next(iter(self.waiting)), late)
                    if blocked:
                        continue  # whatever the time: a step that writes nothing checks a row
                elif not self._check(deadline):
                    return False
                elif not blocked:
                    self.stuck = False  # the archive could be read again
                if self.timer() >= deadline:
                    return not self.checked or bool(self.waiting and not blocked)
            return False
        finally:
            if late:
                self._note(late)

    async def catch_up(self) -> None:
        """Steps until nothing is left to do, or nothing more can be done now. A device command
        needs many turns of the event loop and may meet a step at each, so the steps are short,
        and after each the loop is free for as long as it took, also on a slow disk. ``checked``
        tells afterwards whether every gap is known."""
        began = self.timer()
        while self.step(CATCH_UP_SECONDS):
            await asyncio.sleep(self.timer() - began)
            began = self.timer()

    def unarchived(self, experiment_id: str) -> tuple[ActionKey, ...]:
        """The experiment's actions whose present record is known to be missing, by request id."""
        missing = {
            request_id: ActionKey(request_id, item.created_at)
            for request_id, item in (*self.refused.items(), *self.waiting.items())
            if item.experiment_id == experiment_id
        }
        return tuple(missing[request_id] for request_id in sorted(missing))

    # --- one record ---------------------------------------------------------------------------

    def _write(self, request_id: str, late: list[str]) -> bool:
        """Write the ledger's present record unless the archive has it. False when the archive
        takes nothing now; a record it refuses is set aside, so the others pass."""
        item = self.waiting[request_id]
        try:
            found = self.ledger.action(request_id)
        except ValueError as error:  # a ledger row that cannot be read as a record
            self._refuse(request_id, item, error)
            return True
        try:
            if found is not None and self._is_missing(found[0]):
                self.sink.append_action(found[0])
                late.append(request_id)
        except Exception as error:
            if _unavailable(error):
                self._failed(error)
                return False
            self._refuse(request_id, item, error)
            return True
        self.refused.pop(request_id, None)
        self._done(request_id)
        return True

    def _check(self, deadline: float) -> bool:
        """Compare the next ledger rows; what the archive lacks goes to ``waiting``. False when
        the archive cannot be read now."""
        rows = self.ledger.actions_after(self._rowid, CHECK_ROWS)
        for rowid, request_id, body in rows:
            item = None
            try:
                record = ActionRecord.model_validate_json(body)
                item = _waiting(record)
                if self._is_missing(record):
                    self.waiting[request_id] = item
            except Exception as error:
                if _unavailable(error):
                    self._failed(error)
                    return False
                self._refuse(request_id, item or _unreadable(body), error)
            self._rowid = rowid
            if self.timer() >= deadline:
                return True
        self.checked = len(rows) < CHECK_ROWS
        return True

    def _is_missing(self, record: ActionRecord) -> bool:
        """Compared as records, not as text: a row of an older version lacks newer fields. An
        archive that is ahead (the ledger was restored from a backup) is left alone, also once
        the restored ledger has closed the action without knowing how it ended, and once that
        unknown result was settled: how the device is found later does not say what happened, and
        the settlement archived first is the nearest to it. No void follows a command that may
        have gone out. A restored ledger can take a request id again: another ``created_at``,
        which no later state changes, is another action. Each is compared with its own rows."""
        archived = self.sink.last_action(record.request_id, record.created_at)
        if archived is None:
            return True
        if record.state is ActionState.VOID:
            return _progress(archived) < SENT
        if _written_afterwards(record):
            return _progress(archived) < _progress(record)
        return archived != record and _progress(archived) <= _progress(record)

    def _refuse(self, request_id: str, item: Waiting, error: Exception) -> None:
        if request_id not in self.refused:
            log.error("the archive lacks the record of action %s", request_id, exc_info=error)
        self.refused[request_id] = Refusal(item.experiment_id, item.created_at, _text(error))
        self._done(request_id)

    def _done(self, request_id: str) -> None:
        self.waiting.pop(request_id, None)
        if not self.waiting:
            self.stuck = False

    def _failed(self, error: Exception) -> None:
        if not self.stuck:
            log.warning("action records could not be archived; they wait", exc_info=error)
        self.stuck, self.error = True, _text(error)

    def _note(self, request_ids: list[str]) -> None:
        log.info("%d action records were archived late", len(request_ids))
        try:
            self.ledger.event(LATE_EVENT, {"request_ids": request_ids}, self.clock.now())
        except Exception:
            log.exception("could not note which action records were archived late")


def _unavailable(error: Exception) -> bool:
    """The archive takes nothing now (locked, disk full, I/O error), whatever the record is."""
    if isinstance(error, sqlite3.IntegrityError | sqlite3.DataError):
        return False
    return isinstance(error, OSError | sqlite3.Error)


def _progress(record: ActionRecord) -> int:
    """How much the record knows; one that knows less never covers one that knows more."""
    if record.state is ActionState.PENDING:
        return 0
    if record.state is ActionState.MAYBE_SENT:
        return SENT
    ended = FINAL if record.state is ActionState.UNKNOWN else KNOWN_END
    return ended if record.settled_at is None else ended + 1


def _written_afterwards(record: ActionRecord) -> bool:
    """The action was closed (by a start or a new recovery number) or settled after the fact, not
    by its own device command. After a restore the archive may know more about it."""
    return record.settled_at is not None or record.error_code in CLOSED_UNFINISHED


def _waiting(record: ActionRecord) -> Waiting:
    return Waiting(record.experiment_id, record.created_at)


def _unreadable(body: str) -> Waiting:
    """The same for a ledger row that is no valid record: its experiment, when that still can be
    read. Its time is not taken from such a row."""
    try:
        found = json.loads(body).get("experiment_id")
    except (ValueError, AttributeError):
        found = None
    return Waiting(found if isinstance(found, str) else None, None)


def _text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:ERROR_CHARS]
