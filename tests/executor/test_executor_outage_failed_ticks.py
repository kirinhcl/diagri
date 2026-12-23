"""A link outage that starts or ends while ticks fail is kept until a tick handles it: the running
stage is paused when the outage affects it, and each outage is counted once and never too short."""

import sqlite3
from contextlib import contextmanager

import pytest
from executor_helpers import STAGE

from growbridge.archive.models import Channel, SamplingPlan, TimedAction
from growbridge.executor.engine import ExecutorEngine
from growbridge.ports import StageEventKind
from growbridge.workflow.states import StageState

AFFECTS = StageEventKind.DISCONNECT_AFFECTS
ERROR = sqlite3.OperationalError
TWO_STAGES = ("vegetative", "flowering")


def fails(*_args, **_kwargs):
    raise ERROR("disk I/O error")


@contextmanager
def broken(rig, monkeypatch, what="interlock"):
    """Every tick inside fails at this step."""
    target, name = {
        "interlock": (rig.control, "interlocked"),
        "stage": (rig.svc, "active_stage"),
        "link": (rig.control, "connected"),
        "report": (rig.svc, "report"),
        "unsettled": (rig.control, "unsettled_actions"),
    }[what]
    with monkeypatch.context() as patch:
        patch.setattr(target, name, fails)
        yield


async def failed_tick(rig) -> None:
    with pytest.raises(ERROR):
        await rig.tick()


async def link(rig, up: bool, after: float = 1) -> None:
    """Time passes in the old link state, then the link changes."""
    rig.clock.advance(after)
    rig.sim.connected = up
    if up:
        await rig.refresh()


async def failed_outage(rig, seconds: float) -> None:
    """The link drops and comes back, both seen only by failing ticks."""
    await link(rig, up=False)
    await failed_tick(rig)
    await link(rig, up=True, after=seconds)
    await failed_tick(rig)


def outage_events(rig, stage_id=STAGE) -> list[dict]:
    rows = rig.svc.history(stage_id)
    return [row["detail"] for row in rows if row["event"] == AFFECTS.value]


# --- one outage ---------------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["interlock", "stage"])
async def test_a_long_outage_within_failing_ticks_pauses_the_stage(rig, monkeypatch, what):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch, what):
        await failed_outage(rig, 300)
    assert rig.state() == "running"
    writes = len(rig.writes())

    await rig.pass_time(1)
    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert rig.state() == "paused"
    assert len(rig.writes()) == writes
    (detail,) = outage_events(rig)
    assert detail["seconds"] == pytest.approx(300)
    assert detail["reasons"] == ["gap_too_long"]
    assert rig.engine.gaps == ()  # it paused the stage: not also a gap that did not matter


@pytest.mark.parametrize("what", ["interlock", "stage"])
async def test_a_short_outage_within_failing_ticks_is_recorded_once(rig, monkeypatch, what):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch, what):
        await failed_outage(rig, 60)
        await rig.pass_time(1)
        await failed_tick(rig)

    await rig.pass_time(1)
    report = await rig.tick()

    assert (report.reported, report.gap_seconds) == ((), pytest.approx(60))
    assert rig.state() == "running"
    await rig.pass_time(1)
    assert (await rig.tick()).gap_seconds is None
    assert rig.engine.gaps == (pytest.approx(60),)


@pytest.mark.parametrize("what", ["interlock", "stage"])
async def test_a_due_action_in_an_unseen_outage_pauses_the_stage(rig, monkeypatch, what):
    """With the stage unread the clock is not checked: the drop is dated from the last trusted
    time plus the time elapsed."""
    await rig.at("05:58")
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch, what):
        await rig.pass_time(60)
        await failed_outage(rig, 90)  # 06:00 passes

    await rig.pass_time(1)
    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_a_due_action_counts_after_the_level_has_switched_back(rig, monkeypatch):
    await rig.at("05:59")
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch):
        await failed_outage(rig, 90)  # 06:00 passes: the light is due on
        await rig.at("22:01")  # and off again before a tick can judge the outage

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_a_pulse_wholly_inside_an_outage_is_a_due_action(rig):
    pulse = (("06:00", 60), ("06:01", 0))
    steps = [TimedAction(id=at, channel=Channel.LIGHT, at=at, level=n) for at, n in pulse]
    await rig.at("05:59")
    await rig.start(timed_actions=tuple(steps))
    await rig.tick()
    await link(rig, up=False, after=30)
    await rig.tick()
    await link(rig, up=True, after=100)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_a_pulse_late_in_a_long_allowed_outage_is_a_due_action(rig):
    """Every minute of the outage is looked at, not only the first hour."""
    pulse = (("08:30", 60), ("08:31", 0))
    steps = [TimedAction(id=at, channel=Channel.LIGHT, at=at, level=n) for at, n in pulse]
    ten_hours = SamplingPlan(interval_seconds=60, max_gap_seconds=36_000)
    await rig.at("06:59")
    await rig.start(timed_actions=tuple(steps), sampling=ten_hours)
    await rig.tick()
    await link(rig, up=False, after=30)
    await rig.tick()
    await link(rig, up=True, after=7200)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_a_switch_in_the_last_part_of_a_minute_is_a_due_action(rig, monkeypatch):
    """The outage is shorter than a minute: only its end lies after the switch."""
    await rig.at("05:59")
    await rig.start()
    await rig.tick()
    await rig.pass_time(30)
    with broken(rig, monkeypatch):
        await failed_outage(rig, 45)  # 06:00 passes: the light is due on
        await rig.at("22:01")  # and off again before a tick can judge the outage

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_a_switch_counts_when_the_drop_has_no_trusted_time(rig, monkeypatch):
    """No time was trusted when the link dropped: only the look at the outage's start, placed on
    the clock once it is synchronised, lies before the switch."""
    await rig.at("05:59")
    rig.clock.synced = False
    rig.engine = ExecutorEngine(rig.control, rig.svc, rig.clock, idle=rig.svc.idle_runtime)
    await rig.start()
    await rig.pass_time(29)
    with broken(rig, monkeypatch, "stage"):
        await failed_outage(rig, 45)  # 06:00 passes
    rig.clock.synced = True

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_an_outage_seen_before_the_failure_keeps_its_start(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    await link(rig, up=False)
    await rig.tick()
    with broken(rig, monkeypatch):
        await link(rig, up=True, after=100)
        await failed_tick(rig)
        await rig.pass_time(500)  # up again: not part of the outage

    report = await rig.tick()

    assert report.gap_seconds == pytest.approx(100)
    assert rig.state() == "running"


# --- the link state cannot be read --------------------------------------------------------------


async def test_unreadable_link_ticks_around_an_outage_count_as_down(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    await rig.pass_time(1)
    with broken(rig, monkeypatch, "link"):
        await failed_tick(rig)  # the drop is somewhere from here on
    await link(rig, up=False, after=50)
    await rig.tick()
    rig.clock.advance(50)
    with broken(rig, monkeypatch, "link"):
        await failed_tick(rig)
        await link(rig, up=True, after=50)
        await failed_tick(rig)

    report = await rig.tick()

    assert report.gap_seconds == pytest.approx(150)
    assert rig.state() == "paused"


async def test_an_outage_counts_from_the_first_of_several_unreadable_ticks(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch, "link"):
        await failed_tick(rig)
        await rig.pass_time(40)
        await failed_tick(rig)
    await link(rig, up=False, after=40)
    await rig.tick()
    await link(rig, up=True, after=20)

    assert (await rig.tick()).gap_seconds == pytest.approx(100)


async def test_a_tick_that_saw_the_link_up_forgets_the_unreadable_ones_before(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch, "link"):
        await failed_tick(rig)
    await rig.pass_time(100)
    await rig.tick()
    await link(rig, up=False)
    await rig.tick()
    await link(rig, up=True, after=60)

    assert (await rig.tick()).gap_seconds == pytest.approx(60)
    assert rig.state() == "running"


# --- several outages ----------------------------------------------------------------------------


async def test_two_unseen_outages_are_both_recorded(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch):
        await failed_outage(rig, 40)
        await rig.pass_time(200)
        await failed_outage(rig, 30)

    report = await rig.tick()

    assert rig.state() == "running"
    assert report.gap_seconds == pytest.approx(70)  # the time the link was down, not the span
    assert rig.engine.gaps == (pytest.approx(40), pytest.approx(30))


async def test_a_second_short_outage_does_not_hide_a_long_first_one(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch):
        await failed_outage(rig, 300)
        await failed_outage(rig, 10)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)  # one report: a second would be dropped as stale
    (detail,) = outage_events(rig)
    assert detail["seconds"] == pytest.approx(310)
    assert rig.svc.auto_resume_reason_for(STAGE) == AFFECTS.value


async def test_a_due_action_in_any_of_the_outages_counts(rig, monkeypatch):
    await rig.at("05:59")
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch):
        await failed_outage(rig, 90)  # 06:00 passes in the first
        await failed_outage(rig, 10)

    await rig.tick()

    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_a_due_action_in_the_second_outage_only_counts(rig, monkeypatch):
    await rig.at("05:50")
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch):
        await failed_outage(rig, 10)
        await rig.at("05:59")
        await failed_outage(rig, 90)  # 06:00 passes
        await rig.at("22:01")

    await rig.tick()

    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_with_the_link_down_again_the_first_outage_waits_for_it(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch):
        await failed_outage(rig, 50)
    await link(rig, up=False)

    report = await rig.tick()

    assert (report.reported, report.gap_seconds) == ((), None)  # the device cannot be compared
    assert rig.state() == "running"
    await link(rig, up=True, after=40)
    assert (await rig.tick()).gap_seconds == pytest.approx(90)
    assert rig.engine.gaps == (pytest.approx(50), pytest.approx(40))


# --- handling the outage fails ------------------------------------------------------------------


@pytest.mark.parametrize("what", ["report", "unsettled"])
async def test_an_outage_whose_handling_fails_is_handled_by_the_next_tick(rig, monkeypatch, what):
    await rig.start()
    await rig.tick()
    await link(rig, up=False)
    await rig.tick()
    await link(rig, up=True, after=300)
    with broken(rig, monkeypatch, what):
        await failed_tick(rig)
    assert rig.state() == "running"

    await rig.pass_time(1)
    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert rig.state() == "paused"
    assert outage_events(rig)[0]["seconds"] == pytest.approx(300)


# --- the stage changed --------------------------------------------------------------------------


async def next_stage(rig) -> None:
    await rig.start_next_stage("stage-2", experiment_id=f"experiment-{STAGE}")


async def test_an_outage_from_before_the_stage_started_does_not_pause_it(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with broken(rig, monkeypatch, "stage"):
        await failed_outage(rig, 300)
    await rig.pass_time(10)
    await next_stage(rig)

    await rig.pass_time(1)
    report = await rig.tick()

    assert report.reported == ()
    assert rig.state("stage-2") == "running"
    assert rig.engine.gaps == (pytest.approx(300),)


async def test_an_outage_the_new_stage_was_running_in_pauses_it(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with broken(rig, monkeypatch, "stage"):
        await rig.pass_time(1)
        await failed_tick(rig)
        await next_stage(rig)
        await failed_outage(rig, 300)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert rig.state("stage-2") == "paused"


async def test_an_outage_that_spans_the_start_of_the_stage_pauses_it(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with broken(rig, monkeypatch, "stage"):
        with monkeypatch.context() as patch:  # the device stays reachable for the start itself
            patch.setattr(rig.control, "connected", lambda: False)
            await rig.pass_time(1)
            await failed_tick(rig)
            await rig.pass_time(5)
            await next_stage(rig)
            await rig.pass_time(300)
        await failed_tick(rig)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert rig.state("stage-2") == "paused"


async def test_an_outage_that_ends_after_the_stage_was_first_seen_counts(rig, monkeypatch):
    """The stage starts, and is first seen, during the outage on a clock an hour fast. The clock
    is corrected before the link returns, so the outage's end reads earlier than that start."""
    rig.clock.jump(3600)
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with monkeypatch.context() as patch:  # the device stays reachable for the start itself
        patch.setattr(rig.control, "connected", lambda: False)
        await rig.pass_time(1)
        await rig.tick()
        await next_stage(rig)
        await rig.pass_time(1)
        await rig.tick()
        rig.clock.synced = False
        rig.clock.jump(-3600)
        await rig.tick()
        rig.clock.synced = True  # the host reports a fresh synchronisation
        await rig.tick()
        await rig.pass_time(300)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert rig.state("stage-2") == "paused"


async def test_an_outage_without_any_trusted_time_counts(rig, monkeypatch):
    rig.clock.synced = False
    rig.engine = ExecutorEngine(rig.control, rig.svc, rig.clock, idle=rig.svc.idle_runtime)
    await rig.start()
    with broken(rig, monkeypatch, "stage"):
        await failed_outage(rig, 300)
    rig.clock.synced = True

    assert (await rig.tick()).reported == (AFFECTS,)


async def test_an_end_dated_by_an_untrusted_clock_proves_nothing(rig, monkeypatch):
    """The host loses its time synchronisation and runs an hour fast when stage-2 starts; the
    outage in stage-2 is dated from before that. Then the host reports itself synchronised."""
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    rig.clock.synced = False
    await stepped_and_paused(rig, 3600)
    await next_stage(rig)
    with broken(rig, monkeypatch, "stage"):
        await failed_outage(rig, 300)
    rig.clock.synced = True

    assert (await rig.tick()).reported == (AFFECTS,)


async def test_a_step_no_tick_has_checked_does_not_date_the_outage(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch, "stage"):
        rig.clock.jump(13 * 3600)  # the wall clock now reads night: the light would be off
        await failed_outage(rig, 60)

    report = await rig.tick()

    assert report.reported == (StageEventKind.CLOCK_ANOMALY,)  # and no due action
    assert rig.engine.gaps == (pytest.approx(60),)


async def test_a_clock_step_never_dates_an_outage_before_the_stage(rig, monkeypatch):
    """The stage starts on a wall clock that was stepped forward, unnoticed by failing ticks."""
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with broken(rig, monkeypatch, "stage"):
        rig.clock.jump(3600)
        await next_stage(rig)
        await failed_outage(rig, 300)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert rig.state("stage-2") == "paused"


async def stepped_and_paused(rig, seconds: float) -> None:
    """The wall clock steps; the stage it pauses waits for the operator."""
    rig.clock.jump(seconds)
    await rig.refresh()
    assert StageEventKind.CLOCK_ANOMALY in (await rig.tick()).reported


async def test_an_outage_after_an_acknowledged_step_belongs_to_the_stage(rig, monkeypatch):
    """The step is acknowledged by the resume, but no tick has read the new time yet."""
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    await stepped_and_paused(rig, 3600)
    await next_stage(rig)
    await rig.pass_time(1)
    assert StageEventKind.CLOCK_ANOMALY in (await rig.tick()).reported
    await rig.svc.resume_stage("stage-2", rig.op)
    with broken(rig, monkeypatch, "stage"):
        await failed_outage(rig, 300)

    await rig.pass_time(1)
    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert rig.state("stage-2") == "paused"


async def test_a_stage_seen_before_the_outage_never_counts_as_started_after_it(rig, monkeypatch):
    """The clock was set back an hour, so the stage's start reads later than the outage."""
    await rig.start()
    await rig.tick()
    await stepped_and_paused(rig, -3600)
    await rig.svc.resume_stage(STAGE, rig.op)
    await rig.pass_time(1)
    assert (await rig.tick()).reported == ()
    with broken(rig, monkeypatch, "stage"):
        await failed_outage(rig, 300)
        await rig.svc.pause_stage(STAGE, rig.op, "test")
        await rig.svc.resume_stage(STAGE, rig.op)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)


async def test_a_due_action_is_judged_on_the_acknowledged_clock(rig, monkeypatch):
    """By the time from before the step, the outage would lie an hour before the switch."""
    await rig.at("04:30")
    await rig.start()
    await rig.tick()
    await stepped_and_paused(rig, 3600)
    await rig.svc.resume_stage(STAGE, rig.op)
    with broken(rig, monkeypatch, "stage"):
        await rig.at("05:59")
        await failed_outage(rig, 90)  # 06:00 passes
        await rig.at("22:01")

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert outage_events(rig)[0]["reasons"] == ["due_action"]


async def test_a_switch_the_clock_skipped_during_the_outage_is_a_due_action(rig):
    """The host corrects its slow clock while the link is down: on the new time the whole outage
    lies after the switch, but the stage was still at the level from before it."""
    await rig.at("05:50")
    await rig.start()
    await rig.tick()
    await link(rig, up=False)
    await rig.tick()
    rig.clock.synced = False
    rig.clock.jump(15 * 60)
    await rig.tick()
    rig.clock.synced = True
    await link(rig, up=True, after=60)

    await rig.tick()

    assert outage_events(rig)[0]["reasons"] == ["due_action"]


@pytest.mark.parametrize("ending", ["paused", "stopped"])
async def test_an_outage_is_only_recorded_once_the_stage_left_running(rig, monkeypatch, ending):
    await rig.start()
    await rig.tick()
    with broken(rig, monkeypatch, "stage"):
        await failed_outage(rig, 300)
        if ending == "paused":
            await rig.svc.pause_stage(STAGE, rig.op, "test")
        else:
            await rig.svc.stop_stage(STAGE, rig.op)

    report = await rig.tick()

    assert AFFECTS not in report.reported
    assert rig.svc.stage(STAGE).state is not StageState.RUNNING
    assert outage_events(rig) == []
    assert rig.engine.gaps == (pytest.approx(300),)


async def test_an_outage_with_no_stage_is_recorded_and_never_reaches_a_later_one(rig, monkeypatch):
    await rig.tick()
    with broken(rig, monkeypatch):
        await failed_outage(rig, 300)
    assert (await rig.tick()).gap_seconds == pytest.approx(300)

    await rig.start()
    await rig.pass_time(1)
    report = await rig.tick()

    assert (report.reported, report.gap_seconds) == ((), None)
    assert (await rig.levels())[Channel.LIGHT] == 60
    assert rig.engine.gaps == (pytest.approx(300),)
