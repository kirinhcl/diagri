"""The tick keeps running, and a watering ends on time, while the daily report or a model task's
history reads the last days of samples; a report is saved whole, once, or tried again later."""

import asyncio
import json
import sys
import threading
from datetime import date
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge import runtime_background, runtime_report
from growbridge.agents.dispatch import INTRO
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Budget,
    Channel,
    ResearchTask,
    RightKind,
    SampleRecord,
)
from growbridge.config import Settings
from growbridge.observer import episodes
from growbridge.observer.metrics import day_bounds
from growbridge.ports import ActionRequest
from growbridge.sim.clock import FakeClock
from growbridge.sim.llm import ScriptedClient, text_reply

TICKS_REQUIRED = 3
STUCK_SECONDS = 5.0  # a step that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0
PUMP_SECONDS = 0.1
DAY_SECONDS = 86400.0
FIRST = "2027-01-14"  # the day before the stage starts: reported by the first tick
DAY = "2027-01-15"  # the day the stage starts
CHANNELS = ("telegram", "email")
READS = [(runtime_report, "compute_daily_metrics"), (episodes, "gaps_in")]
READ_NAMES = ["the day's samples", "the gaps"]


class Held:
    """A function that waits, on whatever thread calls it, until the loop releases it."""

    def __init__(self, real):
        self.real = real
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.released_in_time = True

    def __call__(self, *args, **kwargs):
        self.entered.set()
        self.released_in_time &= self.release.wait(STUCK_SECONDS)
        try:
            return self.real(*args, **kwargs)
        finally:
            self.finished.set()


@pytest.fixture
def hold(monkeypatch):
    """``hold(module, name)`` makes that function wait until the test releases it."""
    made = []

    def install(module, name):
        held = Held(getattr(module, name))
        monkeypatch.setattr(module, name, held)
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
        auto_research=True,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    """A stage of ten days whose first report (for the day before it) is already made."""
    instance = await world.boot(channels={name: RecordingChannel() for name in CHANNELS})
    await world.approved_stage(instance, duration_seconds=int(10 * DAY_SECONDS))
    await world.beat(instance)
    assert _reports(instance) == [FIRST]
    return instance


def _project(runtime) -> str:
    return runtime.workflow.stage(STAGE).project_id


def _experiment(runtime) -> str:
    return runtime.workflow.stage(STAGE).experiment_id


def _reports(runtime) -> list[str]:
    rows = runtime.reports.db.query("SELECT report_date FROM observer_reports ORDER BY report_date")
    return [row["report_date"] for row in rows]


def _queued(runtime, day: str) -> list[str]:
    rows = runtime.outbox.db.query(
        "SELECT channel FROM observer_outbox WHERE event_id = ? ORDER BY channel",
        (f"report:{_project(runtime)}:{day}",),
    )
    return [row["channel"] for row in rows]


def _open_alerts(runtime) -> list[str]:
    return [alert.key for alert in runtime.book.open() if alert.kind == "tick_step"]


def _store_readings(runtime, day: str) -> None:
    """A sample a minute over the last six hours of ``day``."""
    _, end = day_bounds(date.fromisoformat(day), runtime.settings.report_timezone)
    for index in range(360):
        at = end - 6 * 3600 + index * 60
        runtime.archive.append_sample(
            SampleRecord(
                id=f"reading-{at}",
                experiment_id=_experiment(runtime),
                stage_id=STAGE,
                device_id="SIMULATED",
                captured_at=at,
                received_at=at,
                clock_synced=True,
                data={"sensor": {"temp": 20.0 + index % 7, "ppfd": 500.0}},
            )
        )


def _protect(runtime, at: float) -> None:
    runtime.archive.append_action(
        ActionRecord(
            request_id=f"req-{at}",
            state=ActionState.CONFIRMED,
            channel=Channel.EXHAUST,
            planned_level=100,
            right_number=1,
            right_kind=RightKind.PROTECTION,
            trigger="protect:hot",
            created_at=at,
            experiment_id=_experiment(runtime),
            stage_id=STAGE,
        )
    )


def _pump_writes(world) -> list[int]:
    return [
        command["params"]["O4"]["mOnOff"]
        for command in world.sim.commands
        if command["method"] == "setConfigField" and "O4" in command["params"]
    ]


async def _until_entered(held, running=lambda: True) -> None:
    async with asyncio.timeout(TEST_SECONDS):
        while not held.entered.is_set() and running():
            await asyncio.sleep(0.001)
    assert held.entered.is_set(), "the held step never ran"


async def _ticks(world, runtime) -> None:
    """Whole ticks, each of which stores a new sample in the archive."""
    for _ in range(TICKS_REQUIRED):
        before = len(runtime.archive.samples(_experiment(runtime)))
        world.clock.advance(1)
        await runtime.bridge.request("getDevSta")
        await asyncio.wait_for(runtime.tick(), TEST_SECONDS)
        assert len(runtime.archive.samples(_experiment(runtime))) > before
    assert runtime.failing == set()


async def _report_held(runtime, held) -> None:
    """A tick starts a report that waits in ``held``."""
    await runtime.bridge.request("getDevSta")
    await asyncio.wait_for(runtime.tick(), TEST_SECONDS)
    await _until_entered(held)


async def _released(runtime, held) -> None:
    held.release.set()
    await asyncio.wait_for(runtime.settle(), TEST_SECONDS)
    assert held.released_in_time, "the event loop waited for the held step"


# --- the daily report ---------------------------------------------------------------------------


@pytest.mark.parametrize(("module", "name"), READS, ids=READ_NAMES)
async def test_ticks_run_while_the_report_reads(world, runtime, hold, module, name):
    held = hold(module, name)
    world.clock.advance(DAY_SECONDS)
    await _report_held(runtime, held)

    await _ticks(world, runtime)
    assert _reports(runtime) == [FIRST]
    await _released(runtime, held)

    assert _reports(runtime) == [FIRST, DAY]
    assert _queued(runtime, DAY) == sorted(CHANNELS)


@pytest.mark.parametrize(("module", "name"), READS, ids=READ_NAMES)
async def test_a_watering_ends_on_time_while_the_report_reads(world, runtime, hold, module, name):
    held = hold(module, name)
    world.clock.advance(DAY_SECONDS)
    await _report_held(runtime, held)

    world.sim.commands.clear()
    await asyncio.wait_for(runtime.bridge.pump(PUMP_SECONDS), TEST_SECONDS)

    assert _pump_writes(world) == [1, 0]
    assert not held.release.is_set()
    await _released(runtime, held)


async def test_a_planned_irrigation_ends_on_time_while_the_report_reads(world, runtime, hold):
    """The same through the control service, the path an experiment's irrigation takes."""
    held = hold(runtime_report, "compute_daily_metrics")
    world.clock.advance(DAY_SECONDS)
    await _report_held(runtime, held)
    stage = runtime.workflow.stage(STAGE)
    request = ActionRequest(
        request_id="planned-0001",
        right_number=stage.right_number,
        channel=Channel.PUMP,
        level=1,
        trigger="planned irrigation water",
        experiment_id=stage.experiment_id,
        stage_id=STAGE,
        operator="op-1",
    )

    world.sim.commands.clear()
    record = await asyncio.wait_for(
        runtime.control.irrigate(request, PUMP_SECONDS, planned=True), TEST_SECONDS
    )

    assert record.state is ActionState.CONFIRMED and record.ended_early is None
    assert _pump_writes(world) == [1, 0]
    assert not held.release.is_set()
    await _released(runtime, held)


def test_only_steps_that_write_no_device_run_in_the_background():
    """The tick awaits every other step; adding a name here needs a safety review."""
    assert set(runtime_background.JOB_LIMITS) == {"outbox", "compute", "report", "heartbeat"}


async def test_a_stop_during_the_read_saves_nothing_and_the_next_start_reports(
    world, runtime, hold
):
    held = hold(runtime_report, "compute_daily_metrics")
    world.clock.advance(DAY_SECONDS)
    await _report_held(runtime, held)

    await asyncio.wait_for(runtime.stop(), TEST_SECONDS)
    held.release.set()
    assert await asyncio.to_thread(held.finished.wait, STUCK_SECONDS)

    restarted = await world.boot(channels={name: RecordingChannel() for name in CHANNELS})
    assert _reports(restarted) == [FIRST]  # the stopped run wrote nothing
    await world.beat(restarted)
    await world.beat(restarted)
    assert _reports(restarted) == [FIRST, DAY]
    assert _queued(restarted, DAY) == sorted(CHANNELS)


@pytest.mark.parametrize("meanwhile", ["midnight", "stage end"])
async def test_what_happens_during_the_read_does_not_change_the_report(
    world, runtime, hold, meanwhile
):
    _store_readings(runtime, DAY)
    world.clock.advance(DAY_SECONDS)
    stage = runtime.workflow.stage(STAGE)
    expected = await runtime_report.report_text(runtime, stage, date.fromisoformat(DAY))
    held = hold(episodes, "gaps_in")
    await _report_held(runtime, held)

    if meanwhile == "midnight":
        world.clock.advance(15 * 3600)  # 01:00 of the day after
    else:
        await runtime.workflow.stop_stage(STAGE, world.operator)
    await _released(runtime, held)

    assert _reports(runtime) == [FIRST, DAY]
    text = runtime.reports.get(_project(runtime), DAY)
    assert text == expected
    assert "- ppfd: mean 500.00" in text


async def test_a_failed_report_is_tried_again_after_the_wait(world, runtime, monkeypatch):
    real, broken, asked = runtime_report.compute_daily_metrics, [True], []

    def fails_on_the_second_day(samples, day, *args):
        asked.append(day.isoformat())
        if day.isoformat() == "2027-01-16" and broken[0]:
            raise RuntimeError("disk")
        return real(samples, day, *args)

    monkeypatch.setattr(runtime_report, "compute_daily_metrics", fails_on_the_second_day)
    await world.beat(runtime, 3 * DAY_SECONDS)
    assert asked == ["2027-01-15", "2027-01-16"]
    assert _reports(runtime) == [FIRST, "2027-01-15"]
    assert _open_alerts(runtime) == ["report"]

    broken[0] = False
    for _ in range(TICKS_REQUIRED):
        await world.beat(runtime)
    assert len(asked) == 2  # nothing is read again within the wait
    assert _open_alerts(runtime) == ["report"]

    loop = asyncio.get_running_loop()
    clock = loop.time
    monkeypatch.setattr(loop, "time", lambda: clock() + runtime_report.RETRY_SECONDS)
    await world.beat(runtime)
    assert asked[2:] == ["2027-01-16", "2027-01-17"]
    assert _reports(runtime) == [FIRST, "2027-01-15", "2027-01-16", "2027-01-17"]
    assert _open_alerts(runtime) == []


@pytest.mark.parametrize("broken", [None, "gap_windows", "gaps_in"])
async def test_gaps_that_cannot_be_read_leave_out_only_the_recurring_section(
    world, runtime, monkeypatch, broken
):
    for day in range(3):
        _protect(runtime, local("14:00") + day * DAY_SECONDS)
    if broken is not None:

        def fails(*_args, **_kwargs):
            raise RuntimeError("disk")

        monkeypatch.setattr(episodes, broken, fails)

    await world.beat(runtime, 3 * DAY_SECONDS)

    text = runtime.reports.get(_project(runtime), "2027-01-17")
    assert text is not None and "Protective actions:\n- protect:hot" in text
    assert ("Recurring:\n- protect:hot on 3" in text) is (broken is None)
    assert "report" not in _open_alerts(runtime)


async def test_a_report_whose_notice_cannot_be_queued_is_not_saved(world, runtime, monkeypatch):
    real, broken = runtime.outbox.queue_notification, [True]

    def fails_for_the_second_channel(event_id, channel, text):
        if broken[0] and event_id.startswith("report:") and channel == CHANNELS[1]:
            raise RuntimeError("disk")
        return real(event_id, channel, text)

    monkeypatch.setattr(runtime.outbox, "queue_notification", fails_for_the_second_channel)
    monkeypatch.setattr(runtime_report, "RETRY_SECONDS", 0.0)
    await world.beat(runtime, DAY_SECONDS)
    assert _reports(runtime) == [FIRST] and _queued(runtime, DAY) == []
    assert _open_alerts(runtime) == ["report"]

    broken[0] = False
    await world.beat(runtime)
    assert _reports(runtime) == [FIRST, DAY] and _queued(runtime, DAY) == sorted(CHANNELS)
    assert _open_alerts(runtime) == []


async def test_a_report_past_its_time_limit_is_given_up_and_waits(
    world, runtime, hold, monkeypatch
):
    held = hold(runtime_report, "compute_daily_metrics")
    monkeypatch.setitem(runtime_background.JOB_LIMITS, "report", 0.5)
    world.clock.advance(DAY_SECONDS)
    await _report_held(runtime, held)

    await asyncio.wait_for(runtime.settle(), TEST_SECONDS)

    assert _open_alerts(runtime) == ["report"] and _reports(runtime) == [FIRST]
    assert runtime.background.start("report", runtime.settle) is False


# --- the history of a model task ----------------------------------------------------------------


async def test_ticks_run_while_a_task_history_is_read(world, runtime, hold):
    for day in range(3):
        _protect(runtime, local("14:00") + day * DAY_SECONDS)
    await world.beat(runtime, 3 * DAY_SECONDS)
    project = _project(runtime)
    runtime.budget.set(project, Budget(max_calls=20, max_cost=50.0))
    runtime.tasks.create(
        ResearchTask(
            id="task-history",
            project_id=project,
            question="what happened so far?",
            owner_role="orchestrator",
            budget=Budget(max_calls=10, max_cost=5.0),
            trigger_event_id="ev-history",
            correlation_id="corr-1",
        )
    )
    held = hold(episodes, "gaps_in")
    client = ScriptedClient([text_reply("done"), text_reply("done"), text_reply("done")])
    running = asyncio.create_task(runtime.run_agents(client))
    try:
        await _until_entered(held, lambda: not running.done())
        await _ticks(world, runtime)
        assert client.requests == []
    finally:
        held.release.set()

    assert await asyncio.wait_for(running, TEST_SECONDS) >= 1
    assert held.released_in_time, "the event loop waited for the held step"
    messages = [request["messages"][0]["content"] for request in client.requests]
    (message,) = [text for text in messages if "task-history" in text]
    history = json.loads(message[len(INTRO) :])["context"]["history"]
    assert set(history) == {"rounds", "patterns", "episodes", "notes"}
    assert any("no countable samples" in line for line in history["episodes"])
    assert any(p["subject"] == "hot" and p["recurring"] for p in history["patterns"])
