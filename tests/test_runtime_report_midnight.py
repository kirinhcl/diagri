"""The daily report credits the reading taken before midnight with the first minutes of the day."""

import sys
from datetime import date
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, World, local

from growbridge import runtime_report
from growbridge.archive.models import SampleRecord
from growbridge.config import Settings
from growbridge.observer.metrics import day_bounds
from growbridge.sim.clock import FakeClock

DAY = date(2027, 1, 20)  # after the stage's start, so only the samples below fall on it
INTERVAL = 60  # the sheet samples once a minute and allows a gap of GAP seconds
GAP = 120
PPFD = 500.0


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        pump_cooldown_seconds=0,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def running(world):
    runtime = await world.boot(channels={})
    await world.approved_stage(runtime)
    return runtime


def bounds(runtime) -> tuple[float, float]:
    return day_bounds(DAY, runtime.settings.report_timezone)


def store(runtime, at: float, received_after: float = 0.0) -> None:
    stage = runtime.workflow.stage(STAGE)
    runtime.archive.append_sample(
        SampleRecord(
            id=f"midnight-{at}",
            experiment_id=stage.experiment_id,
            stage_id=STAGE,
            device_id="SIMULATED",
            captured_at=at,
            received_at=at + received_after,
            clock_synced=True,
            data={"sensor": {"ppfd": PPFD}},
        )
    )


def store_from(runtime, first: float, end: float) -> None:
    """A sample a minute from ``first`` until ``end``."""
    at = first
    while at < end:
        store(runtime, at)
        at += INTERVAL


async def report(runtime) -> list[str]:
    text = await runtime_report.report_text(runtime, runtime.workflow.stage(STAGE), DAY)
    return text.splitlines()


async def test_full_day_of_samples_reads_complete(running):
    start, end = bounds(running)
    store_from(running, start - 30, end)  # samples at half past each minute, none at midnight

    lines = await report(running)

    assert "Data coverage: 100.0%" in lines
    assert not any(line.startswith("- gap") for line in lines)
    assert "- DLI: 43.20 mol/m2/d" in lines  # 500 umol for 86400 s, not a partial sum


async def test_reading_captured_before_midnight_but_received_after_is_carried(running):
    start, _ = bounds(running)
    store(running, start - 30, received_after=45)

    assert "Data coverage: 0.1%" in await report(running)  # held until 90 s after midnight


async def test_reading_before_midnight_is_held_no_longer_than_the_gap(running):
    start, end = bounds(running)
    store(running, start - 30)
    store_from(running, start + 3600, end)

    lines = await report(running)

    # 90 s carried, then nothing until 01:00: 82890 of 86400 s
    assert "Data coverage: 95.9%" in lines
    assert any("partial sum: PPFD measured for 95.9% of the day" in line for line in lines)


@pytest.mark.parametrize("age", [GAP, GAP + 1, 3600])
async def test_reading_as_old_as_the_gap_is_not_carried(running, age):
    start, _ = bounds(running)
    store(running, start - age)

    lines = await report(running)

    assert "Data coverage: 0.0%" in lines
    assert not any(line.startswith(("- ppfd", "- DLI")) for line in lines)


async def test_day_the_samples_began_on_stays_partial(running):
    start, end = bounds(running)
    store_from(running, start + 43200, end)

    lines = await report(running)

    assert "Data coverage: 50.0%" in lines
    assert any("partial sum: PPFD measured for 50.0% of the day" in line for line in lines)
