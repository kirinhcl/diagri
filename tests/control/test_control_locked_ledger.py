"""Another program holds the control ledger's write lock (design 2026-12-23-locked-databases,
section 4): a pump-off and a protection write are recorded in the spare ledger and sent, every
other write is refused, and once the lock is gone the ledger holds everything exactly once."""

import asyncio
import sqlite3
import time

import pytest
import pytest_asyncio
from locked_ledger_support import (
    Holder,
    care_right,
    events_in,
    protection_right,
    spare_path,
    stored,
    watch_first_byte,
)
from test_control_edge_guard import build as edge_build  # noqa: F401  # a fixture, renamed
from test_control_interlock import PUMP_SECONDS, interlock
from test_control_pump_off_voids_waiting import hold_gate, pump_writes, wait_until, waiting_run

from growbridge.archive.models import ActionState, Channel, RightKind
from growbridge.ports import Denied, PumpOffRequest, RightScope

NO_WAIT = 2.0  # seconds; a write that waits for the lock takes about 5
CONFIRMED, VOID, UNKNOWN = ActionState.CONFIRMED, ActionState.VOID, ActionState.UNKNOWN


@pytest.fixture(autouse=True)
def never_wait(request):
    if "rig" in request.fixturenames:
        rig = request.getfixturevalue("rig")
        rig.db.never_wait(rig.clock.monotonic)


@pytest.fixture
def lock(rig):
    """``lock()`` holds the ledger, ``lock(path)`` another file; all are let go at the end."""
    held = []

    def take(path=None):
        held.append(Holder(path or rig.db.path))
        return held[-1]

    yield take
    for holder in held:
        holder.free()


@pytest_asyncio.fixture
async def edge(edge_build):  # noqa: F811
    made = await edge_build()
    made.service.db.never_wait(made.clock.monotonic)
    return made


def press(request_id="off") -> PumpOffRequest:
    return PumpOffRequest(request_id=request_id, operator="alice", trigger="operator")


def pump_on(rig):
    rig.sim.external_change("outlet", "O4", mOnOff=1)


def pump_is_on(rig) -> bool:
    return rig.sim.config["outlet"]["O4"]["mOnOff"] == 1


def hand_right(rig, channels=(Channel.LIGHT, Channel.PUMP)) -> int:
    scope = RightScope(device_id="SIMULATED", channels=channels)
    return rig.service.grant(RightKind.HAND, scope, operator="alice")


# the ways to switch the pump off: each returns the coroutine that sends it


def by_interlock(rig):
    return rig.service.pump_off()


def by_watchdog(rig):
    return rig.service.pump_off("watchdog")


def by_operator(rig):
    return rig.service.operator_pump_off(press())


def by_hand_right(rig):
    return rig.service.submit(rig.request(hand_right(rig), Channel.PUMP, 0, "off"))


PUMP_OFFS = [by_interlock, by_watchdog, by_operator, by_hand_right]


# --- 6: recorded in the spare ledger, then sent --------------------------------------------------


@pytest.mark.parametrize("switch_off", PUMP_OFFS)
async def test_a_pump_off_is_recorded_in_the_spare_ledger_before_it_is_sent(
    rig, lock, monkeypatch, switch_off
):
    pump_on(rig)
    sending = switch_off(rig)
    seen = watch_first_byte(rig, monkeypatch)
    before = len(stored(rig.db.path))
    holder = lock()

    began = time.monotonic()
    result = await sending

    assert time.monotonic() - began < NO_WAIT
    assert result is True or result.state is CONFIRMED
    assert not pump_is_on(rig)
    [intent] = seen[0]
    assert (intent["state"], intent["channel"]) == ("maybe_sent", "pump")
    assert intent["planned_level"] == 0
    assert len(stored(rig.db.path)) == before
    holder.free()
    assert rig.service.ledger.catch_up()
    assert [item["state"] for item in stored(rig.db.path)[before:]] == ["confirmed"]
    assert stored(rig.db.path)[-1]["request_id"] == intent["request_id"]
    assert stored(spare_path(rig.db)) == []


async def test_a_protection_write_is_recorded_in_the_spare_ledger_before_it_is_sent(
    rig, lock, monkeypatch
):
    number = protection_right(rig)
    seen = watch_first_byte(rig, monkeypatch)
    holder = lock()

    record = await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "protect"))

    assert record.state is CONFIRMED
    assert rig.sim.config["device"]["light"]["mOnOff"] == 0
    assert [(item["request_id"], item["state"]) for item in seen[0]] == [("protect", "maybe_sent")]
    assert rig.service.receipt("protect") == record
    holder.free()
    assert rig.service.ledger.catch_up()
    assert stored(rig.db.path)[-1] == record.model_dump(mode="json")


async def test_the_events_of_a_lock_are_in_the_ledger_afterwards_with_their_own_time(rig, lock):
    pump_on(rig)
    rig.clock.advance(1)
    holder = lock()
    at = rig.clock.now()
    await by_operator(rig)
    await by_interlock(rig)
    rig.clock.advance(100)
    assert rig.service.operator_pressed_pump_off(at, at)
    holder.free()

    assert rig.service.ledger.catch_up()

    rows = rig.db.query("SELECT kind FROM control_events WHERE at = ? ORDER BY id", (at,))
    assert [row["kind"] for row in rows] == ["pump_off_command", "pump_off"]
    assert events_in(spare_path(rig.db), "pump_off") == []


# --- 7: the spare ledger cannot be written either ------------------------------------------------


def break_spare(rig) -> None:
    """The spare ledger takes no action record any more, though nobody holds its lock."""
    rig.service.ledger.spare.db.execute(
        "CREATE TRIGGER broken BEFORE INSERT ON control_actions"
        " BEGIN SELECT RAISE(FAIL, 'simulated I/O error'); END"
    )


@pytest.mark.parametrize("why", ["locked", "broken"])
@pytest.mark.parametrize("switch_off", PUMP_OFFS)
async def test_a_pump_off_is_sent_when_no_ledger_can_be_written(rig, lock, caplog, why, switch_off):
    pump_on(rig)
    sending = switch_off(rig)
    if why == "broken":
        break_spare(rig)
    else:
        lock(spare_path(rig.db))
    holder = lock()

    result = await sending

    assert result is True or result.state is CONFIRMED
    assert not pump_is_on(rig)
    assert stored(spare_path(rig.db)) == []
    assert '"planned_level":0' in caplog.text  # the log alone can fill the gap after a crash
    holder.free()
    assert rig.service.ledger.catch_up()
    last = stored(rig.db.path)[-1]
    assert (last["channel"], last["planned_level"], last["state"]) == ("pump", 0, "confirmed")


async def test_a_protection_write_waits_until_it_can_be_recorded(rig, lock):
    number = protection_right(rig)
    lock()
    spare = lock(spare_path(rig.db))

    with pytest.raises(Exception) as failed:
        await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "first"))

    assert not isinstance(failed.value, Denied)  # the tick must fail, not note a refusal
    assert rig.writes() == [] and rig.service.receipt("first") is None
    spare.free()
    record = await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "second"))
    assert record.state is CONFIRMED


async def test_a_protection_write_that_waited_while_the_spare_was_lost_is_voided(rig, lock):
    number = protection_right(rig)
    free, gate = await hold_gate(rig)
    lock()
    task = asyncio.create_task(rig.service.submit(rig.request(number, Channel.LIGHT, 0, "p")))
    await wait_until(lambda: rig.service.receipt("p") is not None)
    lock(spare_path(rig.db))
    free.set()

    with pytest.raises(Exception) as failed:
        await task

    await gate
    assert not isinstance(failed.value, Denied)
    assert rig.writes() == []
    assert rig.service.receipt("p").state is VOID


async def test_an_unconfirmed_pump_off_sets_the_interlock_in_memory(rig, lock):
    rig.sim.fail_off = True
    holder, _spare = lock(), lock(spare_path(rig.db))

    assert await rig.service.pump_off() is False

    assert rig.service.interlocked()
    holder.free()
    assert rig.service.ledger.catch_up()
    assert rig.db.one("SELECT value FROM control_meta WHERE key = 'interlock'")[0] == "1"


async def test_a_spare_ledger_that_cannot_be_opened_does_not_stop_the_start(rig, restart, lock):
    for path in spare_path(rig.db).parent.glob("control_late*"):
        path.unlink()
    spare_path(rig.db).mkdir()
    rig.service = restart()
    await rig.service.startup()
    pump_on(rig)
    holder = lock()

    assert await rig.service.pump_off() is True

    holder.free()
    assert rig.service.ledger.catch_up()
    assert stored(rig.db.path)[-1]["state"] == "confirmed"


# --- 8: every other write is refused -------------------------------------------------------------


def stage_level(rig):
    return rig.service.submit(rig.request(rig.stage_right(), Channel.LIGHT, 40, "x"))


def stage_pump_off(rig):
    return rig.service.submit(rig.request(rig.stage_right((Channel.PUMP,)), Channel.PUMP, 0, "x"))


def care_level(rig):
    return rig.service.submit(rig.request(care_right(rig), Channel.FAN, 1, "x"))


def manual_level(rig):
    number = rig.manual_right((Channel.LIGHT,))
    return rig.service.submit(rig.request(number, Channel.LIGHT, 40, "x"))


def hand_outlet(rig):
    return rig.service.submit(rig.request(hand_right(rig), Channel.LIGHT, 0, "x", outlet=1))


def device_test_level(rig):
    scope = RightScope(device_id="SIMULATED", channels=(Channel.LIGHT,))
    number = rig.service.grant(RightKind.TEST, scope, operator="alice")
    return rig.service.submit(rig.request(number, Channel.LIGHT, 40, "x"))


def watering(rig):
    return rig.service.irrigate(rig.request(rig.manual_right(), Channel.PUMP, 1, "x"), PUMP_SECONDS)


ORDINARY = [stage_level, stage_pump_off, care_level, manual_level, device_test_level, watering]


@pytest.mark.parametrize("write", [*ORDINARY, hand_outlet])
async def test_any_other_write_is_refused_during_the_lock(rig, lock, write):
    sending = write(rig)
    lock()

    with pytest.raises(Denied) as refused:
        await sending

    assert (refused.value.code, refused.value.reason) == ("unsettled", "ledger_locked")
    assert rig.writes() == [] and rig.service.receipt("x") is None
    assert stored(spare_path(rig.db)) == []


@pytest.mark.parametrize("write", ORDINARY)
async def test_the_same_write_works_after_the_lock(rig, lock, write):
    sending = write(rig)
    holder = lock()
    assert await rig.service.pump_off() is True  # something waits in the spare ledger
    holder.free()

    assert (await sending).state is CONFIRMED

    assert [item["state"] for item in stored(rig.db.path)] == ["confirmed", "confirmed"]


async def test_a_device_test_restore_is_refused(rig, lock):
    snapshot = await rig.service.snapshot(Channel.LIGHT)
    scope = RightScope(device_id="SIMULATED", channels=(Channel.LIGHT,))
    number = rig.service.grant(RightKind.TEST, scope, operator="alice")
    lock()

    with pytest.raises(Denied) as refused:
        await rig.service.restore(rig.request(number, Channel.LIGHT, snapshot.level), snapshot)

    assert refused.value.reason == "ledger_locked" and rig.writes() == []


async def test_a_write_that_waited_when_the_lock_came_is_voided_not_sent(rig, lock):
    free, gate = await hold_gate(rig)
    request = rig.request(rig.stage_right(), Channel.LIGHT, 40, "queued")
    task = asyncio.create_task(rig.service.submit(request))
    await wait_until(lambda: rig.service.receipt("queued") is not None)
    holder = lock()
    free.set()

    with pytest.raises(Denied) as refused:
        await task

    await gate
    assert refused.value.reason == "ledger_locked" and rig.writes() == []
    assert rig.service.receipt("queued").state is VOID
    holder.free()
    assert rig.service.ledger.catch_up()
    assert stored(rig.db.path)[-1]["state"] == "void"


async def test_a_watering_that_waited_when_the_lock_came_never_starts(rig, lock):
    free, gate = await hold_gate(rig)
    request = rig.request(rig.manual_right(), Channel.PUMP, 1, "pump")
    caller = asyncio.create_task(rig.service.irrigate(request, PUMP_SECONDS))
    await wait_until(lambda: rig.service.receipt("pump") is not None)
    lock()
    free.set()

    with pytest.raises(Denied) as refused:
        await caller

    await gate
    assert refused.value.reason == "ledger_locked"
    assert pump_writes(rig) == [] and not rig.service.irrigating()
    assert rig.service.receipt("pump").state is VOID
    assert rig.service.cooldown.elapsed() is None  # no run started


async def test_a_pump_off_during_the_lock_voids_a_waiting_watering(rig, lock):
    rig.bridge.settings = rig.bridge.settings.model_copy(update={"max_pump_seconds": 5})
    free, gate = await hold_gate(rig)
    caller = await waiting_run(rig, rig.manual_right())
    holder = lock()
    off = asyncio.create_task(rig.service.pump_off())
    await asyncio.sleep(0)
    free.set()

    record = await caller

    assert await off is True
    await gate
    assert (record.state, record.error_code) == (VOID, "void_cycle_ended")
    assert pump_writes(rig) == [0]
    holder.free()
    assert rig.service.ledger.catch_up()
    assert {item["request_id"]: item["state"] for item in stored(rig.db.path)}["pump"] == "void"


@pytest.mark.parametrize("change", ["grant", "handover", "onsite", "safety", "bump"])
async def test_rights_safety_and_the_onsite_check_are_refused(rig, lock, change):
    number = rig.stage_right()
    rig.service._set_interlock("irrigation-0")
    lock()

    with pytest.raises(Denied) as refused:
        if change == "grant":
            care_right(rig)
        elif change == "handover":
            await rig.service.handover(number, "test")
        elif change == "onsite":
            await rig.service.onsite_check("alice", "looked")
        elif change == "safety":
            protection_right(rig)
        else:
            rig.service.bump_recovery("test")

    assert refused.value.reason == "ledger_locked"
    assert rig.service.right(number).revoked_at is None and rig.service.interlocked()
    assert stored(spare_path(rig.db)) == []


async def test_an_unknown_action_stays_unsettled_during_the_lock(rig, lock):
    rig.sim.lose_replies = True
    await rig.service.submit(rig.request(rig.stage_right(), Channel.LIGHT, 40, "lost"))
    rig.sim.lose_replies = False
    await rig.refresh()
    holder = lock()

    left = await rig.service.reconcile_unsettled()

    assert [item.request_id for item in left] == ["lost"]
    holder.free()
    assert await rig.service.reconcile_unsettled() == ()


# --- 9: the lock comes while the pump runs -------------------------------------------------------


@pytest.mark.parametrize("spare_too", [False, True])
@pytest.mark.parametrize("confirmed", [True, False])
async def test_the_pump_goes_off_on_time_when_the_lock_comes_during_the_run(
    rig, lock, confirmed, spare_too
):
    request = rig.request(rig.manual_right(), Channel.PUMP, 1, "run")
    run = asyncio.create_task(rig.service.irrigate(request, 0.5))
    await wait_until(lambda: rig.sim.on_event.is_set() and not rig.service.gate.locked())
    rig.sim.fail_off = not confirmed
    holders = [lock()] + ([lock(spare_path(rig.db))] if spare_too else [])

    async with asyncio.timeout(NO_WAIT):
        record = await run

    assert record.state is (CONFIRMED if confirmed else UNKNOWN)
    assert rig.service.interlocked() is (not confirmed)
    assert rig.service.receipt("run") == record
    assert stored(rig.db.path)[-1]["state"] == "maybe_sent"
    for holder in holders:
        holder.free()
    assert rig.service.ledger.catch_up()
    assert stored(rig.db.path)[-1] == record.model_dump(mode="json")
    assert rig.service.interlocked() is (not confirmed)


async def test_the_result_of_any_command_already_sent_is_kept(rig, lock, monkeypatch):
    number = rig.stage_right()
    real, holders = rig.sim.send, []

    async def send(command):
        if command["method"] == "setConfigField" and not holders:
            holders.append(lock())
        await real(command)

    monkeypatch.setattr(rig.sim, "send", send)

    record = await rig.service.submit(rig.request(number, Channel.LIGHT, 40, "x"))

    assert record.state is CONFIRMED and rig.service.receipt("x") == record
    assert [item["state"] for item in stored(spare_path(rig.db))] == ["confirmed"]
    holders[0].free()
    assert rig.service.ledger.catch_up()
    assert stored(rig.db.path)[-1]["state"] == "confirmed"


# --- 10 and 11: waiting writes and repeated requests ---------------------------------------------


async def test_a_write_voided_by_protection_is_not_sent_after_the_lock(rig, lock):
    protect = protection_right(rig)
    free, gate = await hold_gate(rig)
    request = rig.request(rig.stage_right(), Channel.LIGHT, 40, "ordinary")
    ordinary = asyncio.create_task(rig.service.submit(request))
    await wait_until(lambda: rig.service.receipt("ordinary") is not None)
    holder = lock()
    first = asyncio.create_task(rig.service.submit(rig.request(protect, Channel.LIGHT, 0, "p")))
    await wait_until(lambda: rig.service.receipt("p") is not None)
    holder.free()
    free.set()

    with pytest.raises(Denied) as refused:
        await ordinary

    assert (await first).state is CONFIRMED
    await gate
    assert refused.value.reason == "right_voided"
    assert len(rig.writes()) == 1 and rig.sim.config["device"]["light"]["mOnOff"] == 0
    states = {item["request_id"]: item["state"] for item in stored(rig.db.path)}
    assert (states["ordinary"], states["p"]) == ("void", "confirmed")


async def test_a_repeated_request_is_sent_once(rig, lock):
    pump_on(rig)
    holder = lock()
    first = await rig.service.operator_pump_off(press())
    writes = len(rig.writes())

    assert await rig.service.operator_pump_off(press()) == first
    holder.free()
    assert await rig.service.operator_pump_off(press()) == first
    assert rig.service.ledger.catch_up()
    assert await rig.service.operator_pump_off(press()) == first

    assert len(rig.writes()) == writes
    assert [item["request_id"] for item in stored(rig.db.path)] == ["off"]


# --- 12: a crash ---------------------------------------------------------------------------------


class Crash(BaseException):
    """The process ends here."""


async def test_an_intent_left_by_a_crash_is_recovered_as_unknown(rig, lock, monkeypatch, restart):
    async def dies(_command):
        raise Crash

    holder = lock()
    with monkeypatch.context() as patch:
        patch.setattr(rig.sim, "send", dies)
        patch.setattr(rig.service, "_set_interlock", lambda _id: None)  # the process is gone
        with pytest.raises(Crash):
            await rig.service.operator_pump_off(press())
    holder.free()

    rig.service = restart()
    assert rig.service.receipt("off").state is ActionState.MAYBE_SENT
    await rig.service.startup()

    [record] = stored(rig.db.path)
    assert (record["request_id"], record["state"]) == ("off", "unknown")
    assert rig.service.interlocked()
    assert len(events_in(rig.db.path, "pump_off_command")) == 1


async def test_an_intent_not_marked_sent_is_voided_after_a_crash(rig, lock, restart):
    free, gate = await hold_gate(rig)
    holder = lock()
    task = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    holder.free()
    rig.service = restart()

    await rig.service.startup()

    assert [item["state"] for item in stored(rig.db.path)] == ["void"]
    assert not rig.service.interlocked() and rig.writes() == []
    task.cancel()
    free.set()
    await asyncio.gather(task, gate, return_exceptions=True)


@pytest.mark.parametrize("emptied", [False, True])
async def test_a_crash_after_the_merge_repeats_nothing(rig, lock, restart, emptied):
    rig.sim.fail_off = True
    holder = lock()
    assert await rig.service.pump_off() is False
    rig.sim.fail_off = False
    holder.free()
    spare = None if emptied else lock(spare_path(rig.db))  # the process ends before it is empty
    assert rig.service.ledger.catch_up()
    if spare is not None:
        spare.free()
        assert len(stored(spare_path(rig.db))) == 1
    ids = [item["request_id"] for item in stored(rig.db.path)]
    with rig.db.transaction():  # an on-site check of the old process, without its next step
        rig.db.execute("UPDATE control_meta SET value = '0' WHERE key = 'interlock'")

    rig.service = restart()

    assert not rig.service.interlocked()  # what was merged is not read again
    assert rig.service.ledger.catch_up()
    assert [item["request_id"] for item in stored(rig.db.path)] == ids
    assert len(events_in(rig.db.path, "interlock")) == 1
    assert stored(spare_path(rig.db)) == []


async def test_a_spare_ledger_not_emptied_does_not_come_back_in_the_next_lock(rig, lock):
    rig.sim.fail_off = True
    holder = lock()
    assert await rig.service.pump_off() is False
    rig.sim.fail_off = False
    holder.free()
    spare = lock(spare_path(rig.db))
    assert await rig.service.pump_off() is True  # clears the interlock
    assert not rig.service.interlocked()
    spare.free()
    lock()

    assert await rig.service.pump_off() is True

    assert not rig.service.interlocked()
    assert len(stored(spare_path(rig.db))) == 1


# --- the interlock -------------------------------------------------------------------------------


async def test_a_confirmed_pump_off_counts_although_the_interlock_cannot_be_cleared(rig, lock):
    await interlock(rig)
    rig.sim.fail_off = False
    holder = lock()

    assert await rig.service.pump_off() is True

    assert rig.service.interlocked() and rig.service.ledger_locked()
    assert rig.service.unsettled_actions() != ()
    holder.free()
    assert not rig.service.ledger_locked()
    assert rig.service.interlocked()  # only a new confirmed pump-off clears it
    assert await rig.service.pump_off() is True
    assert not rig.service.interlocked() and rig.service.unsettled_actions() == ()


# --- 14: a full disk is not a lock ---------------------------------------------------------------


async def test_a_full_disk_does_not_use_the_spare_ledger(rig):
    rig.db.execute(f"PRAGMA max_page_count = {rig.db.one('PRAGMA page_count')[0]}")

    with pytest.raises(sqlite3.OperationalError, match="full"):
        for _ in range(200):  # until the file's own free pages are used up
            await rig.service.pump_off()

    assert stored(spare_path(rig.db)) == []


async def test_a_pump_on_that_cannot_be_recorded_on_a_full_disk_tells_the_real_error(
    rig, monkeypatch
):
    real = rig.service.ledger.update_action

    def full(record):
        if record.state is ActionState.MAYBE_SENT:
            raise sqlite3.OperationalError("database or disk is full")
        real(record)

    monkeypatch.setattr(rig.service.ledger, "update_action", full)
    rig.sim.fail_off = True  # also when a pump-off could not be confirmed now
    request = rig.request(rig.manual_right(), Channel.PUMP, 1, "run")

    with pytest.raises(sqlite3.OperationalError, match="full"):
        await rig.service.irrigate(request, PUMP_SECONDS)

    assert pump_writes(rig) == [] and not rig.service.irrigating()
    assert not rig.service.interlocked()


# --- the edge ------------------------------------------------------------------------------------


async def test_the_edge_is_not_armed_for_a_watering_that_cannot_start(edge):
    request = edge.pump(edge.manual_right())
    holder = Holder(edge.service.db.path)  # nothing has met the lock yet
    try:
        with pytest.raises(Denied) as refused:
            await edge.service.irrigate(request, PUMP_SECONDS)
    finally:
        holder.free()

    assert refused.value.reason == "ledger_locked"
    assert edge.calls == [] and edge.session.held == []


async def test_an_edge_report_waits_on_the_edge_until_it_can_be_recorded(edge):
    report = {"request_id": "run-1", "at": 5.0, "sent": True, "error": None}
    edge.session.edge_events = (report,)
    holder = Holder(edge.service.db.path)
    try:
        assert await edge.service.take_edge_events() == ()
        assert edge.session.edge_events == (report,)  # not told to forget it
    finally:
        holder.free()

    [taken] = await edge.service.take_edge_events()

    assert taken["request_id"] == "run-1"
