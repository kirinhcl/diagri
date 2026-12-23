"""The interlock step itself fails: the protection rules still act in the same tick, nothing else is
written, the tick still ends as failed (the runtime's alert), and the pump-off is tried again."""

import asyncio
import sqlite3

import pytest

from growbridge.archive.models import Channel
from growbridge.sim.fixtures import make_safety

ERROR = sqlite3.OperationalError


def fails(*_args, **_kwargs):
    raise ERROR("disk I/O error")


async def light(rig) -> int:
    return (await rig.levels())[Channel.LIGHT]


async def about_to_trip(rig) -> None:
    """The light is on and the overheat rule switches it off at the next tick."""
    await rig.tick()
    assert await light(rig) == 60
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()
    await rig.pass_time(31)


async def failed_tick(rig) -> None:
    """A tick that fails; it is not counted as a completed evaluation."""
    beat = rig.engine.heartbeat()
    with pytest.raises(ERROR):
        await rig.tick()
    assert rig.engine.heartbeat() == beat


def count_pump_offs(rig, monkeypatch) -> list[str]:
    calls = []
    real = rig.control.pump_off

    async def counted(trigger="interlock"):
        calls.append(trigger)
        return await real(trigger)

    monkeypatch.setattr(rig.control, "pump_off", counted)
    return calls


def fail_once(monkeypatch, target, name) -> None:
    """The first call fails, every later one is answered."""
    real, failed = getattr(target, name), []

    def once(*args):
        if not failed:
            failed.append(True)
            fails()
        return real(*args)

    monkeypatch.setattr(target, name, once)


async def test_protection_acts_when_the_interlock_cannot_be_read(rig, monkeypatch, caplog):
    await rig.start()
    await about_to_trip(rig)
    calls = count_pump_offs(rig, monkeypatch)
    monkeypatch.setattr(rig.control, "interlocked", fails)

    await failed_tick(rig)

    assert await light(rig) == 0
    assert "the interlock step failed" in caplog.text
    assert calls == []  # a pump-off would end a run that may be in order
    assert rig.state() == "running"  # nothing says a pump-off is unconfirmed


async def test_protection_acts_when_the_pump_off_raises(rig, monkeypatch, caplog):
    await rig.start()
    await about_to_trip(rig)
    rig.control._set_interlock("irrigation-1")
    calls = count_pump_offs(rig, monkeypatch)
    real = rig.control.ledger.insert_action

    def insert(record, fingerprint):
        if record.request_id.startswith("pumpoff"):
            fails()
        return real(record, fingerprint)

    with monkeypatch.context() as patch:
        patch.setattr(rig.control.ledger, "insert_action", insert)
        await failed_tick(rig)

    assert await light(rig) == 0
    assert "the interlock step failed" in caplog.text
    assert rig.control.interlocked()
    assert rig.state() == "recovery_check"  # not confirmed: the stage hears it

    await rig.pass_time(1)
    await rig.tick()

    assert calls == ["interlock"] * 2
    assert not rig.control.interlocked()


@pytest.mark.parametrize("pump_off_raises", [False, True])
async def test_protection_acts_when_the_report_raises(rig, monkeypatch, caplog, pump_off_raises):
    await rig.start()
    await about_to_trip(rig)
    rig.control._set_interlock("irrigation-1")
    rig.sim.fail_off = True
    with monkeypatch.context() as patch:
        patch.setattr(rig.svc, "report", fails)
        if pump_off_raises:
            patch.setattr(rig.control, "pump_off", fails)
        await failed_tick(rig)

    assert await light(rig) == 0
    assert "could not be reported" in caplog.text
    assert rig.state() == "running"

    await rig.pass_time(1)
    await rig.tick()  # still not confirmed: reported again

    assert rig.state() == "recovery_check"


async def test_protection_acts_without_a_stage(rig, monkeypatch):
    rig.control.approve_safety(make_safety(), "op-1")
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()
    await rig.pass_time(31)
    rig.control._set_interlock("irrigation-1")
    monkeypatch.setattr(rig.control, "pump_off", fails)

    await failed_tick(rig)

    assert await light(rig) == 0


@pytest.mark.parametrize("broken", ["interlocked", "pump_off"])
async def test_protection_holds_through_repeated_failures_until_recovery(rig, monkeypatch, broken):
    await rig.start()
    await about_to_trip(rig)
    rig.control._set_interlock("irrigation-1")
    tried = []

    def counted(*args):
        tried.append(args)
        fails()

    with monkeypatch.context() as patch:
        patch.setattr(rig.control, broken, counted)
        for _ in range(4):
            before = len(tried)
            await failed_tick(rig)
            assert len(tried) > before  # tried again on every tick
            assert await light(rig) == 0
            rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)
            await rig.pass_time(1)

    await rig.tick()

    assert await light(rig) == 0
    assert not rig.control.interlocked()  # the pump-off went out and was confirmed


async def test_a_failed_read_leaves_no_earlier_confirmation_to_wait_on(rig, monkeypatch):
    await rig.start()
    await rig.interlock()
    rig.sim.halt_confirmed = False
    await rig.control.confirm_transport_stopped()
    rig.sim.fail_off = False
    calls = count_pump_offs(rig, monkeypatch)
    for _ in range(2):  # confirmed, then not repeated for 30 s
        await rig.pass_time(1)
        await rig.tick()
    assert len(calls) == 1
    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "interlocked", fails)
        await rig.pass_time(1)
        await failed_tick(rig)

    await rig.pass_time(1)
    await rig.tick()

    assert len(calls) == 2


@pytest.mark.parametrize("state", ["running", "paused"])
async def test_no_stage_or_care_write_in_a_tick_that_could_not_read_the_interlock(
    rig, monkeypatch, state
):
    await rig.start()
    if state == "paused":
        await rig.svc.pause_stage("stage-1", rig.op, "test")
    fail_once(monkeypatch, rig.control, "interlocked")  # the control service could read it again

    await failed_tick(rig)
    assert rig.writes() == []

    await rig.tick()
    assert await light(rig) == 60


async def test_a_cancel_during_the_pump_off_still_ends_the_tick(rig, monkeypatch):
    await rig.start()
    await about_to_trip(rig)
    rig.control._set_interlock("irrigation-1")

    async def cancelled(trigger="interlock"):
        raise asyncio.CancelledError

    monkeypatch.setattr(rig.control, "pump_off", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await rig.tick()

    assert await light(rig) == 60
    assert rig.state() == "running"
