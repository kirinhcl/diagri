"""Whole ticks run, and a watering ends on time, while a result package is being built."""

import asyncio
import sys
import threading
import zipfile
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from e2e_support import STAGE, World, local

from growbridge.archive import snapshot as snapshots
from growbridge.config import Settings
from growbridge.dataset import build
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.export import bundle
from growbridge.export.service import ExportService, ExportSources
from growbridge.sim.clock import FakeClock

TICKS_REQUIRED = 3
STUCK_SECONDS = 5.0  # a step that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0
PUMP_SECONDS = 0.1
STEPS = [(build, "sample_rows"), (bundle, "spreadsheet_copy"), (zipfile.ZipFile, "write")]
STEP_NAMES = ["reading the samples", "the spreadsheet copy", "writing the zip"]


class Held:
    """Calls of a function wait until the loop releases them."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = True

    def wait(self) -> None:
        self.entered.set()
        self.released_in_time &= self.release.wait(STUCK_SECONDS)


@pytest.fixture
def hold(monkeypatch):
    made = []

    def install(owner, name):
        held, real = Held(), getattr(owner, name)

        def waits(*args, **kwargs):
            held.wait()
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, waits)
        made.append(held)
        return held

    yield install
    for held in made:
        held.release.set()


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


async def _frozen_round(world) -> tuple:
    """A running stage with a few samples, frozen, and the service that exports its round."""
    runtime = await world.boot()
    _, round_id = await world.approved_stage(runtime)
    started = runtime.workflow.stage(STAGE).started_at
    for _ in range(TICKS_REQUIRED):
        await world.beat(runtime)
    experiment = runtime.workflow.stage(STAGE).experiment_id
    window = (started, world.clock.now(), 60, 120)
    frozen = snapshots.freeze(runtime.archive, experiment, world.clock, *window, min_coverage=0.0)
    runtime.workflow.store.update_round(round_id, snapshot_id=frozen.id)
    sources = ExportSources(
        workflow=runtime.workflow,
        archive=runtime.archive,
        runner=None,
        holdout=None,
        pseudonym=Pseudonymizer(b"k" * 32),
        software_version="test",
        max_run_output_bytes=10**6,
    )
    service = ExportService(sources, 10**9, world.settings.data_dir / "export" / "tmp")
    return runtime, service, round_id


async def _until_entered(held, running: asyncio.Task) -> None:
    async with asyncio.timeout(TEST_SECONDS):
        while not held.entered.is_set() and not running.done():
            await asyncio.sleep(0.001)
    assert held.entered.is_set(), "the held step never ran"


@pytest.mark.parametrize(("owner", "name"), STEPS, ids=STEP_NAMES)
async def test_ticks_and_a_watering_go_on_while_a_package_is_built(world, hold, owner, name):
    runtime, service, round_id = await _frozen_round(world)
    experiment = runtime.workflow.stage(STAGE).experiment_id
    held = hold(owner, name)
    export = asyncio.create_task(asyncio.to_thread(service.round_zip, round_id, "en"))
    await _until_entered(held, export)

    for _ in range(TICKS_REQUIRED):  # whole ticks, each of which stores a new sample
        before = len(runtime.archive.samples(experiment))
        world.clock.advance(1)
        await runtime.bridge.request("getDevSta")
        await asyncio.wait_for(runtime.tick(), TEST_SECONDS)
        assert len(runtime.archive.samples(experiment)) > before
    assert runtime.failing == set()
    world.sim.commands.clear()
    await asyncio.wait_for(runtime.bridge.pump(PUMP_SECONDS), TEST_SECONDS)
    writes = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    assert [params["O4"]["mOnOff"] for params in writes if "O4" in params] == [1, 0]
    assert not held.release.is_set()

    held.release.set()
    result = await asyncio.wait_for(export, TEST_SECONDS)
    assert held.released_in_time, "the event loop waited for the held step"
    with result.file, zipfile.ZipFile(result.file) as zipped:
        assert "README.md" in zipped.namelist()
