import asyncio
import json
import random
import sqlite3
import threading
from contextlib import contextmanager

import pytest

from growbridge.archive import readings
from growbridge.archive.models import SampleRecord
from growbridge.archive.readings import (
    MAX_POINTS,
    bucketed_samples,
    bucketed_samples_in_thread,
    countable_times,
)
from growbridge.archive.store import Archive
from growbridge.observer.metrics import _counts, _stamp

STUCK_SECONDS = 5.0  # a read that blocks the loop gives up then, so no test can hang


def _add(archive, sample_id, at, experiment="e1", quality="ok", synced=True):
    archive.append_sample(
        SampleRecord(
            id=sample_id,
            experiment_id=experiment,
            stage_id="s1",
            device_id="d1",
            captured_at=at,
            received_at=at,
            clock_synced=synced,
            quality=quality,
            data={"temperature_c": at},
        )
    )


def test_readings_keep_one_sample_per_bucket_and_say_so(archive, db):
    for i in range(10):
        _add(archive, f"a{i}", i * 10)
    result = bucketed_samples(db, "e1", 0, 100, 5)
    assert len(result["samples"]) == 5
    assert result["total_samples"] == 10
    assert result["downsampled"]


def test_readings_count_flagged_samples_that_downsampling_drops(archive, db):
    _add(archive, "a1", 10, quality="suspect")
    _add(archive, "a2", 20, quality="ok")
    result = bucketed_samples(db, "e1", 0, 100, 1)
    (sample,) = result["samples"]
    assert sample["quality"] == "ok"
    assert sample["flagged"] == 1
    assert result["flagged_total"] == 1


def test_readings_count_unsynced_clocks_as_flagged(archive, db):
    _add(archive, "a1", 10, synced=False)
    _add(archive, "a2", 20)
    assert bucketed_samples(db, "e1", 0, 100, 600)["flagged_total"] == 1


def test_readings_leave_out_other_experiments_and_times(archive, db):
    _add(archive, "a1", 50)
    _add(archive, "a2", 500)
    _add(archive, "a3", 50, experiment="e2")
    result = bucketed_samples(db, "e1", 0, 100, 600)
    assert [s["timestamp"] for s in result["samples"]] == [50]


def test_readings_of_an_empty_window_are_empty(archive, db):
    result = bucketed_samples(db, "e1", 0, 100, 600)
    assert result["samples"] == [] and result["total_samples"] == 0 and not result["downsampled"]


def test_readings_clamp_points_to_the_allowed_range(archive, db):
    _add(archive, "a1", 50)
    low = bucketed_samples(db, "e1", 0, 10000, 0)
    assert low["window"]["bucket_seconds"] == 5000
    high = bucketed_samples(db, "e1", 0, 10000, 5000)
    assert high["window"]["bucket_seconds"] == 10000 / MAX_POINTS


def test_readings_of_a_reversed_window_are_empty(archive, db):
    _add(archive, "a1", 50)
    for start, end in ((100, 0), (50, 49)):
        result = bucketed_samples(db, "e1", start, end, 600)
        assert result["samples"] == [] and result["total_samples"] == 0
        assert result["flagged_total"] == 0 and not result["downsampled"]
        assert set(result["window"]) == {"start", "end", "bucket_seconds"}


def test_readings_of_a_zero_width_window_include_a_sample_at_that_instant(archive, db):
    _add(archive, "a1", 50)
    result = bucketed_samples(db, "e1", 50, 50, 600)
    assert [s["timestamp"] for s in result["samples"]] == [50]
    assert result["total_samples"] == 1


# --- the times that count toward coverage -------------------------------------------------------


def test_countable_times_are_those_the_daily_metrics_count(archive, db):
    """Planned, clock synced and "ok", in ``[start, end)``, at the capture time or, without one,
    the time received."""
    plain = {"captured_at": 50.0, "received_at": 51.0}
    cases = {
        "plain": plain,
        "same-instant": plain,
        "unsynced": {**plain, "clock_synced": False},
        "suspect": {**plain, "quality": "suspect"},
        "query": {**plain, "source": "query"},
        "no-capture-time": {"captured_at": None, "received_at": 40.0},
        "at-start": {**plain, "captured_at": 10.0},
        "before-start": {**plain, "captured_at": 9.999},
        "at-end": {**plain, "captured_at": 90.0},
        "before-end": {**plain, "captured_at": 89.999},
        "other-experiment": {**plain, "experiment_id": "e2"},
        "no-source": {**plain, "captured_at": 60.0},
        "no-quality": {**plain, "captured_at": 61.0},
    }
    base = {"experiment_id": "e1", "stage_id": "s1", "device_id": "d1", "clock_synced": True}
    for name, fields in cases.items():
        archive.append_sample(SampleRecord(**{"id": name, **base, **fields}))
    for name in ("source", "quality"):  # as a body written without the field
        db.execute(
            "UPDATE samples SET body = json_remove(body, ?) WHERE id = ?",
            (f"$.{name}", f"no-{name}"),
        )

    found = list(countable_times(db, "e1", 10.0, 90.0))

    counted = [s for s in archive.samples("e1", 10.0, 90.0) if _counts(s) and _stamp(s) < 90.0]
    assert found == [_stamp(s) for s in counted]
    assert found == [10.0, 40.0, 50.0, 50.0, 60.0, 61.0, 89.999]


# --- in a thread --------------------------------------------------------------------------------


def _expected(added, experiment, start, end, points):
    """The answer worked out by hand from ``added``, in the order the samples were stored."""
    width = max(1.0, (end - start) / points)
    buckets = {}
    for sample in added:
        if experiment in (None, sample["experiment"]) and start <= sample["at"] <= end:
            buckets.setdefault(int((sample["at"] - start) / width), []).append(sample)
    flagged = {
        n: sum(s["quality"] != "ok" or not s["synced"] for s in bucket)
        for n, bucket in buckets.items()
    }
    total = sum(map(len, buckets.values()))
    return {
        "samples": [
            {
                "timestamp": buckets[n][-1]["at"],
                "data": {"temperature_c": buckets[n][-1]["at"]},
                "quality": buckets[n][-1]["quality"],
                "clock_synced": buckets[n][-1]["synced"],
                "flagged": flagged[n],
            }
            for n in sorted(buckets)
        ],
        "window": {"start": start, "end": end, "bucket_seconds": width},
        "total_samples": total,
        "flagged_total": sum(flagged.values()),
        "downsampled": total > len(buckets),
    }


@pytest.mark.parametrize("seed", range(5))
async def test_the_thread_gives_the_same_bytes_on_a_random_archive(archive, db, seed):
    rng = random.Random(seed)
    added = []
    for index in range(300):  # out of order, with a gap between 400 and 700
        at = round(rng.choice((rng.uniform(0, 400), rng.uniform(700, 1000))), 3)
        sample = {
            "at": at,
            "experiment": rng.choice(("e1", "e1", "e2", None)),
            "quality": rng.choice(("ok", "ok", "ok", "suspect")),
            "synced": rng.random() > 0.1,
        }
        _add(archive, f"a{index}", **sample)
        added.append(sample)

    windows = [(0.0, 1000.0), (350.0, 750.0), (450.0, 650.0), (100.5, 100.5), (900.0, 100.0)]
    for start, end in windows:
        for experiment in ("e1", None):
            for points in (2, 37, 600):
                asked = (experiment, start, end, points)
                found = json.dumps(await bucketed_samples_in_thread(archive, *asked))
                assert found == json.dumps(bucketed_samples(db, *asked))
                assert found == json.dumps(_expected(added, *asked))


@pytest.fixture
def held(monkeypatch):
    """Holds a read in its thread, its connection open, until ``release`` is set."""
    real = Archive.at_one_time

    class Held:
        entered, release, views = threading.Event(), threading.Event(), []

    @contextmanager
    def at_one_time(self):
        with real(self) as view:
            Held.views.append(view)
            Held.entered.set()
            assert Held.release.wait(STUCK_SECONDS), "the read blocked the event loop"
            yield view

    monkeypatch.setattr(Archive, "at_one_time", at_one_time)
    yield Held
    Held.release.set()


async def test_a_cancelled_read_stops_inside_its_query_and_closes_its_connection(
    archive, held, monkeypatch
):
    monkeypatch.setattr(readings, "STOP_CHECK_STEPS", 1)
    for index in range(20):
        _add(archive, f"a{index}", index)
    ended = []
    real = readings.bucketed_samples

    def watched(*args):
        try:
            return real(*args)
        except sqlite3.OperationalError as error:
            ended.append(str(error))
            raise

    monkeypatch.setattr(readings, "bucketed_samples", watched)
    running = asyncio.create_task(bucketed_samples_in_thread(archive, "e1", 0, 100, 5))
    while not held.entered.is_set():
        await asyncio.sleep(0.001)

    running.cancel()
    await asyncio.wait([running], timeout=STUCK_SECONDS)
    assert running.cancelled() and not held.release.is_set()  # it did not wait for the thread
    held.release.set()
    await asyncio.get_running_loop().shutdown_default_executor()  # as when serving stops

    assert ended == ["interrupted"]
    with pytest.raises(sqlite3.ProgrammingError):
        held.views[0].db.connection.total_changes  # noqa: B018
    assert bucketed_samples(archive.db, "e1", 0, 100, 5)["total_samples"] == 20
