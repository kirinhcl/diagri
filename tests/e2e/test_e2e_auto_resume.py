"""After an outage, a flapping link or a restart, a stage resumes by itself after a stable window.

2026-12-01: the link dropped at 09:06 and came back at 12:31, dropped again at 12:33 and has been
stable since 12:42; the stage paused with disconnect_affects and waited for a person. The link
here is the one the runtime sees (``ControlService.connected``): the bridge's own reconnect loop
runs on real time, so the simulator itself stays plugged in and only sends no telemetry.

A watering whose pump-off went unanswered resumes the same way once the interlock path read the
pump back off and the edge reported its pump-off for that run; without such a report the stage
waits for a person. The pump-off failures are the simulator's (``fail_off``); the edge's report
is handed to the runtime as the next session would (``edge_events``).
"""

import asyncio

import pytest
import pytest_asyncio
from e2e_support import STAGE, World, local

from growbridge.archive.models import ManualTask, SamplingPlan
from growbridge.irrigation_run import planned_request_id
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


def opened(runtime, since: float) -> list[tuple[str, str]]:
    """Every alert opened at or after ``since`` (one row per opening), oldest first."""
    rows = runtime.book.db.query(
        "SELECT kind, severity FROM observer_alerts WHERE first_at >= ? ORDER BY first_at, rowid",
        (since,),
    )
    return [(row["kind"], row["severity"]) for row in rows]


async def test_outage_then_flap_then_auto_resume(world, clock, monkeypatch):
    clock.wall = local("02:50")  # the light is due on at 06:00, in the middle of the outage
    runtime = await world.boot(channels={})
    link = Link(runtime, monkeypatch)
    await world.approved_stage(runtime, **SHEET)
    await world.beat(runtime, 30)
    assert state(runtime) is StageState.RUNNING and light(world) == 0
    since = clock.now()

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
    # both notices are closed: the pause ended, and auto_resumed once it was announced
    assert "auto_resumed" not in codes and "auto_resume_pending" not in codes
    # one notice that it resumes by itself, none telling a person to continue it
    assert opened(runtime, since) == [
        ("run_health", "critical"),  # the outage itself: no data
        ("auto_resume_pending", "info"),
        ("run_health", "critical"),  # the flap
        ("auto_resumed", "info"),
    ]


async def test_restart_then_auto_resume(world):
    first = await world.boot(channels={})
    await world.approved_stage(first, **SHEET)
    await world.beat(first, 30)
    assert state(first) is StageState.RUNNING
    await first.stop()

    since = world.clock.now()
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

    assert opened(second, since) == [("auto_resume_pending", "info"), ("auto_resumed", "info")]


async def test_expiry_hands_the_pause_to_a_person(world, clock, monkeypatch):
    runtime = await world.boot(channels={})
    link = Link(runtime, monkeypatch)
    await world.approved_stage(runtime, **SHEET)
    await world.beat(runtime, 30)
    since = clock.now()
    await offline(world, runtime, link, 30 * 60, step=300)
    await online(world, runtime, 60)  # the outage pauses the stage
    assert state(runtime) is StageState.PAUSED
    await offline(world, runtime, link, 3700, step=300)  # down again past the longest wait
    await online(world, runtime, 600)

    assert state(runtime) is StageState.PAUSED
    assert events(runtime)[-1] == "max_wait_expired"
    assert opened(runtime, since) == [
        ("run_health", "critical"),  # the outage itself: no data
        ("auto_resume_pending", "info"),
        ("run_health", "critical"),  # down again
        ("stage_waiting", "warning"),  # the pause now waits for a person...
        ("auto_resume_expired", "critical"),  # ...and this says which condition failed last
    ]
    about_the_pause = {"stage_waiting", "auto_resume_pending", "auto_resume_expired"}
    still_open = {a.kind for a in runtime.book.open()} & about_the_pause
    assert still_open == {"auto_resume_expired", "stage_waiting"}


# --- a watering cut off with its pump-off unconfirmed ---------------------------------------------

WATER = ManualTask(id="water-0800", kind="irrigation", at="08:00", seconds=15, automatic=True)
RUN = planned_request_id(STAGE, "water-0800", local("08:00"), 1)
BEAT_LIMIT = 5.0  # real seconds: a beat returns well within this, whatever the pump does


@pytest_asyncio.fixture
async def watering(settings, clock):
    """Both switches on, so the 08:00 watering starts by itself, over a device that behaves as
    an SSH edge: each pump run arms the edge's pump-off first."""
    instance = World(
        settings.model_copy(update={"auto_irrigation": True, "max_pump_seconds": 30}), clock
    )
    instance.sim.guard_required = True
    yield instance
    await instance.shutdown()


def quick_pump(runtime, monkeypatch) -> None:
    """The control service holds the pump on the event loop's own clock: a thousandth of it."""
    hold = runtime.control._hold

    async def quick(cycle, seconds):
        return await hold(cycle, seconds / 1000)

    monkeypatch.setattr(runtime.control, "_hold", quick)


async def beat(world, runtime, seconds: float = 10.0) -> None:
    await asyncio.wait_for(world.beat(runtime, seconds), BEAT_LIMIT)


async def until(condition, limit: float = BEAT_LIMIT) -> None:
    for _ in range(round(limit / 0.005)):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def cut_off(world, clock, monkeypatch, report: dict | None):
    """The 08:00 watering's pump-off goes unanswered, so the interlock holds the pump and the
    stage waits in recovery_check; five minutes later the link is back, the interlock path
    reads the pump back off, and the edge reports what it did (``report``, None: nothing)."""
    clock.wall = local("07:58")
    runtime = await world.boot(channels={})
    quick_pump(runtime, monkeypatch)
    await world.approved_stage(runtime, manual_tasks=(WATER,), **SHEET)
    while clock.now() < local("08:00") - 10:
        await beat(world, runtime)
    assert state(runtime) is StageState.RUNNING
    world.sim.fail_off = True  # the link breaks while the pump runs
    await beat(world, runtime)
    await until(lambda: runtime.control.interlocked() and not runtime.control.irrigating())
    await beat(world, runtime)
    assert state(runtime) is StageState.RECOVERY_CHECK
    assert events(runtime)[-1] == "pump_off_unconfirmed"
    for _ in range(30):  # five minutes without a link: the interlock path keeps failing
        await beat(world, runtime)
    assert state(runtime) is StageState.RECOVERY_CHECK

    world.sim.fail_off = False
    if report is not None:
        world.sim.edge_events = (report,)
    await beat(world, runtime)  # the tick that reconnects
    assert not runtime.control.interlocked()
    assert state(runtime) is StageState.PAUSED  # the device matched: it left on the read-back
    exit_row = runtime.workflow.history(STAGE)[-1]
    assert (exit_row["event"], exit_row["detail"]["clearance"]) == (
        "recovery_exit",
        "readback_only",
    )
    return runtime


def edge_report(clock, **changes) -> dict:
    return {"request_id": RUN, "at": clock.now() - 290, "sent": True, "error": None, **changes}


async def test_a_cut_off_watering_resumes_by_itself_once_the_edge_reported_its_pump_off(
    watering, clock, monkeypatch
):
    since = local("07:58")
    runtime = await cut_off(watering, clock, monkeypatch, edge_report(clock))
    recorded = runtime.control.recorded_edge_events()
    assert [(e["request_id"], e["sent"]) for e in recorded] == [(RUN, True)]

    await online(watering, runtime, 30 + WINDOW - 10)  # asked again, then the stable window
    assert state(runtime) is StageState.PAUSED
    await online(watering, runtime, 40)

    assert state(runtime) is StageState.RUNNING
    detail = runtime.workflow.history(STAGE)[-1]["detail"]
    assert (events(runtime)[-1], detail["reason"]) == ("auto_resume", "pump_off_cleared")
    assert (detail["clearance"], detail["run_request_id"]) == ("edge_confirmed", RUN)
    assert detail["edge_received_at"] == recorded[0]["received_at"]
    about_the_stage = {"stage_waiting", "auto_resume_pending", "auto_resumed"}
    assert [entry for entry in opened(runtime, since) if entry[0] in about_the_stage] == [
        ("stage_waiting", "critical"),  # in recovery_check
        ("stage_waiting", "warning"),  # the tick that left it: the report is taken after that
        ("auto_resume_pending", "info"),
        ("auto_resumed", "info"),
    ]
    assert not about_the_stage & {a.kind for a in runtime.book.open()}


@pytest.mark.parametrize(
    "changes",
    [None, {"sent": False, "error": "Timeout"}, {"request_id": "planned-another-run-1"}],
    ids=["no-report", "not-sent", "another-run"],
)
async def test_a_cut_off_watering_without_the_edge_report_waits_for_a_person(
    watering, clock, monkeypatch, changes
):
    since = local("07:58")
    report = None if changes is None else edge_report(clock, **changes)
    runtime = await cut_off(watering, clock, monkeypatch, report)

    await online(watering, runtime, 30 + WINDOW + 300)

    assert state(runtime) is StageState.PAUSED
    assert events(runtime)[-1] == "recovery_exit"
    assert "auto_resume_pending" not in [kind for kind, _ in opened(runtime, since)]
    waiting = [a.severity for a in runtime.book.open() if a.kind == "stage_waiting"]
    assert waiting == ["warning"]  # the pause waits for a person
