"""The runtime's tick keeps running while the samples of a chart are read, and what happens to the
readings cache and to the caller's rights while a read is under way."""

import asyncio
import threading
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio
from workbench_support import LAN_HOST, LAN_PORT, SECRET, Bench

from growbridge.api import create_app
from growbridge.archive import readings
from growbridge.archive.models import SampleRecord
from growbridge.ports import Actor
from growbridge.runtime import build_runtime
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol, treated_run_sheet
from growbridge.workbench.reads import ReadingsCache
from growbridge.workflow.states import StageState

TICKS_REQUIRED = 3
STUCK_SECONDS = 5.0  # a read that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0
LAN_URL = f"http://{LAN_HOST}:{LAN_PORT}"
STAGE_CHART = "/wb/stages/stage-1/readings"
ENVIRONMENT = "/wb/environment"


class SlowRead:
    """A chart's first row waits, on whatever thread reads it, until it is released."""

    def __init__(self, real):
        self.real = real
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = True

    def __call__(self, row):
        if not self.entered.is_set():
            self.entered.set()
            self.released_in_time = self.release.wait(STUCK_SECONDS)
        return self.real(row)

    async def reached(self):
        while not self.entered.is_set():
            await asyncio.sleep(0.001)


@pytest.fixture
def slow(monkeypatch):
    read = SlowRead(readings._sample)
    monkeypatch.setattr(readings, "_sample", read)
    yield read
    read.release.set()


@asynccontextmanager
async def signed_in(app, name="alice"):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=LAN_URL) as client:
        headers = {"Origin": LAN_URL, "x-growbridge-ui": "1"}
        body = {"name": name, "secret": SECRET}
        assert (await client.post("/wb/login", json=body, headers=headers)).status_code == 200
        yield client


async def _while_held(slow, request, meanwhile):
    """The answer to ``request``; ``meanwhile`` runs while its read is held."""
    running = asyncio.create_task(request)
    try:
        await asyncio.wait_for(slow.reached(), TEST_SECONDS)
        await meanwhile()
    finally:
        slow.release.set()
    response = await asyncio.wait_for(running, TEST_SECONDS)
    assert slow.released_in_time, "the event loop waited for the read"
    return response


def _sample(archive, experiment_id, at, name="a"):
    archive.append_sample(
        SampleRecord(
            id=name,
            experiment_id=experiment_id,
            stage_id=None,
            device_id="d1",
            captured_at=at,
            received_at=at,
            clock_synced=True,
            data={"sensor": {"temp": 22.5}},
        )
    )


def _stamps(response):
    body = response.json()
    return [s["timestamp"] for s in body.get("readings", body)["samples"]]


# --- the tick -----------------------------------------------------------------------------------


@pytest_asyncio.fixture
async def runtime(settings):
    update = {"auto_research": True, "lan_hosts": [LAN_HOST], "lan_port": LAN_PORT}
    instance = build_runtime(
        settings.model_copy(update=update), lambda _: SimulatedTransport(), FakeClock()
    )
    await instance.start()
    yield instance
    await instance.stop()


def _stage_with_a_sample(runtime) -> None:
    flow = runtime.workflow
    operator = Actor(kind="operator", id="alice", reauth_at=runtime.clock.now())
    project = flow.create_project("light series", operator)
    protocol = make_protocol(project_id=project)
    flow.save_protocol(protocol, operator)
    round_id = flow.create_round(project, protocol.id, operator)
    sheet = treated_run_sheet(project_id=project, protocol_id=protocol.id)
    flow.submit_run_sheet(round_id, sheet, operator)
    flow.store.update_stage(flow.store.find_stage("stage-1"), started_at=START - 100)
    _sample(runtime.archive, sheet.experiment_id, START - 50)


@pytest.mark.parametrize("path", [STAGE_CHART, ENVIRONMENT])
async def test_ticks_run_while_a_chart_is_read(runtime, slow, path):
    _stage_with_a_sample(runtime)
    runtime.operators.add("alice", SECRET)
    app = create_app(runtime.settings, bridge=runtime.bridge, workbench=runtime.workbench())

    async def ticks():
        for _ in range(TICKS_REQUIRED):
            await asyncio.wait_for(runtime.tick(), TEST_SECONDS)

    async with signed_in(app) as client:
        response = await _while_held(slow, client.get(path), ticks)

    assert response.status_code == 200
    assert START - 50 in _stamps(response)


# --- what changes during a read -----------------------------------------------------------------


async def test_a_stage_that_ends_during_a_read_is_read_again(bench, slow):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), started_at=100.0)
    for name, at in (("a", 150.0), ("b", 250.0)):
        _sample(bench.archive, "experiment-stage-1", at, name)
    bench.clock.wall = 300.0

    async def end():
        store.update_stage(store.find_stage("stage-1"), state=StageState.ENDED, state_at=200.0)

    async with signed_in(bench.app) as client:
        asked_before = await _while_held(slow, client.get(STAGE_CHART), end)
        asked_after = await client.get(STAGE_CHART)

    assert _stamps(asked_before) == [150, 250]  # up to when it was asked
    assert _stamps(asked_after) == [150]  # the finished window, not the one just read


@pytest.fixture
def shared_bench(tmp_path):
    instance = Bench(tmp_path, multi_user=True)
    instance.operators.add("bob", SECRET)
    instance.lock("bob")
    yield instance
    instance.db.close()


async def test_a_caller_who_loses_the_greenhouse_during_a_read_is_refused(shared_bench, slow):
    bench = shared_bench
    _sample(bench.archive, None, bench.clock.now())

    async def release():
        await bench.locks.release("gh-01", "bob", plants_removed=True)

    async with signed_in(bench.app, "bob") as client:
        response = await _while_held(slow, client.get(ENVIRONMENT), release)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "not_lock_holder"


async def test_a_caller_who_loses_the_stage_during_a_read_is_refused(
    shared_bench, slow, monkeypatch
):
    bench = shared_bench
    bench.pending_as("bob")
    store = bench.workflow.store
    now = bench.clock.now()
    store.update_stage(store.find_stage("stage-1"), started_at=now - 100)
    _sample(bench.archive, "experiment-stage-1", now - 50)

    async def lose():
        monkeypatch.setattr(bench.access, "sees_stage", lambda actor, stage_id: False)

    async with signed_in(bench.app, "bob") as client:
        response = await _while_held(slow, client.get(STAGE_CHART), lose)
        unknown = await client.get("/wb/stages/stage-9/readings")

    assert response.status_code == unknown.status_code != 200
    assert response.json()["detail"]["code"] == unknown.json()["detail"]["code"]


# --- the cache ----------------------------------------------------------------------------------


class Reads:
    """Reads that wait for ``go``; the first ``failures`` of them fail."""

    def __init__(self, failures=0):
        self.started = 0
        self.failures = failures
        self.go = asyncio.Event()

    async def __call__(self):
        self.started += 1
        number = self.started
        await self.go.wait()
        if number <= self.failures:
            raise OSError("disk")
        return {"read": number}


async def _asking(cache, read):
    """Three callers of one key, each already waiting."""
    asking = [asyncio.create_task(cache.get(("s1",), read)) for _ in range(3)]
    for _ in range(5):
        await asyncio.sleep(0)
    return asking


async def _settled(asking):
    return await asyncio.wait_for(asyncio.gather(*asking, return_exceptions=True), TEST_SECONDS)


async def test_pages_that_ask_at_once_share_one_read():
    cache, read = ReadingsCache(FakeClock()), Reads()
    asking = await _asking(cache, read)
    other = asyncio.create_task(cache.get(("s2",), read))
    await asyncio.sleep(0)
    assert read.started == 2  # another stage does not wait for this one
    read.go.set()

    assert await _settled(asking) == [{"read": 1}] * 3
    assert await other == {"read": 2}


async def test_a_failed_read_is_not_kept_and_the_next_caller_reads():
    cache, read = ReadingsCache(FakeClock()), Reads(failures=1)
    asking = await _asking(cache, read)
    read.go.set()

    first, *others = await _settled(asking)

    assert isinstance(first, OSError)
    assert others == [{"read": 2}] * 2


async def test_a_cancelled_read_leaves_nobody_waiting():
    cache, read = ReadingsCache(FakeClock()), Reads()
    asking = await _asking(cache, read)
    asking[0].cancel()
    read.go.set()

    first, *others = await _settled(asking)

    assert isinstance(first, asyncio.CancelledError)
    assert others == [{"read": 2}] * 2


async def test_a_caller_who_leaves_while_waiting_does_not_stop_the_read():
    cache, read = ReadingsCache(FakeClock()), Reads()
    asking = await _asking(cache, read)
    asking[1].cancel()
    read.go.set()

    first, left, last = await _settled(asking)

    assert isinstance(left, asyncio.CancelledError)
    assert first == last == {"read": 1} and read.started == 1
