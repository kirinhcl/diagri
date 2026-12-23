"""The interlock's pump-off while the old write path is not confirmed stopped: once confirmed it is
repeated every 30 s instead of on every tick, and at once whenever anything speaks against it."""

import asyncio

import pytest

from growbridge.archive.models import (
    ActionState,
    Channel,
    Condition,
    ProtectionRule,
    RightKind,
    RuleAction,
)
from growbridge.control.device import Outcome
from growbridge.executor.engine import ExecutorEngine
from growbridge.ports import ActionRequest, RightScope
from growbridge.ports import StageEventKind as Kind
from growbridge.sim.fixtures import make_safety


def pump_offs(rig) -> list[dict]:
    """Every interlock pump-off the control service recorded, confirmed or not."""
    return [e for e in rig.control.ledger.events("pump_off") if e["trigger"] == "interlock"]


async def second(rig, seconds: float = 1) -> int:
    """Time passes with fresh telemetry, then one tick; how many pump-offs that tick sent."""
    before = len(pump_offs(rig))
    await rig.pass_time(seconds)
    await rig.tick()
    return len(pump_offs(rig)) - before


async def old_path_unconfirmed(rig) -> None:
    rig.sim.halt_confirmed = False
    assert await rig.control.confirm_transport_stopped() is False


async def failed_run(rig, request_id: str) -> None:
    """A pump run whose pump-off is not confirmed: it sets the interlock."""
    rig.sim.fail_off = True
    scope = RightScope(device_id="SIMULATED", channels=(Channel.PUMP,))
    number = rig.control.grant(RightKind.MANUAL, scope, operator="alice")
    request = ActionRequest(
        request_id=request_id,
        right_number=number,
        channel=Channel.PUMP,
        level=1,
        trigger="test",
        operator="alice",
    )
    record = await rig.control.irrigate(request, 0.02)
    assert record.state is ActionState.UNKNOWN and rig.control.interlocked()


async def held(rig) -> None:
    """The interlock set, the old write path unconfirmed and the pump-off just confirmed."""
    await rig.start()
    await rig.interlock()
    await old_path_unconfirmed(rig)
    rig.sim.fail_off = False
    assert await second(rig) == 1
    assert pump_offs(rig)[-1]["confirmed"] is True and rig.control.interlocked()


async def reconnected(rig) -> None:
    """The bridge made a new link and a status arrived on it (it waits up to 2 s by itself)."""
    async with asyncio.timeout(10):
        while not (rig.control.connected() and rig.control.pump_reading().mono):
            await asyncio.sleep(0.01)


async def test_a_confirmed_pump_off_is_repeated_every_30_s_not_on_every_tick(rig):
    await held(rig)

    sent = [await second(rig) for _ in range(60)]

    assert [i + 1 for i, count in enumerate(sent) if count] == [30, 60]
    assert rig.control.interlocked()


async def test_a_tick_that_sends_none_reports_nothing_about_the_pump_off(rig):
    await held(rig)
    writes = len(rig.writes())

    await rig.pass_time(1)
    report = await rig.tick()

    assert Kind.PUMP_OFF_UNCONFIRMED not in report.reported
    assert len(rig.writes()) == writes
    assert rig.control.interlocked()


async def test_a_status_showing_the_pump_on_sends_it_at_once(rig):
    await held(rig)
    await second(rig)
    rig.sim.external_change("outlet", "O4", mOnOff=1)

    assert await second(rig) == 1

    assert (await rig.levels())[Channel.PUMP] == 0


async def test_a_pump_state_that_cannot_be_read_sends_it_on_every_tick(rig):
    await held(rig)
    for _ in range(3):
        await rig.pass_time(1)
        rig.bridge.data = {**rig.bridge.data, "outlet": {}}
        before = len(pump_offs(rig))
        await rig.tick()
        assert len(pump_offs(rig)) == before + 1


async def test_a_status_older_than_5_s_is_no_ground_to_wait(rig):
    await held(rig)
    before = len(pump_offs(rig))
    rig.clock.advance(5)
    await rig.tick()
    assert len(pump_offs(rig)) == before

    rig.clock.advance(1)
    await rig.tick()

    assert len(pump_offs(rig)) == before + 1


async def test_an_unconfirmed_pump_off_is_sent_on_every_tick(rig):
    await rig.start()
    await rig.interlock()
    await old_path_unconfirmed(rig)

    assert [await second(rig) for _ in range(5)] == [1] * 5
    assert not any(e["confirmed"] for e in pump_offs(rig))


async def test_a_repeat_that_is_not_confirmed_goes_back_to_every_tick(rig):
    await held(rig)
    rig.sim.fail_off = True
    assert await second(rig, 30) == 1

    assert [await second(rig) for _ in range(3)] == [1, 1, 1]


async def test_the_interlock_clears_on_the_tick_after_the_old_path_is_confirmed_stopped(rig):
    await held(rig)
    await second(rig)
    rig.sim.halt_confirmed = True
    assert await rig.control.confirm_transport_stopped() is True

    assert await second(rig) == 1

    assert not rig.control.interlocked()


async def test_an_interlock_set_again_sends_it_at_once(rig):
    await held(rig)
    # all of it between two ticks: the engine never sees the interlock off
    await rig.control.onsite_check("op-1", "pump off")
    rig.clock.advance(1)
    await failed_run(rig, "irrigation-2")
    await old_path_unconfirmed(rig)
    rig.sim.fail_off = False
    rig.sim.external_change("outlet", "O4", mOnOff=0)  # the pump itself no longer gives it away

    assert await second(rig) == 1


async def test_a_link_seen_down_sends_it_at_once_when_it_is_back(rig):
    await held(rig)
    rig.sim.drop()
    rig.clock.advance(1)
    report = await rig.tick()  # disconnected: nothing can be written, so it is not confirmed
    assert Kind.PUMP_OFF_UNCONFIRMED in report.reported
    await reconnected(rig)

    assert await second(rig) == 1


async def test_another_pump_off_not_confirmed_since_sends_it_at_once(rig):
    await held(rig)
    rig.sim.fail_off = True
    assert await rig.control.pump_off() is False  # not the executor's own
    rig.sim.fail_off = False

    assert await second(rig) == 1


@pytest.mark.parametrize("state", [ActionState.UNKNOWN, ActionState.FAILED])
async def test_an_earlier_pump_off_that_ends_unconfirmed_later_sends_it_at_once(
    rig, monkeypatch, state
):
    await held(rig)
    begun, release = asyncio.Event(), asyncio.Event()

    async def slow():
        begun.set()
        await release.wait()
        return Outcome(state, "not confirmed", error_code="pump_off_unconfirmed")

    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "_switch_pump_off", slow)
        other = asyncio.create_task(rig.control.pump_off())  # not the executor's own
        await begun.wait()
    sent = await second(rig)  # the executor's own starts later and is confirmed first
    assert sent == 1 and pump_offs(rig)[-1]["confirmed"] is True
    release.set()
    assert await other is False

    assert await second(rig) == 1


async def test_another_pump_off_not_confirmed_meanwhile_leaves_nothing_to_wait_on(rig, monkeypatch):
    await held(rig)
    real = rig.control.pump_off

    async def overtaken(trigger="interlock"):
        confirmed = await real(trigger)
        rig.sim.fail_off = True
        assert await real(trigger) is False
        rig.sim.fail_off = False
        return confirmed

    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "pump_off", overtaken)
        assert await second(rig, 30) == 2

    assert await second(rig) == 1


async def test_a_link_lost_and_back_between_two_ticks_sends_it_at_once(rig):
    await held(rig)
    rig.sim.drop()
    await reconnected(rig)

    assert await second(rig) == 1


async def test_a_new_process_sends_it_at_once(rig):
    await held(rig)
    rig.engine = ExecutorEngine(rig.control, rig.svc, rig.clock)

    assert await second(rig) == 1


async def test_it_is_sent_on_every_tick_while_a_run_is_in_flight(rig, monkeypatch):
    await held(rig)
    monkeypatch.setattr(rig.control, "irrigating", lambda: True)

    assert [await second(rig) for _ in range(3)] == [1, 1, 1]


async def test_an_error_while_sending_leaves_nothing_to_wait_on(rig, monkeypatch):
    await held(rig)

    async def broken(trigger="interlock"):
        raise RuntimeError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "pump_off", broken)
        rig.sim.external_change("outlet", "O4", mOnOff=1)
        await rig.pass_time(1)
        with pytest.raises(RuntimeError):
            await rig.tick()
    rig.sim.external_change("outlet", "O4", mOnOff=0)  # the pump itself no longer gives it away

    assert await second(rig) == 1


@pytest.mark.parametrize("broken", ["pump_reading", "last_cycle_end", "last_pump_off_id"])
async def test_a_check_that_fails_sends_it_on_every_tick_and_protection_still_runs(
    rig, monkeypatch, caplog, broken
):
    await held(rig)
    reached = []
    real = rig.engine._protect

    async def protect(*args):
        reached.append(True)
        await real(*args)

    def fails():
        raise RuntimeError("bad status")

    monkeypatch.setattr(rig.engine, "_protect", protect)
    with monkeypatch.context() as patch:
        patch.setattr(rig.control, broken, fails)
        assert [await second(rig) for _ in range(3)] == [1, 1, 1]
    assert len(reached) == 3
    assert "bad status" in caplog.text
    assert all(e["confirmed"] for e in pump_offs(rig)[-3:])

    assert await second(rig) == 1  # nothing was remembered while it failed
    assert await second(rig) == 0


async def test_a_failing_pump_reading_does_not_keep_the_interlock_from_clearing(rig, monkeypatch):
    await held(rig)
    rig.sim.halt_confirmed = True
    assert await rig.control.confirm_transport_stopped() is True

    def fails():
        raise RuntimeError("bad status")

    monkeypatch.setattr(rig.control, "pump_reading", fails)

    assert await second(rig) == 1

    assert not rig.control.interlocked()


async def persons_pump_off(rig, request_id: str) -> ActionState:
    """An operator's pump-off under a manual right; how it ended."""
    scope = RightScope(device_id="SIMULATED", channels=(Channel.PUMP,))
    request = ActionRequest(
        request_id=request_id,
        right_number=rig.control.grant(RightKind.MANUAL, scope, operator="alice"),
        channel=Channel.PUMP,
        level=0,
        trigger="test",
        operator="alice",
    )
    return (await rig.control.submit(request)).state


async def test_a_persons_confirmed_pump_off_does_not_move_the_executors_30_s(rig):
    await held(rig)
    sent = []
    for tick in range(1, 61):
        if tick in (10, 29, 45):
            assert await persons_pump_off(rig, f"off-{tick}") is ActionState.CONFIRMED
        sent.append(await second(rig))

    assert [i + 1 for i, count in enumerate(sent) if count] == [30, 60]
    assert rig.control.interlocked()


@pytest.mark.parametrize("due", ["pump on", "status too old"])
async def test_a_persons_confirmed_pump_off_is_a_fresh_status_within_the_30_s(rig, due):
    """A send due only because of the last status is no longer due once a person's confirmed
    pump-off has read the pump back as off; the 30 s neither restart nor get longer."""
    await held(rig)
    if due == "pump on":
        rig.sim.external_change("outlet", "O4", mOnOff=1)
        await rig.pass_time(6)
        assert rig.control.pump_reading().on is True
    else:
        rig.clock.advance(6)
        assert rig.clock.monotonic() - rig.control.pump_reading().mono > 5
    assert await persons_pump_off(rig, "off-1") is ActionState.CONFIRMED
    before = len(pump_offs(rig))

    await rig.tick()

    assert len(pump_offs(rig)) == before
    sent = [await second(rig) for _ in range(7, 31)]
    assert [i + 7 for i, count in enumerate(sent) if count] == [30]
    assert rig.control.interlocked()


async def test_a_persons_confirmed_pump_off_does_not_stand_in_for_the_executors_first(rig):
    await rig.start()
    await rig.interlock()
    await old_path_unconfirmed(rig)
    rig.sim.fail_off = False
    assert await persons_pump_off(rig, "off-1") is ActionState.CONFIRMED

    assert await second(rig) == 1


@pytest.mark.parametrize("fault", ["fail_off", "reject", "lose_replies"])
async def test_a_persons_pump_off_not_confirmed_sends_it_at_once(rig, fault):
    await held(rig)
    assert await second(rig) == 0
    if fault == "reject":
        rig.sim.reject_keys = {"O4"}
    else:
        setattr(rig.sim, fault, True)
    assert await persons_pump_off(rig, "off-1") is not ActionState.CONFIRMED
    rig.sim.reject_keys, rig.sim.fail_off, rig.sim.lose_replies = set(), False, False

    assert await second(rig) == 1


async def test_only_the_executors_own_pump_off_clears_the_interlock_after_a_persons(rig):
    await held(rig)
    rig.sim.fail_off = True
    assert await persons_pump_off(rig, "off-1") is ActionState.UNKNOWN
    rig.sim.fail_off = False
    rig.sim.halt_confirmed = True
    assert await rig.control.confirm_transport_stopped() is True
    assert await persons_pump_off(rig, "off-2") is ActionState.CONFIRMED
    assert rig.control.interlocked()
    assert "off-1" in [item.request_id for item in rig.control.unsettled_actions()]

    assert await second(rig) == 1

    assert not rig.control.interlocked()
    assert rig.control.unsettled_actions() == ()


@pytest.mark.parametrize("fault", ["fail_off", "reject"])
async def test_a_protection_pump_off_not_confirmed_sends_it_at_once(rig, fault):
    rule = ProtectionRule(
        id="wet-pump-off",
        sensor="humi",
        unit="%",
        validity_seconds=20,
        trigger=Condition(op=">", value=90),
        duration_seconds=0,
        action=RuleAction(channel=Channel.PUMP, level=0),
    )
    rig.control.approve_safety(make_safety(rules=(rule,)), "op-1")
    await failed_run(rig, "irrigation-1")
    await old_path_unconfirmed(rig)
    rig.sim.fail_off = False
    assert await second(rig) == 1
    assert await second(rig) == 0
    rig.sim.set_sensor("humi", 95)
    if fault == "fail_off":
        rig.sim.fail_off = True
    else:
        rig.sim.reject_keys = {"O4"}
    writes = len(rig.writes())
    assert await second(rig) == 0  # the protection rule's own pump-off goes out and fails
    assert len(rig.writes()) > writes

    assert await second(rig) == 1
