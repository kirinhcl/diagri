"""Bridge from the legacy sample store to the project archive."""

import json
from collections.abc import Callable, Iterable, Sequence

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.ports import UNKNOWN_DEVICE, WHOLE_FILE, RawSample, SampleSource
from growbridge.store import Store

PRUNE_ROWS = 5000  # looked up before one deletion of old rows, which comes once an hour


def device_cursor_key(device_id: str) -> str:
    """Current-file ingest cursor key for one device cell (distinct from its high mark)."""
    return f"{WHOLE_FILE}:{device_id}"


class LegacySampleSource:
    """``SampleSource`` over ``Store.samples``; the cursor is the row's ``rowid``.

    Each row comes with the device and the stage stored when it was received (``sample_owners``);
    a row without them, as from before that table, has an unknown device and no stage.

    The legacy store only keeps the receive time, so ``captured_at`` stays empty (the archive
    then marks the time as a receive time). Rows are labelled unsynced when they were received
    inside a period in which this source saw the clock unsynced; the period runs from the first
    observation of an unsynced clock until the next observation of a synced one. Observations
    happen on every ``read_after`` (call ``observe`` more often for finer resolution). Limit: a
    period that starts and ends while the process is down, or between two observations, is not
    seen, and its rows are labelled synced.
    """

    def __init__(self, store: Store, clock: Clock):
        self.store = store
        self.clock = clock
        self.periods: list[tuple[float, float | None]] = []

    def observe(self) -> None:
        now = self.clock.now()
        open_period = bool(self.periods) and self.periods[-1][1] is None
        if not self.clock.synced and not open_period:
            self.periods.append((now, None))
        elif self.clock.synced and open_period:
            self.periods[-1] = (self.periods[-1][0], now)

    def _synced_at(self, received_at: float) -> bool:
        return not any(
            start <= received_at and (end is None or received_at < end)
            for start, end in self.periods
        )

    def top(self) -> int:
        return self.store.db.execute("SELECT MAX(rowid) FROM samples").fetchone()[0] or 0

    def received_at(self, cursor: int) -> float | None:
        sql = "SELECT at FROM samples WHERE rowid = ?"
        row = self.store.db.execute(sql, (cursor,)).fetchone()
        return None if row is None else row[0]

    def times_after(self, cursor: int, limit: int) -> list[tuple[int, float]]:
        sql = "SELECT rowid, at FROM samples WHERE rowid > ? ORDER BY rowid LIMIT ?"
        return self.store.db.execute(sql, (cursor, limit)).fetchall()

    def read_after(self, cursor: int, limit: int) -> Sequence[RawSample]:
        self.observe()
        rows = self.store.db.execute(
            # the time too: an owner left behind for a row number that is used again is not its own
            "SELECT s.rowid, s.at, s.data, o.device_id, o.experiment_id, o.stage_id"
            " FROM samples s LEFT JOIN sample_owners o ON o.sample = s.rowid AND o.at = s.at"
            " WHERE s.rowid > ? ORDER BY s.rowid LIMIT ?",
            (cursor, limit),
        ).fetchall()
        return [
            RawSample(
                cursor=rowid,
                device_id=UNKNOWN_DEVICE if device_id is None else device_id,
                experiment_id=experiment_id,
                stage_id=stage_id,
                received_at=at,
                clock_synced=self._synced_at(at),
                data=json.loads(data),
            )
            for rowid, at, data, device_id, experiment_id, stage_id in rows
        ]


class FileProgress:
    """How far the archive has taken the source's rows (the archive's table ``ingest_cursor``).

    Only the line ``WHOLE_FILE`` is used, which only this program writes. It may be from another
    file: ``growbridge.sqlite3`` is in no backup, so it can start again at row 1, or be an older
    copy, and the program before this one may have run on it meanwhile. That program keeps a line
    for each device, goes on from it in any file, and leaves the rows before it out. So the line
    counts only while its own row and the first row left are archived, each with the time it was
    received. If it does not count, the rows are taken from the first one again, at once and
    however short the file is, and ``ids`` passes over those the archive has. The first batch sets
    the line, so that happens once. The devices' lines never go back, so after a loss they may
    stand above the file's last row; they are kept up for a program that reads one device's line
    only.

    No row is deleted on the strength of a line: ``deletable`` looks each one up. Rows left out
    behind an archived one are not noticed at first. They stay until the rows before them are
    deleted; then they are the first ones left, and are archived. What cannot be told: after an
    older copy was put back and the clock set back, a new row with the number and the time of an
    archived one is taken for that one.
    """

    def __init__(self, db: Database):
        self.db = db

    def lines(self) -> dict[str, int]:
        rows = self.db.query("SELECT device_id, cursor FROM ingest_cursor")
        return {row["device_id"]: int(row["cursor"]) for row in rows}

    def reached(self, source: SampleSource, device_id: str | None = None) -> int:
        """The row after which archiving goes on."""
        lines = self.lines()
        key = WHOLE_FILE if device_id is None else device_cursor_key(device_id)
        whole = lines.get(key, 0)
        if not 0 < whole <= source.top():
            return 0
        rows = {row: at for row, at in source.times_after(0, 1) if row <= whole}
        at = source.received_at(whole)
        if at is not None:  # a row that is gone was deleted: a new file has all its rows
            rows[whole] = at
        devices: Iterable[str] = lines if device_id is None else (device_id,)
        return 0 if self._missing(rows, devices) else whole

    def deletable(self, source: SampleSource, device_id: str | None = None) -> int:
        """The last row that may be deleted. Every row up to it has been found in the archive,
        so at most ``PRUNE_ROWS`` are let go at a time."""
        whole = (
            self.reached(source) if device_id is None else self.reached(source, device_id=device_id)
        )
        rows = {row: at for row, at in source.times_after(0, PRUNE_ROWS) if row <= whole}
        devices: Iterable[str] = self.lines() if device_id is None else (device_id,)
        missing = self._missing(rows, devices)
        if missing:
            return min(missing) - 1
        return max(rows) if len(rows) == PRUNE_ROWS else whole

    def ids(self, batch: Sequence[RawSample], device_id: str | None = None) -> list[str | None]:
        """The id of each row's record; None: the archive has the row already. Ordinarily
        ``<device>:<row>``. Where a row of an earlier file has that id, the time is added."""
        lines = self.lines()
        if device_id is not None:
            extra = {
                item.device_id
                for item in batch
                if item.device_id != UNKNOWN_DEVICE and item.device_id != device_id
            }
            devices: Iterable[str] = (device_id, *sorted(extra))
            highest = max((lines.get(dev, 0) for dev in devices), default=0)
        else:
            devices = lines
            highest = max(lines.values(), default=0)  # no record has a higher row in its id
        stored = self._stored(
            {item.cursor: item.received_at for item in batch if item.cursor <= highest}, devices
        )
        found: list[str | None] = []
        for item in batch:
            cursor, at = item.cursor, item.received_at
            owner = (
                device_id
                if device_id is not None and item.device_id == UNKNOWN_DEVICE
                else item.device_id
            )
            plain = f"{owner}:{cursor}"
            if stored and _is_in(stored, devices, cursor, at):
                found.append(None)
            else:
                found.append(_timed(plain, at) if plain in stored else plain)
        return found

    def note(
        self,
        devices: set[str],
        cursor: int,
        *,
        update_whole: bool = True,
        cursor_device: str | None = None,
    ) -> None:
        """Part of the transaction that stores the rows up to ``cursor``."""
        if update_whole:
            self.db.execute(
                "INSERT OR REPLACE INTO ingest_cursor VALUES(?, ?)", (WHOLE_FILE, cursor)
            )
        else:
            target = cursor_device or next(iter(sorted(devices)))
            self.db.execute(
                "INSERT OR REPLACE INTO ingest_cursor VALUES(?, ?)",
                (device_cursor_key(target), cursor),
            )
        for device in sorted(devices):
            self.db.execute(
                "INSERT INTO ingest_cursor VALUES(?, ?) ON CONFLICT(device_id)"
                " DO UPDATE SET cursor = MAX(cursor, excluded.cursor)",
                (device, cursor),
            )

    def _missing(self, rows: dict[int, float], devices: Iterable[str]) -> set[int]:
        """Those of the rows that the archive does not have."""
        stored = self._stored(rows, devices)
        return {row for row, at in rows.items() if not _is_in(stored, devices, row, at)}

    def _stored(self, rows: dict[int, float], devices: Iterable[str]) -> dict[str, float]:
        """Record id and time of every record that has the number of one of the rows, given as
        row number and time received, whichever device it was stored for. One query."""
        if not rows:
            return {}
        names = [name for cursor, at in rows.items() for name in _names(devices, cursor, at)]
        sql = "SELECT id, at FROM samples WHERE id IN (SELECT value FROM json_each(?))"
        return {row["id"]: row["at"] for row in self.db.query(sql, (json.dumps(names),))}


def _is_in(stored: dict[str, float], devices: Iterable[str], cursor: int, at: float) -> bool:
    return any(stored.get(name) == at for name in _names(devices, cursor, at))


def _names(devices: Iterable[str], cursor: int, received_at: float) -> list[str]:
    plain = [f"{device}:{cursor}" for device in devices]
    return plain + [_timed(name, received_at) for name in plain]


def _timed(name: str, received_at: float) -> str:
    return f"{name}@{received_at!r}"


def protect_history(store: Store, archived_cursor: Callable[[], int], clock: Clock) -> None:
    """From now on ``store.prune`` deletes only archived rows, and nothing while unsynced.

    The newest row is never deleted, which keeps SQLite's rowids increasing.
    """
    store.history_guard = (archived_cursor, clock)
