"""The readings that wait in memory until the collection database takes them.

They wait in the order they were received, which is not always the order of their times: the
clock may be set back. The queue touches no file; ``Store`` writes it and says how that went.
"""

import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from typing import NamedTuple

from .ports import RESERVED_NAMES

log = logging.getLogger(__name__)

MAX_WAITING = 50_000  # about 75 MB; at one reading a second, 14 hours
PRIMARY_CODE = 0xFF  # the low byte of SQLite's extended result codes


@dataclass(frozen=True)
class RowOwner:
    """The device a reading came from, and the stage under way when it was received. One that the
    database would refuse cannot be made: it would hold up every reading behind it."""

    device_id: str
    stage_known: bool  # False: the stage could not be read then; True without one: there was none
    experiment_id: str | None = None
    stage_id: str | None = None

    def __post_init__(self) -> None:
        names = (self.experiment_id, self.stage_id)
        if not isinstance(self.stage_known, bool):
            raise TypeError("stage_known must be a bool")
        for value in (self.device_id, *(name for name in names if name is not None)):
            if not isinstance(value, str):
                raise TypeError(f"an owner is named by text, not {type(value).__name__}")
            value.encode()  # raises for what SQLite cannot store
        if self.device_id in RESERVED_NAMES:
            raise ValueError(f"a device cannot be called {self.device_id!r}")
        if not self.stage_known and names != (None, None):
            raise ValueError("an unknown stage has no name")


class Reading(NamedTuple):
    at: float  # when it was received, however long it waits
    data: str  # JSON, made when it was received
    owner: RowOwner | None = None  # as it was when received; never asked for again


class ReadingQueue:
    """First in, first out. A full queue takes no new reading, so what is missing is one stretch
    of time and not gaps all over. The log tells when a wait starts and ends and which kinds of
    error it met, not each try."""

    def __init__(self) -> None:
        self._waiting: deque[Reading] = deque()
        self._since: float | None = None  # monotonic start of a wait; None: nothing failed
        self._told: set[int | str] = set()  # the kinds of error the log has named since then
        self._stored = 0  # since then
        self._refused = 0  # not taken since the queue was full
        self._first_refused = self._last_refused = 0.0

    def __len__(self) -> int:
        return len(self._waiting)

    @property
    def full(self) -> bool:
        return len(self._waiting) >= MAX_WAITING

    def add(self, reading: Reading) -> None:
        if self.full:
            self._refuse(reading)
            return
        self._tell_refused()
        self._waiting.append(reading)

    def first(self, count: int) -> list[Reading]:
        return list(islice(self._waiting, count))

    def stored(self, count: int) -> None:
        """The first ``count`` readings are committed: they wait no more."""
        for _ in range(count):
            self._waiting.popleft()
        if self._since is None:
            return
        self._stored += count
        if not self._waiting:
            waited = time.monotonic() - self._since
            log.info("all %d reading(s) that waited are stored, after %.0f s", self._stored, waited)
            self._since, self._stored = None, 0

    def failed(self, error: Exception) -> None:
        """The database failed. The log tells each kind of error once a wait: a lock may turn
        out to be a full disk, and two kinds may take turns."""
        if self._since is None:
            self._since, self._told = time.monotonic(), set()
        kind = _kind(error)
        if kind not in self._told:
            self._told.add(kind)
            log.warning(
                "the collection database takes no readings now; they wait in memory: %s: %s",
                type(error).__name__,
                error,
            )

    def give_up(self) -> None:
        """The process stops: say which readings are lost with it."""
        if self._waiting:
            span = _span(self._waiting[0].at, self._waiting[-1].at)
            log.error("%d reading(s) could not be stored and are lost: %s", len(self), span)
        self._waiting.clear()
        self._tell_refused()

    def _refuse(self, reading: Reading) -> None:
        if not self._refused:
            log.error("%d readings wait already; new ones are not kept", len(self))
            self._first_refused = reading.at
        self._refused += 1
        self._last_refused = reading.at

    def _tell_refused(self) -> None:
        if self._refused:
            span = _span(self._first_refused, self._last_refused)
            log.error("%d reading(s) were not kept, as the queue was full: %s", self._refused, span)
            self._refused = 0


def _kind(error: Exception) -> int | str:
    """SQLite's primary result code; the few errors Python raises itself have none."""
    code = getattr(error, "sqlite_errorcode", None)
    return type(error).__name__ if code is None else code & PRIMARY_CODE


def _span(first: float, last: float) -> str:
    return f"received from {_utc(first)} to {_utc(last)}"


def _utc(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")
