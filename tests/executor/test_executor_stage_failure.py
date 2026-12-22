"""Reading the stage, the idle right or the link fails, or a report to the stage does: the
protection rules still act in the same tick, nothing else is written, and the tick still fails."""

import asyncio
import sqlite3

import pytest
from executor_helpers import STAGE

from growbridge.archive.models import Channel, RuleAction, SamplingPlan
from growbridge.ports import StageEventKind
from growbridge.sim.fixtures import make_safety

ERROR = sqlite3.OperationalError


def fails(*_args, **_kwargs):
    raise ERROR("disk I/O error")


async def level(rig, channel=Channel.LIGHT) -> int:
    return (await rig.levels())[channel]


def light_and_exhaust():
    """One overheat condition, two rules: the light goes off, then the exhaust goes to 50."""
    off = make_safety().rules[0]
    vent = RuleAction(channel=Channel.EXHAUST, level=50)
    return make_safety(rules=(off, off.model_copy(update={"id": "vent", "action": vent})))


async def about_to_trip(rig) -> None:
    """The light is on and the overheat rules act at the next tick."""
    await rig.tick()
    assert await level(rig) == 60
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()
    await rig.pass_time(31)


async def failed_tick(rig) -> None:
    beat = rig.engine.heartbeat()
    with pytest.raises(ERROR):
        await rig.tick()
    assert rig.engine.heartbeat() == beat


async def offs_each_second(rig, seconds: int, failing: bool = True) -> list[int]:
    """Tick once a second; the seconds in which the light was written off."""
    sent = []
    for second in range(1, seconds + 1):
        before = len(rig.written())
        await rig.pass_time(1)
        await (failed_tick(rig) if failing else rig.tick())
        if ("light", 0) in rig.written()[before:]:
            sent.append(second)
    return sent


# --- the stage cannot be read -------------------------------------------------------------------


async def test_protection_acts_when_the_stage_cannot_be_read(rig, monkeypatch, caplog):
    await rig.start(safety=light_and_exhaust())
    await about_to_trip(rig)
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "active_stage", fails)
        await failed_tick(rig)

        assert await level(rig) == 0
        assert await level(rig, Channel.EXHAUST) == 50
        assert "the stage could not be read" in caplog.text
        record = rig.sink.actions[-1]
        assert record.trigger == "protect:vent" and record.stage_id is None  # not guessed

    await rig.pass_time(1)
    report = await rig.tick()

    # the levels set in between are known to the stage: no outside change, nothing sent again
    assert (report.reported, report.writes) == ((), ())
    assert rig.state() == "running"


async def test_an_unread_stage_keeps_the_30_second_spacing(rig, monkeypatch):
    await rig.start()
    await about_to_trip(rig)
    rig.sim.ignore_keys = {"light"}
    monkeypatch.setattr(rig.svc, "active_stage", fails)
    await failed_tick(rig)

    assert await offs_each_second(rig, 65) == [30, 60]


async def test_a_held_level_is_corrected_at_once_during_and_after_the_gap(rig, monkeypatch):
    await rig.start()
    await about_to_trip(rig)
    await rig.tick()
    assert await level(rig) == 0
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "active_stage", fails)
        rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)
        assert await offs_each_second(rig, 2) == [1]
        await rig.svc.pause_stage(STAGE, rig.op, "test")  # the phase changes unseen
        await failed_tick(rig)
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)

    assert await offs_each_second(rig, 2, failing=False) == [1]
    assert await level(rig) == 0


@pytest.mark.parametrize("broken", ["active_stage", "connected"])
@pytest.mark.parametrize("state", ["running", "paused"])
async def test_no_stage_or_care_write_while_a_read_fails(rig, monkeypatch, state, broken):
    await rig.start()
    if state == "paused":
        await rig.svc.pause_stage(STAGE, rig.op, "test")
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc if broken == "active_stage" else rig.control, broken, fails)
        await failed_tick(rig)
    assert rig.writes() == []

    await rig.tick()
    assert await level(rig) == 60


async def test_an_unread_stage_is_not_taken_for_no_stage(make_rig, monkeypatch):
    rig = await make_rig(idle_levels=(RuleAction(channel=Channel.LIGHT, level=30),))
    await rig.start()
    await rig.tick()
    before = len(rig.writes())
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "active_stage", fails)
        await failed_tick(rig)
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=20)

    report = await rig.tick()

    assert len(rig.writes()) == before
    assert StageEventKind.EXTERNAL_CHANGE in report.reported  # against the baseline from before


@pytest.mark.parametrize("max_gap", [60, 300])
async def test_an_unread_stage_never_shortens_the_gap_a_rule_bridges(rig, monkeypatch, max_gap):
    sampling = SamplingPlan(interval_seconds=1, max_gap_seconds=max_gap)
    await rig.start(sampling=sampling)
    await rig.tick()
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()  # the condition is being timed
    monkeypatch.setattr(rig.svc, "active_stage", fails)
    await rig.pass_time(max(max_gap, 120) - 1)  # within the sheet's limit, or that of no stage

    await failed_tick(rig)

    assert await level(rig) == 0


async def test_the_pump_steps_run_while_the_stage_cannot_be_read(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    rig.sim.external_change("outlet", "O4", mOnOff=1)
    await rig.pass_time(1)
    monkeypatch.setattr(rig.svc, "active_stage", fails)

    await failed_tick(rig)

    assert await level(rig, Channel.PUMP) == 0


async def test_an_unconfirmed_pump_off_is_reported_once_the_stage_can_be_read(rig, monkeypatch):
    await rig.start()
    await about_to_trip(rig)
    rig.control._set_interlock("irrigation-1")
    rig.sim.fail_off = True
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "active_stage", fails)
        await failed_tick(rig)
    assert await level(rig) == 0
    assert rig.state() == "running"

    await rig.pass_time(1)
    report = await rig.tick()

    assert StageEventKind.PUMP_OFF_UNCONFIRMED in report.reported
    assert rig.state() == "recovery_check"


async def test_a_clock_step_before_an_unread_stage_outlasts_the_resume(rig, monkeypatch):
    await rig.start()
    await rig.tick()
    rig.clock.jump(30)
    await rig.refresh()
    assert StageEventKind.CLOCK_ANOMALY in (await rig.tick()).reported
    assert rig.state() == "paused"
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "active_stage", fails)
        await rig.svc.resume_stage(STAGE, rig.op)  # acknowledges the first step only
        rig.clock.jump(30)
        await rig.refresh()
        await failed_tick(rig)

    await rig.pass_time(1)
    report = await rig.tick()

    assert StageEventKind.CLOCK_ANOMALY in report.reported
    assert rig.state() == "paused"


async def test_protection_acts_when_the_idle_right_cannot_be_read(rig, monkeypatch):
    rig.control.approve_safety(make_safety(), "op-1")
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()
    await rig.pass_time(31)
    monkeypatch.setattr(rig.engine, "_idle_source", fails)

    await failed_tick(rig)

    assert await level(rig) == 0


# --- the link cannot be read --------------------------------------------------------------------


async def test_an_unreadable_link_sends_nothing_and_is_no_outage(rig, monkeypatch, caplog):
    await rig.start()
    await about_to_trip(rig)
    before = len(rig.writes())
    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "connected", fails)
        await failed_tick(rig)
    assert len(rig.writes()) == before
    assert "the link state could not be read" in caplog.text

    await rig.pass_time(1)
    report = await rig.tick()

    assert report.gap_seconds is None
    assert await level(rig) == 0


@pytest.mark.parametrize("state", ["running", "paused"])
async def test_an_unreadable_link_sends_the_pump_off_on_every_tick(rig, monkeypatch, state):
    vent = {"action": RuleAction(channel=Channel.EXHAUST, level=50), "duration_seconds": 0}
    rule = make_safety().rules[0].model_copy(update=vent)
    await rig.start(safety=make_safety(rules=(rule,)))
    if state == "paused":
        await rig.svc.pause_stage(STAGE, rig.op, "test")
    rig.sim.set_sensor("temp", 40)
    rig.control._set_interlock("irrigation-1")
    rig.sim.halt_confirmed = False  # a confirmed pump-off does not clear the interlock
    assert await rig.control.confirm_transport_stopped() is False
    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "connected", fails)
        for sent in (1, 2):
            await rig.pass_time(1)
            await failed_tick(rig)

            offs = rig.control.ledger.events("pump_off")
            assert [e["confirmed"] for e in offs] == [True] * sent  # no wait after a confirmed one
            assert {r.channel for r in rig.sink.actions} == {Channel.PUMP}  # and no other write

    await rig.pass_time(1)
    await rig.tick()

    assert len(rig.control.ledger.events("pump_off")) == 2  # with the link readable, it waits
    assert await level(rig, Channel.EXHAUST) == 50  # the rule was due all along


# --- a report or a rule fails -------------------------------------------------------------------


async def stuck_light(rig) -> None:
    """The light takes no write; its next failed protection write is the third in a row."""
    await rig.start(safety=light_and_exhaust())
    await about_to_trip(rig)
    rig.sim.ignore_keys = {"light", "blower"}
    await rig.tick()
    assert await offs_each_second(rig, 59, failing=False) == [30]


async def test_a_failing_report_holds_back_no_rule_and_keeps_the_spacing(rig, monkeypatch, caplog):
    await stuck_light(rig)
    vents = [r for r in rig.sink.actions if r.trigger == "protect:vent"]
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "report", fails)
        await rig.pass_time(1)
        await failed_tick(rig)
        assert "could not be reported" in caplog.text
        assert [r for r in rig.sink.actions if r.trigger == "protect:vent"][len(vents) :]

        assert await offs_each_second(rig, 29, failing=False) == []
    assert rig.state() == "running"

    assert await offs_each_second(rig, 1, failing=False) == [1]
    assert rig.state() == "paused"  # reported with the next failed write


@pytest.mark.parametrize("broken", ["active_stage", "report"])
async def test_a_stuck_channel_nobody_heard_of_is_still_reported(rig, monkeypatch, broken):
    rule = make_safety().rules[0].model_copy(update={"duration_seconds": 0})
    await rig.start(safety=make_safety(rules=(rule,)))
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=20)
    rig.sim.ignore_keys = {"light"}
    rig.sim.set_sensor("temp", 40)  # held from the first tick: the schedule never set the light
    assert await offs_each_second(rig, 60, failing=False) == [1, 31]
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, broken, fails)
        assert await offs_each_second(rig, 1) == [1]  # the third failed write in a row
    rig.sim.set_sensor("temp", 25)  # the rule lets go; the light still takes no write

    await rig.pass_time(1)
    report = await rig.tick()

    assert StageEventKind.EXTERNAL_CHANGE in report.reported
    assert rig.state() == "paused"


async def test_one_failing_rule_does_not_hold_back_the_next(rig, monkeypatch, caplog):
    await rig.start(safety=light_and_exhaust())
    await about_to_trip(rig)
    real = rig.control.submit

    async def submit(request):
        if request.channel is Channel.LIGHT:
            fails()
        return await real(request)

    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "submit", submit)
        await failed_tick(rig)
    assert await level(rig, Channel.EXHAUST) == 50
    assert "protection rule overheat-light-off failed" in caplog.text

    await rig.pass_time(1)
    await rig.tick()
    assert await level(rig) == 0


async def test_a_cancel_during_a_report_ends_the_tick(rig, monkeypatch):
    await stuck_light(rig)
    sent = len(rig.sink.actions)

    async def cancelled(_event):
        raise asyncio.CancelledError

    monkeypatch.setattr(rig.svc, "report", cancelled)
    await rig.pass_time(1)

    with pytest.raises(asyncio.CancelledError):
        await rig.tick()

    assert {r.trigger for r in rig.sink.actions[sent:]} == {"protect:overheat-light-off"}
