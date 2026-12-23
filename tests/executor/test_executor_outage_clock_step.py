"""A stage that started on a wall clock that had stepped cannot be compared with a kept outage: the
outage then counts, whatever the clock did before the first tick that completes. An outage that is
surely older than the stage still does not."""

import sqlite3
from contextlib import contextmanager

import pytest
from executor_helpers import STAGE

from growbridge.executor.outage import CLOCK_JUMP_SECONDS
from growbridge.ports import StageEventKind

AFFECTS = StageEventKind.DISCONNECT_AFFECTS
HOUR = 3600
TWO_STAGES = ("vegetative", "flowering")


def fails(*_args, **_kwargs):
    raise sqlite3.OperationalError("disk I/O error")


@contextmanager
def stage_unread(rig, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "active_stage", fails)
        yield


async def failed_tick(rig) -> None:
    with pytest.raises(sqlite3.OperationalError):
        await rig.tick()


async def failed_read_tick(rig, monkeypatch) -> None:
    """A tick that reads the stage and the clock, but does not get as far as the outages."""
    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "interlocked", fails)
        await failed_tick(rig)


async def failed_outage(rig, seconds: float) -> None:
    """The link drops and comes back, both seen only by failing ticks."""
    rig.clock.advance(1)
    rig.sim.connected = False
    await failed_tick(rig)
    rig.clock.advance(seconds)
    rig.sim.connected = True
    await rig.refresh()
    await failed_tick(rig)


async def next_stage(rig) -> None:
    await rig.start_next_stage("stage-2", experiment_id=f"experiment-{STAGE}")


async def sync_lost_and_back(rig, monkeypatch) -> None:
    rig.clock.synced = False
    await failed_read_tick(rig, monkeypatch)
    rig.clock.synced = True


async def assert_counts(rig) -> None:
    assert (await rig.tick()).reported == (AFFECTS,)
    assert rig.state("stage-2") == "paused"


async def assert_older(rig, stage_id: str = "stage-2") -> None:
    assert (await rig.tick()).reported == ()
    assert rig.state(stage_id) == "running"
    assert rig.engine.gaps == (pytest.approx(300),)


# --- the stage started on a stepped clock: the outage counts --------------------------------------


async def test_the_host_loses_and_regains_sync_before_a_good_tick(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        rig.clock.jump(HOUR)
        await next_stage(rig)
        await failed_outage(rig, 300)
    await sync_lost_and_back(rig, monkeypatch)

    await assert_counts(rig)


async def test_the_clock_steps_back_before_a_good_tick(rig, monkeypatch):
    """The tick that completes sees a clock that agrees with the last one it trusted."""
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        rig.clock.jump(HOUR)
        await next_stage(rig)
        await failed_outage(rig, 300)
        rig.clock.jump(-HOUR)

    await assert_counts(rig)


async def test_the_clock_steps_back_before_the_outage(rig, monkeypatch):
    """The outage itself is dated by a sound clock, the start of the stage is not."""
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        rig.clock.jump(HOUR)
        await next_stage(rig)
        await failed_tick(rig)
        rig.clock.jump(-HOUR)
        await failed_outage(rig, 300)

    await assert_counts(rig)


async def test_the_clock_steps_out_and_back_between_two_ticks(rig, monkeypatch):
    """No tick sees the step, but the stage started later than the time it is first seen."""
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    rig.clock.jump(HOUR)
    await next_stage(rig)
    rig.clock.jump(-HOUR)
    with stage_unread(rig, monkeypatch):
        await failed_outage(rig, 300)

    await assert_counts(rig)


@pytest.mark.parametrize("corrected", ["during the outage", "after the outage", "by a new sync"])
async def test_a_stage_first_seen_later_than_the_size_of_the_step(rig, monkeypatch, corrected):
    """Its start time is no longer in the future when a tick first reads the stage, so only the
    ticks that saw the step tell that it came from a wrong clock."""
    step = 400
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        rig.clock.jump(step)
        await next_stage(rig)
        rig.clock.advance(1)
        rig.sim.connected = False
        await failed_tick(rig)
        if corrected == "during the outage":
            rig.clock.jump(-step)
        rig.clock.advance(200)
        rig.sim.connected = True
        await rig.refresh()
        await failed_tick(rig)
        if corrected == "after the outage":
            rig.clock.jump(-step)
    rig.clock.advance(500)
    await rig.refresh()
    if corrected == "by a new sync":
        await sync_lost_and_back(rig, monkeypatch)

    await assert_counts(rig)


async def test_a_step_too_small_to_notice_does_not_make_the_outage_older(rig, monkeypatch):
    """The clock steps 4 s, a stage starts on it, and the link is back 2 s after that."""
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        rig.sim.connected = False
        await failed_tick(rig)
        rig.clock.advance(298)
        rig.clock.jump(4)
        await next_stage(rig)
        rig.clock.advance(2)
        rig.sim.connected = True
        await rig.refresh()
        await failed_tick(rig)

    await assert_counts(rig)


# --- the outage is surely older than the stage ----------------------------------------------------


async def test_an_outage_older_by_more_than_the_margin_does_not_count(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        await failed_outage(rig, 300)
    await rig.pass_time(CLOCK_JUMP_SECONDS + 1)
    await next_stage(rig)

    await assert_older(rig)


async def test_a_sync_loss_after_the_stage_was_seen_does_not_make_it_count(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        await failed_outage(rig, 300)
    await rig.pass_time(10)
    await next_stage(rig)
    await failed_read_tick(rig, monkeypatch)  # sees the stage while the clock is sound
    await sync_lost_and_back(rig, monkeypatch)

    await assert_older(rig)


async def test_a_sync_loss_well_before_the_outage_does_not_make_it_count(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    rig.clock.synced = False
    await rig.tick()
    rig.clock.synced = True
    await rig.pass_time(1)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        await failed_outage(rig, 300)
    await rig.pass_time(10)
    await next_stage(rig)

    await assert_older(rig)


async def test_a_sync_loss_long_before_the_first_stage_does_not_make_it_count(rig, monkeypatch):
    rig.clock.synced = False
    await rig.tick()  # no stage: read, and there is none
    rig.clock.synced = True
    await rig.pass_time(1)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        await failed_outage(rig, 300)
    await rig.pass_time(10)
    await rig.start()

    await assert_older(rig, STAGE)


async def test_older_outages_are_gaps_next_to_those_that_pause_the_stage(rig, monkeypatch):
    await rig.start(stages=TWO_STAGES)
    await rig.tick()
    with stage_unread(rig, monkeypatch):
        for seconds in (40, 30, 40):
            await failed_outage(rig, seconds)
        await rig.pass_time(10)
        await next_stage(rig)
        for seconds in (200, 40):
            await failed_outage(rig, seconds)

    report = await rig.tick()

    assert report.reported == (AFFECTS,)
    assert report.gap_seconds == pytest.approx(350)
    assert rig.engine.gaps == (pytest.approx(40), pytest.approx(30), pytest.approx(40))
    events = [row for row in rig.svc.history("stage-2") if row["event"] == AFFECTS.value]
    assert [row["detail"]["seconds"] for row in events] == [pytest.approx(240)]
