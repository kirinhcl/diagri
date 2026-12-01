"""After an outage, a flapping link or a restart, a stage resumes by itself after a stable window.

2026-12-01: the link dropped at 09:06 and came back at 12:31, dropped again at 12:33 and has been
stable since 12:42; the stage paused with disconnect_affects and waited for a person. The link
here is the one the runtime sees (``ControlService.connected``): the bridge's own reconnect loop
runs on real time, so the simulator itself stays plugged in and only sends no telemetry.
"""

from e2e_support import STAGE, local

from growbridge.archive.models import SamplingPlan
from growbridge.workflow.states import StageState

WINDOW = 300.0  # production: sampling.interval_seconds
SHEET = {
    "duration_seconds": 2 * 86400,
    "sampling": SamplingPlan(interval_seconds=WINDOW, max_gap_seconds=900),
    "max_wait_seconds": 3600,
}


class Link:
    """Whether the runtime sees the device."""

    def __init__(self, runtime, monkeypatch):
        self.up = True
        monkeypatch.setattr(runtime.control, "connected", lambda: self.up)


async def offline(world, runtime, link: Link, seconds: float, step: float) -> None:
    """The link is down: time passes, nothing arrives, the runtime keeps ticking."""
    link.up = False
    for _ in range(round(seconds / step)):
        world.clock.advance(step)
        await runtime.tick()
    link.up = True


async def online(world, runtime, seconds: float, step: float = 10.0) -> None:
    for _ in range(round(seconds / step)):
        await world.beat(runtime, step)


def state(runtime) -> StageState:
    return runtime.workflow.stage(STAGE).state


def events(runtime) -> list[str]:
    return [row["event"] for row in runtime.workflow.history(STAGE)]


def light(world) -> int:
    return world.sim.config["device"]["light"]["mLevel"]


async def test_outage_then_flap_then_auto_resume(world, clock, monkeypatch):
    clock.wall = local("02:50")  # the light is due on at 06:00, in the middle of the outage
    runtime = await world.boot(channels={})
    link = Link(runtime, monkeypatch)
    await world.approved_stage(runtime, **SHEET)
    await world.beat(runtime, 30)
    assert state(runtime) is StageState.RUNNING and light(world) == 0

    await offline(world, runtime, link, 205 * 60, step=300)
    await online(world, runtime, 120)  # back for two minutes: the outage pauses the stage
    assert state(runtime) is StageState.PAUSED
    assert [a.code for a in runtime.book.open() if a.code == "auto_resume_pending"] == [
        "auto_resume_pending"
    ]
    await offline(world, runtime, link, 9 * 60, step=30)
    await online(world, runtime, 290)
    assert state(runtime) is StageState.PAUSED  # the window started again after the flap
    await online(world, runtime, 40)

    assert state(runtime) is StageState.RUNNING
    assert events(runtime)[-2:] == ["disconnect_affects", "auto_resume"]
    detail = runtime.workflow.history(STAGE)[-1]["detail"]
    assert (detail["by"], detail["reason"]) == ("auto-resume", "disconnect_affects")
    assert [d["channel"] for d in detail["differences"]] == ["light"]
    (realign,) = runtime.workflow.interventions(f"experiment-{STAGE}")
    assert (realign["kind"], realign["operator"]) == ("outage_realign", None)
    assert light(world) == 70  # the executor put the light back to the run sheet
    codes = {a.code for a in runtime.book.open()}
    assert "auto_resumed" in codes and "auto_resume_pending" not in codes


async def test_restart_then_auto_resume(world):
    first = await world.boot(channels={})
    await world.approved_stage(first, **SHEET)
    await world.beat(first, 30)
    assert state(first) is StageState.RUNNING
    await first.stop()

    second = await world.boot(channels={})
    await world.beat(second, 1)  # recovery check, then paused until the window has passed
    assert state(second) is StageState.PAUSED
    assert events(second)[-2:] == ["restart", "recovery_exit"]
    await online(world, second, 290)
    assert state(second) is StageState.PAUSED
    await online(world, second, 40)

    assert state(second) is StageState.RUNNING
    assert events(second)[-1] == "auto_resume"
    assert second.workflow.history(STAGE)[-1]["detail"]["reason"] == "restart"
