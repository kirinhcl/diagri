"""The executor while another program holds the control ledger's write lock: the interlock's
pump-off, the watchdog and the protection rules go on, every other write waits until it is over."""

import sqlite3
from pathlib import Path

import pytest
from test_executor_interlock_resend import pump_offs

from growbridge.archive.models import Channel, RuleAction
from growbridge.control.service import PUMP_OFF_TRIES
from growbridge.sim.fixtures import make_safety


@pytest.fixture
def lock(rig):
    """``lock()`` holds the ledger, ``lock(spare=True)`` the spare one; returns the release."""
    rig.control.db.never_wait(rig.clock.monotonic)
    ledger = Path(rig.control.db.path)
    held = []

    def take(spare=False):
        path = ledger.with_name("control_late.sqlite3") if spare else ledger
        held.append(sqlite3.connect(path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


def switch_offs(rig) -> int:
    """How many pump-off commands the simulated device received."""
    return rig.written().count(("O4", 0))


async def second(rig) -> int:
    """A second passes with fresh telemetry, then one tick; how many pump-offs reached the device
    in it (one that is not confirmed is sent twice)."""
    before = switch_offs(rig)
    await rig.pass_time(1)
    await rig.tick()
    return switch_offs(rig) - before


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


async def held_by_lock(rig, lock):
    """The interlock set, the old write path stopped, and a pump-off confirmed in the lock."""
    await rig.start()
    await rig.interlock()
    rig.sim.fail_off = False
    release = lock()
    assert await second(rig) == 1
    assert pump_offs(rig)[-1]["confirmed"] is True and rig.control.interlocked()
    return release


async def test_a_confirmed_pump_off_is_repeated_every_30_s_while_the_lock_lasts(rig, lock):
    release = await held_by_lock(rig, lock)

    sent = [await second(rig) for _ in range(45)]

    assert [i + 1 for i, count in enumerate(sent) if count] == [30]
    release()
    assert await second(rig) == 1  # at once, and it clears the interlock
    assert not rig.control.interlocked()
    assert await second(rig) == 0


async def test_the_stage_is_not_told_that_a_confirmed_pump_off_was_not(rig, lock):
    await rig.start()
    await rig.interlock()
    rig.sim.fail_off = False
    lock()
    before = switch_offs(rig)
    await rig.pass_time(1)

    report = await rig.tick()

    assert switch_offs(rig) == before + 1
    assert pump_offs(rig)[-1]["confirmed"] is True and rig.control.interlocked()
    assert report.reported == () and rig.state() == "paused"


async def test_a_pump_seen_on_or_not_readable_is_switched_off_at_once(rig, lock):
    await held_by_lock(rig, lock)
    rig.sim.external_change("outlet", "O4", mOnOff=1)

    assert await second(rig) == 1

    assert (await rig.levels())[Channel.PUMP] == 0
    for _ in range(2):
        await rig.pass_time(1)
        rig.bridge.data = {**rig.bridge.data, "outlet": {}}
        before = switch_offs(rig)
        await rig.tick()
        assert switch_offs(rig) == before + 1


async def test_a_pump_off_that_is_not_confirmed_is_sent_on_every_tick(rig, lock):
    await rig.start()
    await rig.interlock()
    await rig.pass_time(1)
    await rig.tick()  # the stage is told before the lock
    lock()

    assert [await second(rig) for _ in range(3)] == [PUMP_OFF_TRIES] * 3


async def test_the_watchdog_switches_a_pump_off(rig, lock):
    await rig.start()
    await rig.tick()
    lock()
    rig.sim.external_change("outlet", "O4", mOnOff=1)
    await rig.pass_time(1)

    await rig.tick()

    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0


async def test_a_protection_rule_acts(rig, lock):
    await rig.start()
    await about_to_trip(rig)
    lock()

    report = await rig.tick()

    assert rig.sim.config["device"]["light"]["mOnOff"] == 0
    assert len(report.writes) == 1


async def test_protection_that_cannot_be_recorded_fails_the_tick_and_acts_on_the_next(rig, lock):
    await rig.start()
    await about_to_trip(rig)
    lock()
    release_spare = lock(spare=True)
    before = rig.written()

    with pytest.raises(Exception, match="neither"):
        await rig.tick()

    assert rig.written() == before
    release_spare()
    await rig.pass_time(1)
    await rig.tick()
    assert rig.written()[len(before) :] == [("light", 0)]


async def test_a_stage_waits_with_its_writes_until_the_lock_is_over(rig, lock):
    await rig.start()
    release = lock()

    report = await rig.tick()

    assert rig.writes() == []
    assert {refusal.reason for refusal in report.refusals} == {"ledger_locked"}
    release()
    await rig.pass_time(1)
    await rig.tick()
    assert await light(rig) == 60


async def test_care_waits_until_the_lock_is_over(rig, lock):
    await rig.start()
    await rig.svc.pause_stage("stage-1", rig.op, "test")
    release = lock()

    report = await rig.tick()

    assert rig.writes() == []
    assert {refusal.reason for refusal in report.refusals} == {"ledger_locked"}
    release()
    await rig.pass_time(1)
    await rig.tick()
    assert await light(rig) == 60


async def test_idle_levels_wait_until_the_lock_is_over(make_rig):
    rig = await make_rig(idle_levels=(RuleAction(channel=Channel.EXHAUST, level=10),))
    rig.control.approve_safety(make_safety(), "op-1")
    rig.svc.idle_care.restore()
    rig.control.db.never_wait(rig.clock.monotonic)
    blocker = sqlite3.connect(rig.control.db.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")

    report = await rig.tick()

    assert rig.writes() == []
    assert {refusal.reason for refusal in report.refusals} == {"ledger_locked"}
    blocker.close()
    await rig.pass_time(1)
    await rig.tick()
    assert (await rig.levels())[Channel.EXHAUST] == 10
