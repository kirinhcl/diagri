"""Read archived samples, of one experiment or all, in time buckets, counting the flagged ones; or
only the times of those that count toward coverage."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator

from growbridge.archive.db import Database
from growbridge.archive.snapshot import in_thread
from growbridge.archive.store import Archive

DEFAULT_POINTS = 600
MAX_POINTS = 2000
MIN_POINTS = 2
STOP_CHECK_STEPS = 10_000  # SQLite steps (a few hundred samples) a cancelled read may still take

# One row per bucket: the newest sample's rowid, how many samples fell in the bucket and how
# many of them are not plain "ok" or were stamped by an unsynchronised clock. Joined back to
# the samples table so every picked row comes out in the same single query.
_BUCKETS = """
SELECT s.at AS at, s.body AS body, b.n AS n, b.flagged AS flagged
FROM samples s JOIN (
    SELECT MAX(rowid) AS pick, COUNT(*) AS n,
           SUM(json_extract(body, '$.quality') != 'ok'
               OR json_extract(body, '$.clock_synced') = 0) AS flagged
    FROM samples WHERE {where} at BETWEEN ? AND ?
    GROUP BY CAST((at - ?) / ? AS INTEGER)
) b ON s.rowid = b.pick
ORDER BY s.at
"""
_PICKED = _BUCKETS.format(where="experiment_id = ? AND")
_RECENT = _BUCKETS.format(where="")  # every sample, in a stage or not (index samples_by_time)

# The samples ``observer.metrics._counts`` accepts, by time only: no body leaves SQLite.
_COUNTABLE = """
SELECT at FROM samples WHERE experiment_id = ? AND at >= ? AND at < ?
AND json_extract(body, '$.clock_synced') = 1
AND COALESCE(json_extract(body, '$.quality'), 'ok') = 'ok'
AND COALESCE(json_extract(body, '$.source'), 'planned') = 'planned'
ORDER BY at
"""


def bucketed_samples(
    db: Database, experiment_id: str | None, start: float, end: float, points: int
) -> dict:
    """Keep the last sample of each time bucket; report what the thinning hid. Without an
    ``experiment_id``, every sample of the window counts (the live environment view)."""
    points = max(MIN_POINTS, min(int(points), MAX_POINTS))
    bucket = max(1.0, (end - start) / points)
    window = {"start": start, "end": end, "bucket_seconds": bucket}
    if end < start:
        return _result([], window, 0, 0)
    if experiment_id is None:
        rows = db.query(_RECENT, (start, end, start, bucket))
    else:
        rows = db.query(_PICKED, (experiment_id, start, end, start, bucket))
    samples = [_sample(row) for row in rows]
    flagged_total = sum(int(row["flagged"] or 0) for row in rows)
    return _result(samples, window, sum(row["n"] for row in rows), flagged_total)


async def bucketed_samples_in_thread(
    archive: Archive, experiment_id: str | None, start: float, end: float, points: int
) -> dict:
    """``bucketed_samples`` for coroutines: a long stage takes seconds to read. SQLite does the
    counting without holding the interpreter and gives back at most one row per bucket. When the
    caller is cancelled the query is interrupted, and the thread's connection closes."""

    def read(stop: threading.Event) -> dict:
        with archive.at_one_time() as view:
            view.db.connection.set_progress_handler(stop.is_set, STOP_CHECK_STEPS)
            return bucketed_samples(view.db, experiment_id, start, end, points)

    return await in_thread(read)


def countable_times(db: Database, experiment_id: str, start: float, end: float) -> Iterator[float]:
    """When each sample of ``[start, end)`` that counts toward coverage was taken, oldest first:
    planned, stamped by a synchronised clock and "ok" (a field the body lacks has the model's
    default). Only on the view ``Archive.at_one_time`` gives: nothing locks the connection between
    two rows."""
    for row in db.execute(_COUNTABLE, (experiment_id, start, end)):
        yield row["at"]


def _result(samples: list[dict], window: dict, total: int, flagged_total: int) -> dict:
    return {
        "samples": samples,
        "window": window,
        "total_samples": total,
        "flagged_total": flagged_total,
        "downsampled": total > len(samples),
    }


def _sample(row) -> dict:
    body = json.loads(row["body"])
    return {
        "timestamp": row["at"],
        "data": body.get("data", {}),
        "quality": body.get("quality", "ok"),
        "clock_synced": bool(body.get("clock_synced", True)),
        "flagged": int(row["flagged"] or 0),
    }
