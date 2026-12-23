"""A long stage is exported a sample at a time: never held whole, and still in time order."""

import dataclasses
import random
import tracemalloc

import pytest
from dataset_support import build_fixture

from growbridge.archive.ids import canonical_json
from growbridge.archive.models import SampleRecord
from growbridge.dataset.build import dataset_tables
from growbridge.dataset.csvfmt import write_csv
from growbridge.dataset.rows_samples import sample_rows
from growbridge.dataset.schema import table
from growbridge.dataset.source import ExportRefused, SampleFile
from growbridge.sim.clock import START

MANY = 4000
PEAK_BYTES = 5_000_000  # held as rows, these samples take 33 MB


def _sample(number: int, **fields) -> SampleRecord:
    values = {
        "id": f"s-{number}",
        "experiment_id": "exp-1",
        "stage_id": "veg",
        "device_id": "dev",
        "captured_at": START + number,
        "received_at": START + number + 0.5,
        "clock_synced": True,
        "data": {
            "sensor": {"temp": 20.0 + number % 7, "humi": 55, "leafwet": 1.0},
            "light": {"on": 1, "level": 70, "mode": "auto"},
            "outlet": {f"O{n}": {"on": 1} for n in range(5)},
        },
    }
    return SampleRecord(**{**values, **fields})


def _file(path, samples) -> SampleFile:
    lines = (canonical_json(s.model_dump(mode="json")) + "\n" for s in samples)
    path.write_text("".join(lines), encoding="utf-8")
    return SampleFile(path)


def _inputs(archive, clock, monkeypatch, **files):
    inputs = build_fixture(archive, clock, monkeypatch)
    return dataclasses.replace(inputs, data=dataclasses.replace(inputs.data, **files))


def test_samples_filed_out_of_time_order_are_written_in_time_order(
    archive, clock, monkeypatch, tmp_path
):
    """The archive files a sample under its capture time, but the table shows the received time
    while the clock is not synchronised; equal times are ordered by sample id, as Python orders
    text. Ids and sensor names may hold any text, so characters are not bytes in the file."""
    rng = random.Random(3)
    # UTF-16 order would put the last before \uffee, an order without case would mix s and S
    names = ("s", "S", "é", "样本", "\uffee", "🌱")
    samples = [
        _sample(
            n,
            id=f"{names[n % len(names)]}-{n}",
            clock_synced=n % 3 == 0,
            received_at=START + rng.randrange(20),
            data={"sensor": {"temp": 20.0, "温度🌡": 21.5}, "light": {"level": n}},
        )
        for n in range(200)
    ]
    source = _file(tmp_path / "samples_untrusted.jsonl", samples)
    inputs = _inputs(archive, clock, monkeypatch, samples_untrusted=source)
    (tmp_path / "out").mkdir()

    built = dataset_tables(inputs, tmp_path / "out")

    rows = sample_rows(samples, inputs.round_number, inputs.catalog, inputs.data.frozen_periods)
    for name, expected in (
        ("sensor_readings_untrusted.csv", rows.sensor),
        ("device_states_untrusted.csv", rows.device),
    ):
        assert built.tables[name].read_bytes() == write_csv(table(name), expected), name


def test_memory_does_not_grow_with_the_number_of_samples(archive, clock, monkeypatch, tmp_path):
    source = _file(tmp_path / "samples.jsonl", (_sample(n) for n in range(MANY)))
    inputs = _inputs(archive, clock, monkeypatch, samples=source)
    (tmp_path / "out").mkdir()

    tracemalloc.start()
    try:
        built = dataset_tables(inputs, tmp_path / "out")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    with built.tables["sensor_readings.csv"].open("rb") as handle:
        assert sum(1 for _ in handle) == 3 * MANY + 1
    assert peak < PEAK_BYTES


@pytest.mark.parametrize(
    ("line", "message"),
    [("{", "samples.jsonl cannot be read"), ("{}", "samples.jsonl holds an invalid record")],
)
def test_a_sample_that_cannot_be_read_refuses_the_dataset(
    archive, clock, monkeypatch, tmp_path, line, message
):
    source = _file(tmp_path / "samples.jsonl", [_sample(1)])
    with source.path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    inputs = _inputs(archive, clock, monkeypatch, samples=source)
    (tmp_path / "out").mkdir()

    with pytest.raises(ExportRefused, match=message):
        dataset_tables(inputs, tmp_path / "out")
