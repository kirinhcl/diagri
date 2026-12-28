"""A person asks for a pause of a stage the system already paused, or while the system pauses it.

The real runtime over the simulated device. Time then passes the point where the stage could
resume by itself and 22:00, when its run sheet switches the light: the stage must stay paused and
nothing may write the light.
"""

import asyncio

import pytest
import pytest_asyncio
from e2e_support import STAGE, World, local
from test_e2e_auto_resume import cut_off, edge_report, online

from growbridge.control.priority_gate import NORMAL
from growbridge.ports import StageEvent, StageEventKind
from growbridge.workflow.states import StageState

S = StageState
LIMIT = 30.0  # real seconds before a test that hangs fails
OUTAGES = [StageEventKind.DISCONNECT_AFFECTS, StageEventKind.READINGS_STALE]
by_an_outage = pytest.mark.parametrize("kind", OUTAGES)


async def beats(world, runtime, times: int, seconds: float = 1.0) -> None:
    for _ in range(times):
        await world.beat(runtime, seconds)


def light_writes(world) -> list[dict]:
    sent = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    return [params["light"] for params in sent if "light" in params]


def stage(runtime):
    return runtime.workflow.store.stage(STAGE)


def open_alerts(runtime) -> set[str]:
    about = {"stage_waiting", "auto_resume_pending"}
    return {alert.kind for alert in runtime.book.open()} & about


async def running(world):
    world.clock.wall = local("21:50")
    runtime = await world.boot(channels={})
    await world.approved_stage(runtime, duration_seconds=2 * 86400)
    await beats(world, runtime, 2)
    assert stage(runtime).state is S.RUNNING and light_writes(world)
    return runtime


def reported(world, runtime, kind, event_id: str = "outage-0001"):
    event = StageEvent(event_id=event_id, kind=kind, stage_id=STAGE, at=world.clock.now())
    return runtime.workflow.report(event)


def pressed(world, runtime, order: str):
    flow, operator = runtime.workflow, world.operator
    if order == "pause":
        return flow.pause_stage(STAGE, operator, "look")
    if order == "stop":
        return flow.stop_stage(STAGE, operator)
    return flow.takeover(STAGE, operator)


async def restarted(world, runtime):
    await runtime.stop()
    again = await world.boot(channels={})
    await beats(world, again, 2)
    assert stage(again).state is S.PAUSED
    return again


async def stays_paused(world, runtime) -> None:
    before = len(light_writes(world))
    await beats(world, runtime, 15, 60.0)  # past the stable window and 22:00
    assert stage(runtime).state is S.PAUSED
    assert light_writes(world)[before:] == []


@by_an_outage
async def test_without_a_person_the_stage_goes_on_by_itself(world, kind):
    runtime = await running(world)
    await reported(world, runtime, kind)
    await beats(world, runtime, 15, 60.0)
    assert stage(runtime).state is S.RUNNING
    assert light_writes(world)[-1]["mOnOff"] == 0  # 22:00


@by_an_outage
async def test_a_pause_of_an_outage_pause_holds(world, kind):
    runtime = await running(world)
    await reported(world, runtime, kind)
    await beats(world, runtime, 2)
    assert open_alerts(runtime) == {"auto_resume_pending"}

    await pressed(world, runtime, "pause")
    await beats(world, runtime, 31)

    assert open_alerts(runtime) == set()  # the notice is over, and nobody has to be told
    await stays_paused(world, runtime)
    again = await restarted(world, runtime)
    await stays_paused(world, again)
    assert open_alerts(again) == {"stage_waiting"}


async def test_a_pause_does_not_close_the_alert_of_a_stage_that_waits_for_a_person_anyway(world):
    runtime = await running(world)
    await reported(world, runtime, OUTAGES[0])
    await reported(world, runtime, StageEventKind.ALERT_PAUSE, "alert-0001")  # dropped
    await beats(world, runtime, 2)
    assert open_alerts(runtime) == {"stage_waiting"}

    await pressed(world, runtime, "pause")

    await stays_paused(world, runtime)
    assert open_alerts(runtime) == {"stage_waiting"}


async def test_a_pause_of_a_restarts_pause_holds_over_the_next_restart(world):
    runtime = await restarted(world, await running(world))
    await pressed(world, runtime, "pause")

    again = await restarted(world, runtime)

    await stays_paused(world, again)


@by_an_outage
@pytest.mark.parametrize(
    ("order", "state"), [("pause", S.PAUSED), ("stop", S.STOPPED), ("takeover", S.MANUAL)]
)
async def test_an_order_given_while_the_outage_pause_is_being_saved(world, kind, order, state):
    runtime = await running(world)
    async with runtime.control.gate.acquire(NORMAL):  # a write is on its way: both wait for it
        pausing = asyncio.create_task(reported(world, runtime, kind))
        await asyncio.sleep(0)
        giving = asyncio.create_task(pressed(world, runtime, order))
        await asyncio.sleep(0)
        assert stage(runtime).state is S.RUNNING
    async with asyncio.timeout(LIMIT):
        await asyncio.gather(pausing, giving)

    events = [row["event"] for row in runtime.workflow.history(STAGE)]
    assert events[-2:] == [kind.value, order] and stage(runtime).state is state
    if order == "pause":
        await stays_paused(world, runtime)
        return
    before = len(light_writes(world))
    await beats(world, runtime, 15, 60.0)
    assert stage(runtime).state is state and light_writes(world)[before:] == []


async def test_a_person_resumes_it_and_the_next_outage_is_the_systems_again(world):
    runtime = await running(world)
    await reported(world, runtime, OUTAGES[0])
    await pressed(world, runtime, "pause")
    await stays_paused(world, runtime)

    await runtime.workflow.resume_stage(STAGE, world.operator)
    await beats(world, runtime, 2)

    assert stage(runtime).state is S.RUNNING
    assert light_writes(world)[-1]["mOnOff"] == 0  # put back to the run sheet: 22:00 has passed
    kinds = [row["kind"] for row in runtime.workflow.interventions(f"experiment-{STAGE}")]
    assert kinds == ["realigned"]
    await reported(world, runtime, OUTAGES[0], "outage-0002")
    await beats(world, runtime, 15, 60.0)
    assert stage(runtime).state is S.RUNNING


# --- a watering cut off with its pump-off unconfirmed ---------------------------------------------


@pytest_asyncio.fixture
async def watering(settings, clock):
    """As in ``test_e2e_auto_resume.py``: automatic watering over a device like an SSH edge."""
    on = {"auto_irrigation": True, "max_pump_seconds": 30}
    instance = World(settings.model_copy(update=on), clock)
    instance.sim.guard_required = True
    yield instance
    await instance.shutdown()


async def test_a_pause_holds_when_the_edges_pump_off_report_comes_in(watering, clock, monkeypatch):
    runtime = await cut_off(watering, clock, monkeypatch, edge_report(clock))
    await pressed(watering, runtime, "pause")

    await online(watering, runtime, 700)  # asked again, then well past the stable window

    assert stage(runtime).state is S.PAUSED
    assert "auto_resume" not in [row["event"] for row in runtime.workflow.history(STAGE)]
