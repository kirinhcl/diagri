"""08:00 with both switches on: the run sheet's automatic irrigation waters for 30 s by itself.

The real runtime ticks once a beat. The control service holds the pump on the event loop's own
clock, so ``quick_pump`` shortens that hold a thousandfold (the run still asks for 30 s and the
record says the pump ran 30 s), and can keep the pump on until the test lets it go. The run goes
on beside the tick: the runtime keeps ticking while the pump runs, and a stop ends a run in
flight while the bridge is still open, so the pump is switched off: the app's lifespan shutdown
(which uvicorn runs on SIGTERM and SIGINT) calls ``serve``'s hook before it stops the bridge.
"""

import asyncio

import pytest
from e2e_support import STAGE, local
from lifespan_support import run_lifespan

from growbridge.api import create_app
from growbridge.archive.models import ManualTask
from growbridge.config import Settings
from growbridge.irrigation_run import planned_request_id
from growbridge.ports import StageEvent, StageEventKind
from growbridge.runtime_auto import before_bridge_closes, stop_auto

EXPERIMENT = f"experiment-{STAGE}"
WATER = ManualTask(id="water-0800", kind="irrigation", at="08:00", seconds=30, automatic=True)
BEAT_LIMIT = 5.0  # real seconds: a beat returns well within this, whatever the pump does


@pytest.fixture
def settings(tmp_path):
    return Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,  # the first switch: the host may write to the device
        auto_irrigation=True,  # the second: it may start a planned pump run by itself
        max_pump_seconds=30,
        pump_cooldown_seconds=60,
    )


def quick_pump(runtime, monkeypatch, release: asyncio.Event | None = None) -> None:
    hold = runtime.control._hold

    async def quick(cycle, seconds):
        if release is not None:  # held until released, or until the run is ended (a stop)
            waits = [asyncio.ensure_future(release.wait()), asyncio.ensure_future(cycle.wait())]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
        held = await hold(cycle, seconds / 1000)
        return {**held, "ran_seconds": seconds} if held["ended_early"] is None else held

    monkeypatch.setattr(runtime.control, "_hold", quick)


def pump_writes(world) -> list[int]:
    writes = [c for c in world.sim.commands if c["method"] == "setConfigField"]
    return [c["params"]["O4"]["mOnOff"] for c in writes if "O4" in c["params"]]


async def until(condition, limit: float = BEAT_LIMIT) -> None:
    for _ in range(round(limit / 0.005)):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def beat(world, runtime, seconds: float = 60) -> None:
    await asyncio.wait_for(world.beat(runtime, seconds), BEAT_LIMIT)


async def at_0759(world, clock, monkeypatch, release=None):
    clock.wall = local("07:00")
    runtime = await world.boot(channels={})
    quick_pump(runtime, monkeypatch, release)
    await world.approved_stage(runtime, duration_seconds=2 * 86400, manual_tasks=(WATER,))
    for _ in range(59):
        await beat(world, runtime)
    assert clock.now() == local("07:59") and pump_writes(world) == []
    return runtime


async def test_automatic_irrigation_at_0800(world, clock, monkeypatch):
    runtime = await at_0759(world, clock, monkeypatch)

    await beat(world, runtime)
    await until(lambda: pump_writes(world) == [1, 0])

    for _ in range(30):
        await beat(world, runtime)
    assert pump_writes(world) == [1, 0]
    (record,) = runtime.archive.task_records(EXPERIMENT)
    assert (record.task_id, record.due_at) == ("water-0800", local("08:00"))
    assert (record.outcome, record.ran_seconds) == ("done", 30)
    assert record.operator == "system:auto-irrigation"
    first = planned_request_id(STAGE, "water-0800", local("08:00"), 1)
    assert record.irrigation_request_id == first
    assert runtime.workflow.stage(STAGE).state.value == "running"
    kinds = {alert.kind for alert in runtime.book.open()}
    assert not kinds & {"pump_unexpected", "auto_irrigation_missed", "tick_step", "run_health"}


async def test_the_runtime_keeps_ticking_while_the_pump_runs(world, clock, monkeypatch):
    release = asyncio.Event()
    runtime = await at_0759(world, clock, monkeypatch, release)
    await beat(world, runtime)
    await until(lambda: runtime.control.irrigating() and pump_writes(world) == [1])

    for _ in range(3):  # three minutes of beats while the pump is held on
        await beat(world, runtime)
        assert runtime.executor.heartbeat() == clock.monotonic()  # the executor stepped

    assert runtime.control.irrigating() and runtime.archive.task_records(EXPERIMENT) == ()
    release.set()
    await until(lambda: pump_writes(world) == [1, 0] and not runtime.control.irrigating())
    for _ in range(3):
        await beat(world, runtime)
    (record,) = runtime.archive.task_records(EXPERIMENT)
    assert record.outcome == "done"
    assert not {a.kind for a in runtime.book.open()} & {"run_health", "tick_step"}


async def test_a_stop_mid_run_switches_the_pump_off_before_the_bridge_closes(
    world, clock, monkeypatch
):
    runtime = await at_0759(world, clock, monkeypatch, asyncio.Event())  # never released
    await beat(world, runtime)
    await until(lambda: runtime.control.irrigating() and pump_writes(world) == [1])

    await asyncio.wait_for(stop_auto(runtime), BEAT_LIMIT)  # serve, before runtime.stop()

    assert pump_writes(world) == [1, 0] and not runtime.control.irrigating()
    assert not runtime.control.interlocked()  # the pump-off was confirmed
    await runtime.stop()


async def test_the_app_shutdown_ends_an_automatic_run_before_the_bridge_stops(
    world, clock, monkeypatch
):
    runtime = await at_0759(world, clock, monkeypatch, asyncio.Event())  # never released
    ticker = asyncio.create_task(asyncio.sleep(3600))  # stands for serve's ticker
    seen: dict = {}
    stop_bridge = runtime.bridge.stop

    async def bridge_stop():
        seen["pump"], seen["irrigating"] = pump_writes(world), runtime.control.irrigating()
        await stop_bridge()

    monkeypatch.setattr(runtime.bridge, "stop", bridge_stop)
    hook = before_bridge_closes(runtime, ticker)
    app = create_app(world.settings, bridge=runtime.bridge, on_shutdown=hook)

    async def an_automatic_run_in_flight():
        await beat(world, runtime)
        await until(lambda: runtime.control.irrigating() and pump_writes(world) == [1])

    await run_lifespan(app, an_automatic_run_in_flight)  # uvicorn's stop: lifespan shutdown

    assert ticker.cancelled()  # no tick starts another automatic run
    assert seen == {"pump": [1, 0], "irrigating": False}  # off went out before the bridge stopped
    assert not runtime.control.interlocked()


@pytest.mark.parametrize("kind", ["external_change", "readings_stale"])
async def test_a_watering_missed_while_the_system_paused_the_stage_raises_an_alert(
    world, clock, monkeypatch, kind
):
    clock.wall = local("07:00")
    runtime = await world.boot(channels={})
    quick_pump(runtime, monkeypatch)
    await world.approved_stage(runtime, duration_seconds=2 * 86400, manual_tasks=(WATER,))
    await beat(world, runtime)
    event = StageEvent(
        event_id=f"e2e-{kind}", kind=StageEventKind(kind), stage_id=STAGE, at=clock.now(), detail={}
    )
    await runtime.workflow.report(event)
    if kind == "readings_stale":  # keep the automatic resume from ending this pause
        monkeypatch.setattr(runtime.control, "readings", lambda: ())
    opened = set()
    for _ in range(200):  # past 10:00, the end of the 08:00 watering's on-time window
        await beat(world, runtime)
        opened |= {(a.kind, a.severity) for a in runtime.book.open()}

    assert runtime.workflow.stage(STAGE).state.value == "paused"
    assert pump_writes(world) == []
    (record,) = runtime.archive.task_records(EXPERIMENT)
    assert (record.outcome, record.not_run_reason) == ("not_run", "stage_paused")
    assert ("auto_irrigation_missed", "critical") in opened
    assert "task_missed" not in {k for k, _ in opened}  # one alert for one missed watering
