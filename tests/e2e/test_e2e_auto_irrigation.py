"""08:00 with both switches on: the run sheet's automatic irrigation waters for 30 s by itself.

The real runtime ticks once a beat. The control service holds the pump on the event loop's own
clock, so ``quick_pump`` shortens that hold a thousandfold; the run still asks for 30 s and the
record says the pump ran 30 s.
"""

import pytest
from e2e_support import STAGE, local

from growbridge.archive.models import ManualTask
from growbridge.config import Settings
from growbridge.irrigation_run import planned_request_id

EXPERIMENT = f"experiment-{STAGE}"
WATER = ManualTask(id="water-0800", kind="irrigation", at="08:00", seconds=30, automatic=True)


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


def quick_pump(runtime, monkeypatch) -> None:
    hold = runtime.control._hold

    async def quick(cycle, seconds):
        held = await hold(cycle, seconds / 1000)
        return {**held, "ran_seconds": seconds} if held["ended_early"] is None else held

    monkeypatch.setattr(runtime.control, "_hold", quick)


def pump_writes(world) -> list[int]:
    writes = [c for c in world.sim.commands if c["method"] == "setConfigField"]
    return [c["params"]["O4"]["mOnOff"] for c in writes if "O4" in c["params"]]


async def test_automatic_irrigation_at_0800(world, clock, monkeypatch):
    clock.wall = local("07:00")
    runtime = await world.boot(channels={})
    quick_pump(runtime, monkeypatch)
    await world.approved_stage(runtime, duration_seconds=2 * 86400, manual_tasks=(WATER,))
    for _ in range(59):
        await world.beat(runtime, 60)
    assert clock.now() == local("07:59") and pump_writes(world) == []

    await world.beat(runtime, 60)

    assert pump_writes(world) == [1, 0]
    (record,) = runtime.archive.task_records(EXPERIMENT)
    assert (record.task_id, record.due_at) == ("water-0800", local("08:00"))
    assert (record.outcome, record.ran_seconds) == ("done", 30)
    assert record.operator == "system:auto-irrigation"
    first = planned_request_id(STAGE, "water-0800", local("08:00"), 1)
    assert record.irrigation_request_id == first
    for _ in range(30):
        await world.beat(runtime, 60)
    assert pump_writes(world) == [1, 0]
    assert runtime.workflow.stage(STAGE).state.value == "running"
    kinds = {alert.kind for alert in runtime.book.open()}
    assert not kinds & {"pump_unexpected", "auto_irrigation_missed", "tick_step"}, kinds
