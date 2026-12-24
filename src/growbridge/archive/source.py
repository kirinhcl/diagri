"""Bridge from the legacy sample store to the project archive."""

import json
from collections.abc import Callable, Iterable, Sequence

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.ports import UNKNOWN_DEVICE, WHOLE_FILE, RawSample, SampleSource
from growbridge.store import Store


class SourceRewound(RuntimeError):
    """The legacy table's newest rowid is below the archive cursor: rowids were reused."""

    def __init__(self, top_rowid: int, cursor: int):
        super().__init__(
            f"legacy samples end at rowid {top_rowid} but the archive cursor is {cursor}; "
            "rows were deleted and rowids reused, so new rows cannot be told apart"
        )
        self.top_rowid = top_rowid
        self.cursor = cursor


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

    def check(self, cursor: int) -> None:
        """Raise ``SourceRewound`` when the table ends below the cursor."""
        self.observe()
        top = self.top()
        if top < cursor:
            raise SourceRewound(top, cursor)

    def read_after(self, cursor: int, limit: int) -> Sequence[RawSample]:
        self.check(cursor)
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

    The program before this one kept a cursor for each device, and none says which file it counts
    in: ``growbridge.sqlite3`` is in no backup, so it may be a new one that starts at row 1. A
    cursor therefore counts only when the row it stands on is in the archive, received at the same
    moment. Below the line ``WHOLE_FILE``, which only this program writes, no row was left out.
    Below a device's line some may be: that program went on from it in a new file too, and left
    the rows before it out. So the highest line that counts is the progress only if the first row
    left above ``WHOLE_FILE`` (or above 0, when that line does not count) is archived; if not, the
    rows are taken from there. The devices' lines never go back and are kept up for a program that
    reads one device's line only.

    Limits: rows left out behind an archived first row are not noticed. That takes a loss while
    the program before this one ran, and then an older copy put back or another device used first.
    And after an older copy was put back and the clock set back, a new row with the number and the
    time of an archived one is taken for that one.
    """

    def __init__(self, db: Database):
        self.db = db

    def lines(self) -> dict[str, int]:
        rows = self.db.query("SELECT device_id, cursor FROM ingest_cursor")
        return {row["device_id"]: int(row["cursor"]) for row in rows}

    def reached(self, source: SampleSource) -> int:
        lines, top = self.lines(), source.top()

        def counts(cursor: int) -> bool:
            at = source.received_at(cursor)
            # a row that is gone was deleted as archived: a new file has all its rows
            return at is None or self._has(cursor, at, lines)

        present = sorted({line for line in lines.values() if line <= top}, reverse=True)
        cursor = next((line for line in present if counts(line)), 0)
        whole = lines.get(WHOLE_FILE, 0)
        floor = whole if whole in present and counts(whole) else 0
        if cursor > floor:
            first = source.read_after(floor, 1)[0]
            if first.cursor <= cursor and not self._has(first.cursor, first.received_at, lines):
                return floor  # ``ids`` passes over the rows above it that are archived
        return cursor

    def ids(self, batch: Sequence[RawSample]) -> list[str | None]:
        """The id of each row's record; None: the archive has the row already. Ordinarily
        ``<device>:<row>``. Where a row of an earlier file has that id, the time is added."""
        lines = self.lines()
        highest = max(lines.values(), default=0)  # no record has a higher row in its id
        stored = self._stored(
            {item.cursor: item.received_at for item in batch if item.cursor <= highest}, lines
        )
        found: list[str | None] = []
        for item in batch:
            cursor, at = item.cursor, item.received_at
            plain = f"{item.device_id}:{cursor}"
            if stored and any(stored.get(name) == at for name in _names(lines, cursor, at)):
                found.append(None)
            else:
                found.append(_timed(plain, at) if plain in stored else plain)
        return found

    def note(self, devices: set[str], cursor: int) -> None:
        """Part of the transaction that stores the rows up to ``cursor``."""
        self.db.execute("INSERT OR REPLACE INTO ingest_cursor VALUES(?, ?)", (WHOLE_FILE, cursor))
        for device in sorted(devices):
            self.db.execute(
                "INSERT INTO ingest_cursor VALUES(?, ?) ON CONFLICT(device_id)"
                " DO UPDATE SET cursor = MAX(cursor, excluded.cursor)",
                (device, cursor),
            )

    def _has(self, cursor: int, received_at: float, devices: Iterable[str]) -> bool:
        return received_at in self._stored({cursor: received_at}, devices).values()

    def _stored(self, rows: dict[int, float], devices: Iterable[str]) -> dict[str, float]:
        """Record id and time of every record that has the number of one of the rows, given as
        row number and time received, whichever device it was stored for. One query."""
        if not rows:
            return {}
        names = [name for cursor, at in rows.items() for name in _names(devices, cursor, at)]
        sql = "SELECT id, at FROM samples WHERE id IN (SELECT value FROM json_each(?))"
        return {row["id"]: row["at"] for row in self.db.query(sql, (json.dumps(names),))}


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
