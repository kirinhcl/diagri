"""A link outage that starts or ends while ticks fail is kept until a tick handles it: the running
stage is paused when the outage affects it, and each outage is counted once and never too short."""

import sqlite3
from contextlib import contextmanager

import pytest
from executor_helpers import STAGE

from growbridge.archive.models import Channel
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
