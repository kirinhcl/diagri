"""Freeze the inputs of one analysis (architecture doc §11.1, §11.3).

A snapshot is a directory of JSON-lines files plus a manifest holding every file's SHA-256.
Late additions never change a snapshot; freezing again writes a new version.

A long stage takes many seconds to read and write, and the executor tick shares the event loop
with the model roles. A freeze therefore has two steps. The files are prepared in a thread, from
one read transaction on a connection of its own, one sample at a time: a million samples held at
once would stop the loop from the thread too, through the garbage collector. Then the snapshot is
registered on the loop, in one small transaction. Until that commits there is no snapshot: a
folder or sample ids left by a crash belong to nothing.
"""

import asyncio
import hashlib
import json
import shutil
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

from growbridge.archive.clock import Clock
from growbridge.archive.ids import CHUNK_BYTES, canonical_json, file_digest, new_id
from growbridge.archive.models import ManualMeasurement, Model, SampleRecord, Snapshot
from growbridge.archive.store import Archive
from growbridge.ports import ActionKey, Denied
from growbridge.vocab import Catalog, packaged_catalog

MANIFEST = "manifest.json"
CATALOG_FILE = "catalog.json"
NOT_ARCHIVED = "actions_not_archived"  # in the manifest, only when there were any: request ids
NOT_ARCHIVED_KEYS = "actions_not_archived_keys"  # the same actions, each with its ``created_at``
NOT_COMPARED = "actions_not_fully_compared"  # likewise: true, or not there
STOP_CHECK_ROWS = 1000  # how many rows a thread may still handle after its caller was cancelled
SAMPLE_ID_BATCH = 2000  # sample ids per transaction: the most the loop waits for the archive

T = TypeVar("T")


# --- work in a thread ---------------------------------------------------------------------------


class Stopped(Exception):
    """The coroutine that started this work is gone; nobody sees this."""


def until_stopped(rows: Iterable[T], stop: threading.Event) -> Iterator[T]:
    """``rows``, given up soon after ``stop`` is set: stopping the service waits for its threads."""
    for index, row in enumerate(rows):
        if index % STOP_CHECK_ROWS == 0 and stop.is_set():
            raise Stopped
        yield row


async def in_thread(work: Callable[[threading.Event], T]) -> T:
    """``work(stop)`` in a thread; ``stop`` is set when the caller is cancelled meanwhile. Other
    coroutines run until it returns, so what the caller checked before must be checked again."""
    stop = threading.Event()
    try:
        return await asyncio.to_thread(work, stop)
    except BaseException:
        stop.set()
        raise


# --- reading a window ---------------------------------------------------------------------------


def _sample_time(sample: SampleRecord) -> float:
    return sample.captured_at if sample.captured_at is not None else sample.received_at


def _is_valid(sample: SampleRecord) -> bool:
    """Counts toward coverage: a trusted-time, usable, planned sample."""
    return sample.clock_synced and sample.quality == "ok" and sample.source == "planned"


def coverage_of(
    times: list[float], start: float, end: float, expected_interval: float, max_gap: float
) -> tuple[float, tuple[tuple[float, float], ...]]:
    """Valid duration over window duration, and the stretches with no valid data.

    Two neighbouring samples no further apart than ``max_gap`` cover the time between them. After
    a longer silence the earlier sample is only credited ``expected_interval``.
    """
    if not times:
        return 0.0, ((start, end),)
    covered = 0.0
    gaps: list[tuple[float, float]] = []
    previous, from_sample = start, False
    for at in [*sorted(times), end]:
        span = at - previous
        if span <= max_gap:
            covered += span
        else:
            credit = min(expected_interval, span) if from_sample else 0.0
            covered += credit
            gaps.append((previous + credit, at))
        previous, from_sample = at, True
    return covered / (end - start), tuple(gaps)


def _check_window(start: float, end: float) -> None:
    if end <= start:
        raise ValueError("snapshot window must have end > start")


def _collect(
    archive: Archive,
    experiment_id: str,
    start: float,
    end: float,
    measurement_filter: Callable[[ManualMeasurement], bool] | None,
    schedule: Sequence[Model] | None = None,
    measurement_grace: float = 0.0,
) -> tuple[dict[str, list], int]:
    """The rows of each file but the samples', and how many measurements the filter left out.

    Manual measurements count up to ``measurement_grace`` seconds after ``end`` (one taken when
    the stage ends, a harvest weight say, is recorded a little later). With a ``schedule`` (the
    manual task occurrences the run sheet plans in the window) the snapshot also holds it and
    the task records of those occurrences."""
    measured = [
        m
        for m in archive.measurements(experiment_id, include_corrected=True)
        if start <= m.measured_at <= end + measurement_grace
    ]
    kept = [m for m in measured if measurement_filter is None or measurement_filter(m)]
    data = {
        "actions": [a for a in archive.actions(experiment_id) if start <= a.created_at <= end],
        "measurements": kept,
        "interventions": [
            i for i in archive.interventions(experiment_id) if start <= i["at"] <= end
        ],
        "frozen_periods": list(archive.frozen_periods(start, end)),
    }
    if schedule is not None:
        data["manual_tasks"] = list(schedule)
        data["task_records"] = list(archive.task_records(experiment_id, start, end))
    return data, len(measured) - len(kept)


# --- preparing the files --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Request:
    """What to freeze: the arguments of ``freeze``, in their order."""

    experiment_id: str
    start: float
    end: float
    expected_interval: float
    max_gap: float
    min_coverage: float = 0.9
    measurement_filter: Callable[[ManualMeasurement], bool] | None = None
    schedule: Sequence[Model] | None = None
    measurement_grace: float = 0.0
    declared: Collection[str] = ()
    catalog: Catalog | None = None


@dataclass(frozen=True)
class _Prepared:
    """The files of a snapshot that is not registered yet."""

    created_at: float
    coverage: float
    gaps: tuple[tuple[float, float], ...]
    files: dict[str, str]
    excluded: int
    sample_ids: list[str]
    measurement_ids: list[str]
    measurement_seq: int  # the last measurement recorded before these files were read

    def batches(self) -> Iterator[list[str]]:
        for start in range(0, len(self.sample_ids), SAMPLE_ID_BATCH):
            yield self.sample_ids[start : start + SAMPLE_ID_BATCH]


@dataclass
class _Scan:
    """What the pass over the samples leaves in memory."""

    times: list[float] = field(default_factory=list)  # of the trusted samples
    ids: list[str] = field(default_factory=list)
    names: set[str] = field(default_factory=set)  # the sensors read
    files: dict[str, str] = field(default_factory=dict)


class _RowFile:
    """A JSON-lines file written row by row, with the digest of what was written."""

    def __init__(self, handle: BinaryIO):
        self.handle = handle
        self.digest = hashlib.sha256()

    def write(self, row: dict[str, Any]) -> None:
        line = (canonical_json(row) + "\n").encode("utf-8")
        self.handle.write(line)
        self.digest.update(line)


def _write_samples(
    view: Archive, directory: Path, request: _Request, stop: threading.Event
) -> _Scan:
    """Trusted samples go to ``samples.jsonl``, the rest to ``samples_untrusted.jsonl``."""
    scan = _Scan()
    trusted, untrusted = directory / "samples.jsonl", directory / "samples_untrusted.jsonl"
    rows = view.iter_samples(request.experiment_id, request.start, request.end)
    with open(trusted, "wb", CHUNK_BYTES) as first, open(untrusted, "wb", CHUNK_BYTES) as second:
        good, rest = _RowFile(first), _RowFile(second)
        for sample in until_stopped(rows, stop):
            valid = _is_valid(sample)
            (good if valid else rest).write(sample.model_dump(mode="json"))
            if valid:
                scan.times.append(_sample_time(sample))
            scan.ids.append(sample.id)
            sensor = sample.data.get("sensor")
            if isinstance(sensor, dict):
                scan.names.update(sensor)
    scan.files = {
        trusted.name: good.digest.hexdigest(),
        untrusted.name: rest.digest.hexdigest(),
    }
    return scan


def _write_files(directory: Path, data: dict[str, list]) -> dict[str, str]:
    files = {}
    for name, items in data.items():
        rows = [i if isinstance(i, dict) else i.model_dump(mode="json") for i in items]
        path = directory / f"{name}.jsonl"
        path.write_text("".join(canonical_json(row) + "\n" for row in rows), encoding="utf-8")
        files[path.name] = file_digest(path)
    return files


def _write_catalog(directory: Path, catalog: Catalog, names: Collection[str]) -> dict[str, str]:
    path = directory / CATALOG_FILE
    path.write_text(canonical_json(catalog.snapshot_record(set(names))), encoding="utf-8")
    return {path.name: file_digest(path)}


def _directory(archive: Archive, snapshot_id: str) -> Path:
    return archive.root / "snapshots" / snapshot_id


def _discard(directory: Path) -> None:
    """Remove the files of a snapshot that will not be registered (twice does no harm)."""
    shutil.rmtree(directory, ignore_errors=True)


def _prepare(
    archive: Archive,
    clock: Clock,
    request: _Request,
    directory: Path,
    stop: threading.Event,
    opened: Callable[[], None] = lambda: None,
) -> _Prepared:
    """Write every file but the manifest, all from one point in time; on an error, leave none.

    ``created_at`` is taken just before that point, never after it: a manual task is judged at
    ``created_at``, and one recorded in between would count as missed though it was done.
    ``opened()`` is called once that point is fixed."""
    created_at = clock.now()
    window = (request.experiment_id, request.start, request.end)
    limits = (request.expected_interval, request.max_gap)
    try:
        with archive.at_one_time() as view:
            opened()
            directory.mkdir(parents=True)
            scan = _write_samples(view, directory, request, stop)
            coverage, gaps = coverage_of(scan.times, request.start, request.end, *limits)
            data, excluded = _collect(
                view,
                *window,
                request.measurement_filter,
                request.schedule,
                request.measurement_grace,
            )
            seq = view.last_measurement_seq()
        measured = data["measurements"]
        # every variable name the records use: declared, measured, or a sensor key
        names = {*request.declared, *(m.metric for m in measured), *scan.names}
        catalog = request.catalog or packaged_catalog()
        files = {
            **scan.files,
            **_write_files(directory, data),
            **_write_catalog(directory, catalog, names),
        }
    except BaseException:
        _discard(directory)
        raise
    return _Prepared(
        created_at, coverage, gaps, files, excluded, scan.ids, [m.id for m in measured], seq
    )


# --- registering ----------------------------------------------------------------------------------


def _require_synced(clock: Clock) -> None:
    if not clock.synced:
        raise Denied(
            "clock_unsynced",
            "the clock is not synchronised; data cannot be frozen",
            reason="clock_unsynced",
            params={},
        )


def _in_order(missing: Collection[ActionKey]) -> list[ActionKey]:
    """By request id, then time. A key without a time (the action's record could not be read when
    the freeze asked) is left out when the same request id is also there with one: it is the same
    action, read at another moment."""
    timed = {key.request_id for key in missing if key.created_at is not None}
    kept = [k for k in missing if k.created_at is not None or k.request_id not in timed]
    return sorted(kept, key=lambda k: (k.request_id, k.created_at or 0))


def _register(
    archive: Archive,
    clock: Clock,
    request: _Request,
    directory: Path,
    prepared: _Prepared,
    missing: Collection[ActionKey] = (),
    compared: bool = True,
) -> Snapshot:
    """Make the prepared files a snapshot, in one transaction. A measurement corrected since they
    were read marks it invalid at once, as a correction right after a freeze does. ``missing``:
    the actions whose latest record the files may lack; the manifest names them, and says so when
    not all were ``compared``."""
    _require_synced(clock)
    with archive.db.transaction():
        fields: dict[str, Any] = {
            "id": directory.name,
            "experiment_id": request.experiment_id,
            "version": len(archive.snapshots(request.experiment_id)) + 1,
            "created_at": prepared.created_at,
            "complete": prepared.coverage >= request.min_coverage,
            "coverage": prepared.coverage,
            "gaps": [list(gap) for gap in prepared.gaps],
            "files": prepared.files,
        }
        extra = {
            "window": [request.start, request.end],
            "measurement_grace_seconds": request.measurement_grace,
            "min_coverage": request.min_coverage,
            "measurements_excluded": prepared.excluded,
        }
        if request.schedule is not None:  # the manual tasks are judged with the records of then
            extra["manual_tasks_judged_at"] = prepared.created_at
        if missing:
            keys = _in_order(missing)
            extra[NOT_ARCHIVED] = [key.request_id for key in keys]
            extra[NOT_ARCHIVED_KEYS] = [key._asdict() for key in keys]
        if not compared:
            extra[NOT_COMPARED] = True
        manifest = directory / MANIFEST
        manifest.write_text(canonical_json({**fields, **extra}), encoding="utf-8")
        snapshot = Snapshot(**fields, manifest_sha256=file_digest(manifest))
        archive.save_snapshot(snapshot, prepared.measurement_ids)
        for corrected in archive.corrected_after(prepared.measurement_seq):
            archive.mark_dependents_invalid(corrected)
    return snapshot


def freeze(
    archive: Archive,
    experiment_id: str,
    clock: Clock,
    start: float,
    end: float,
    expected_interval: float,
    max_gap: float,
    min_coverage: float = 0.9,
    measurement_filter: Callable[[ManualMeasurement], bool] | None = None,
    schedule: Sequence[Model] | None = None,
    measurement_grace: float = 0.0,
    declared: Collection[str] = (),
    catalog: Catalog | None = None,
) -> Snapshot:
    """Freeze the window. Trusted samples (synced, ok, planned) go to ``samples.jsonl``, the
    rest to ``samples_untrusted.jsonl``; ``measurement_filter`` returning False leaves a
    measurement out (the count is recorded in the manifest).

    It blocks until everything is written: a coroutine uses ``freeze_in_thread``."""
    _require_synced(clock)
    _check_window(start, end)
    request = _Request(
        experiment_id,
        start,
        end,
        expected_interval,
        max_gap,
        min_coverage,
        measurement_filter,
        schedule,
        measurement_grace,
        declared,
        catalog,
    )
    directory = _directory(archive, new_id("snap"))
    prepared = _prepare(archive, clock, request, directory, threading.Event())
    try:
        for batch in prepared.batches():
            archive.add_snapshot_samples(directory.name, batch)
        return _register(archive, clock, request, directory, prepared)
    except BaseException:
        _discard(directory)
        raise


async def freeze_in_thread(
    archive: Archive,
    experiment_id: str,
    clock: Clock,
    start: float,
    end: float,
    *limits: Any,
    admit: Callable[[Path], None],
    missing: Callable[[], Collection[ActionKey]] = tuple,
    compared: Callable[[], bool] = lambda: True,
    **options: Any,
) -> Snapshot:
    """``freeze`` for coroutines, with the same arguments: the event loop keeps running.

    Other coroutines run meanwhile. ``admit(directory)`` is called on the loop when the files are
    ready, and nothing gives way between it and the registration: there the caller checks again
    whatever must still hold, and refuses by raising. Then, and when the call is cancelled or
    anything fails, no snapshot is registered and its folder is removed.

    ``missing()`` gives the actions whose records the archive lacks now. It is asked, always on
    the loop, before the files are read, right after their point in time is fixed, and at the
    registration, and the manifest names every answer: a record written in between is in the
    archive by then, but not in the files. ``compared()`` tells, at the first and the last of
    these moments, whether ``missing()`` knows of all; if not, the manifest says so."""
    _require_synced(clock)
    _check_window(start, end)
    lacking, whole = set(missing()), compared()
    request = _Request(experiment_id, start, end, *limits, **options)
    directory = _directory(archive, new_id("snap"))
    written = threading.Event()
    loop = asyncio.get_running_loop()

    def opened() -> None:
        # Called in the thread; the loop asks before it takes the result. Only when the thread is
        # done at once, on Python 3.13 and later, can the await return without yielding, and the
        # loop asks later. That does no harm: nothing else ran since the first answer.
        loop.call_soon_threadsafe(lambda: lacking.update(missing()))

    def prepare(stop: threading.Event) -> _Prepared:
        prepared = _prepare(archive, clock, request, directory, stop, opened)
        # Cancelled at this very moment: this thread sets ``written`` and then looks at ``stop``,
        # the coroutine sets ``stop`` and then looks at ``written``, so one of them removes it.
        written.set()
        if stop.is_set():
            _discard(directory)
        return prepared

    try:
        prepared = await in_thread(prepare)
        for batch in prepared.batches():  # a thread each: the loop gets its turn at the archive
            await asyncio.to_thread(archive.add_snapshot_samples, directory.name, batch)
        admit(directory)
        lacking.update(missing())
        whole = compared() and whole
        return _register(archive, clock, request, directory, prepared, lacking, whole)
    except BaseException:
        if written.is_set():
            _discard(directory)
        raise


# --- looking at a window --------------------------------------------------------------------------


def outside_window(
    archive: Archive,
    experiment_id: str,
    start: float,
    end: float,
    measurement_grace: float = 0.0,
    measurement_filter: Callable[[ManualMeasurement], bool] | None = None,
) -> list[dict[str, Any]]:
    """The experiment's measurements a freeze of this window leaves out by their time, oldest
    first. Ones the filter leaves out (held-out outcomes) are not described at all."""
    last = end + measurement_grace
    return [
        {"id": m.id, "metric": m.metric, "measured_at": m.measured_at}
        for m in sorted(
            archive.measurements(experiment_id, include_corrected=True),
            key=lambda m: m.measured_at,
        )
        if not start <= m.measured_at <= last
        and (measurement_filter is None or measurement_filter(m))
    ]


MAX_CHANNELS = 30
MAX_LISTED_GAPS = 5


@dataclass
class _Stats:
    """Count, range and mean of values seen one at a time."""

    n: int = 0
    low: float = 0.0
    high: float = 0.0
    total: float = 0.0

    def add(self, value: float) -> None:
        self.low = min(self.low, value) if self.n else value
        self.high = max(self.high, value) if self.n else value
        self.n += 1
        self.total += value

    def record(self) -> dict[str, float | int]:
        mean = round(self.total / self.n, 6)
        return {"n": self.n, "min": self.low, "max": self.high, "mean": mean}


def _stats(values: Iterable[float]) -> dict[str, float | int]:
    stats = _Stats()
    for value in values:
        stats.add(value)
    return stats.record()


def _numbers(data: dict[str, Any], prefix: str = "") -> list[tuple[str, float]]:
    """Numeric leaves of a device reading (booleans are not numbers here), nested keys joined
    with dots (``light.level``)."""
    found = []
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            found.extend(_numbers(value, f"{name}."))
        elif isinstance(value, int | float) and not isinstance(value, bool):
            found.append((name, float(value)))
    return found


def _channels(samples: Iterable[SampleRecord]) -> dict[str, dict]:
    """Numeric readings per data key; the samples are taken one at a time."""
    found: dict[str, _Stats] = {}
    for sample in samples:
        for key, value in _numbers(sample.data):
            found.setdefault(key, _Stats()).add(value)
    return {key: found[key].record() for key in sorted(found)[:MAX_CHANNELS]}


def _count(counted: dict[str, int], item: str) -> None:
    counted[item] = counted.get(item, 0) + 1


def _counts(items: Iterable[str]) -> dict[str, int]:
    counted: dict[str, int] = {}
    for item in items:
        _count(counted, item)
    return counted


@dataclass(frozen=True)
class SampleSummary:
    """The part of ``preview`` that reads every sample of the window."""

    coverage: float
    gaps: tuple[tuple[float, float], ...]
    samples: dict[str, Any]


def sample_summary(
    archive: Archive,
    experiment_id: str,
    start: float,
    end: float,
    expected_interval: float,
    max_gap: float,
    stop: threading.Event,
) -> SampleSummary:
    """Coverage, counts and the numeric readings per data key of the window's samples."""
    _check_window(start, end)
    times: list[float] = []
    untrusted = unsynced = 0
    quality: dict[str, int] = {}
    source: dict[str, int] = {}

    def trusted(samples: Iterable[SampleRecord]) -> Iterator[SampleRecord]:
        """The trusted samples; the others are counted on the way."""
        nonlocal untrusted, unsynced
        for sample in samples:
            if _is_valid(sample):
                times.append(_sample_time(sample))
                yield sample
                continue
            untrusted += 1
            unsynced += not sample.clock_synced
            if sample.quality != "ok":
                _count(quality, sample.quality)
            if sample.source != "planned":
                _count(source, sample.source)

    with archive.at_one_time() as view:
        rows = view.iter_samples(experiment_id, start, end)
        channels = _channels(trusted(until_stopped(rows, stop)))
        coverage, gaps = coverage_of(times, start, end, expected_interval, max_gap)
    summary = {
        "trusted": len(times),
        "untrusted": untrusted,
        "untrusted_reasons": {"clock_unsynced": unsynced, "quality": quality, "source": source},
        "channels": channels,
    }
    return SampleSummary(coverage, gaps, summary)


async def sample_summary_in_thread(
    archive: Archive, experiment_id: str, *limits: float
) -> SampleSummary:
    """``sample_summary`` for coroutines: a long stage takes seconds to read."""
    return await in_thread(lambda stop: sample_summary(archive, experiment_id, *limits, stop))


def preview(
    archive: Archive,
    experiment_id: str,
    start: float,
    end: float,
    expected_interval: float,
    max_gap: float,
    min_coverage: float = 0.9,
    measurement_filter: Callable[[ManualMeasurement], bool] | None = None,
    measurement_grace: float = 0.0,
    catalog: Catalog | None = None,
    samples: SampleSummary | None = None,
) -> dict[str, Any]:
    """What ``freeze`` would see in the window, summarised; writes nothing.

    Measurements the filter leaves out (held-out outcomes) are only counted, never described.
    A coroutine passes ``samples`` from ``sample_summary_in_thread``; the rest is quick to read.
    """
    if samples is None:
        limits = (start, end, expected_interval, max_gap)
        samples = sample_summary(archive, experiment_id, *limits, threading.Event())
    data, excluded = _collect(
        archive, experiment_id, start, end, measurement_filter, None, measurement_grace
    )
    coverage, gaps = samples.coverage, samples.gaps
    catalog = catalog or packaged_catalog()
    by_metric: dict[str, list[ManualMeasurement]] = {}
    for m in data["measurements"]:
        by_metric.setdefault(catalog.canonical(m.metric) or m.metric, []).append(m)
    return {
        "window": [start, end],
        "expected_interval_seconds": expected_interval,
        "max_gap_seconds": max_gap,
        "coverage": round(coverage, 6),
        "would_be_complete": coverage >= min_coverage,
        "min_coverage": min_coverage,
        "gap_count": len(gaps),
        "longest_gap_seconds": max((b - a for a, b in gaps), default=0.0),
        "gaps": [list(gap) for gap in gaps[:MAX_LISTED_GAPS]],
        "samples": samples.samples,
        "measurements": {
            metric: {
                **_stats(m.value for m in items),
                "units": sorted({m.unit for m in items}),
                "plants": len({m.plant_id for m in items}),
                "corrections": sum(m.corrects is not None for m in items),
            }
            for metric, items in sorted(by_metric.items())
        },
        "measurements_withheld": excluded,
        "actions": _counts(a.state.value for a in data["actions"]),
        "interventions": len(data["interventions"]),
    }


def load(archive: Archive, snapshot_id: str) -> Snapshot:
    found = archive.snapshot(snapshot_id)
    if found is None:
        raise KeyError(snapshot_id)
    return found


def actions_not_archived(archive: Archive, snapshot_id: str) -> tuple[str, ...]:
    """The actions the manifest says ``actions.jsonl`` may lack the latest record of, one request
    id for each, also in manifests from before their times were kept."""
    return tuple(_manifest(archive, snapshot_id).get(NOT_ARCHIVED, ()))


def actions_compared(archive: Archive, snapshot_id: str) -> bool:
    """False when the manifest says that more actions may be missing than it names."""
    return not _manifest(archive, snapshot_id).get(NOT_COMPARED, False)


def _manifest(archive: Archive, snapshot_id: str) -> dict[str, Any]:
    manifest = _directory(archive, snapshot_id) / MANIFEST
    return json.loads(manifest.read_text(encoding="utf-8"))


def verify(archive: Archive, snapshot_id: str) -> bool:
    """True only when the manifest and every listed file still match their recorded digests."""
    found = archive.snapshot(snapshot_id)
    if found is None:
        return False
    directory = archive.root / "snapshots" / snapshot_id
    try:
        if file_digest(directory / MANIFEST) != found.manifest_sha256:
            return False
        listed = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))["files"]
        if listed != found.files:
            return False
        return all(file_digest(directory / name) == digest for name, digest in listed.items())
    except (OSError, ValueError, KeyError):
        return False


async def verify_in_thread(archive: Archive, snapshot_id: str) -> bool:
    """``verify`` for coroutines: hashing a large snapshot takes a while, and the executor tick
    shares the event loop. ``Database`` locks each read, so the thread may read the snapshot row.

    Other coroutines run meanwhile: whatever the caller checked before (the task, the round, a
    correction or a holdout) must be checked again before it is relied on.
    """
    return await asyncio.to_thread(verify, archive, snapshot_id)
