"""The control ledger cannot be written because the disk is full, the file is read-only or damaged,
or the disk reports errors (design 2026-12-23-full-disk-pump-off): a pump-off always reaches the
device, a protection write only with a record on disk, and nothing else is sent."""

import asyncio
import sqlite3
from pathlib import Path

import pytest
from full_disk_support import (
    CONSTRAINT,
    FULL,
    HOW,
    IOERR,
    Faulty,
    break_db,
    damage,
    fill,
    sqlite_error,
)
from locked_ledger_support import (
    care_right,
    events_in,
    protection_right,
    spare_path,
    stored,
    watch_first_byte,
)
from test_control_interlock import interlock
from test_control_locked_ledger import (
    ORDINARY,
    PUMP_OFFS,
    by_interlock,
    by_operator,
    by_watchdog,
    hand_outlet,
    never_wait,  # noqa: F401  # used for every test here
    press,
    pump_is_on,
    pump_on,
    stage_level,
    watering,
)
from test_control_pump_off_voids_waiting import hold_gate, pump_writes, wait_until

from growbridge.archive.models import ActionState, Channel
from growbridge.control.late_ledger import MEMORY_ACTIONS, PROBE_SECONDS, NotRecorded
from growbridge.ports import Denied

CONFIRMED, VOID, UNKNOWN = ActionState.CONFIRMED, ActionState.VOID, ActionState.UNKNOWN
THREE = [by_interlock, by_watchdog, by_operator]
MENDED = ("full", "readonly", "io")
CAUSE = {"full": "full", "readonly": "readonly", "io": "io", "damaged": "damaged"}


def spare(rig):
    return rig.service.ledger.spare.db


def records(rig) -> list[dict]:
    """The ledger's own actions, without the filler."""
    return stored(
        rig.db.path, "SELECT record FROM control_actions WHERE state != 'filler' ORDER BY rowid"
    )


def confirmed(result) -> bool:
    return result is True or getattr(result, "state", None) is CONFIRMED


# --- 2: the spare ledger has room ----------------------------------------------------------------


@pytest.mark.parametrize("switch_off", PUMP_OFFS)
@pytest.mark.parametrize("how", MENDED)
async def test_a_pump_off_is_recorded_in_the_spare_ledger_then_sent(
    rig, monkeypatch, how, switch_off
):
    pump_on(rig)
    sending = switch_off(rig)
    seen = watch_first_byte(rig, monkeypatch)
    mend = break_db(rig.db, how)

    result = await sending

    assert confirmed(result) and not pump_is_on(rig) and pump_writes(rig) == [0]
    [intent] = seen[0]
    assert (intent["state"], intent["channel"], intent["planned_level"]) == (
        "maybe_sent",
        "pump",
        0,
    )
    assert rig.service.ledger.unwritable == CAUSE[how] and records(rig) == []
    mend()
    rig.clock.advance(PROBE_SECONDS)
    assert rig.service.ledger.catch_up() and rig.service.ledger.unwritable is None
    [kept] = records(rig)
    assert (kept["request_id"], kept["state"]) == (intent["request_id"], "confirmed")
    assert stored(spare_path(rig.db)) == []
    if switch_off in (by_interlock, by_watchdog):
        [event] = events_in(rig.db.path, "pump_off")
        assert event["confirmed"] is True and event["request_id"] == kept["request_id"]


@pytest.mark.parametrize("switch_off", THREE)
async def test_a_damaged_ledger_holds_no_pump_off_back_and_is_not_written_again(
    rig, monkeypatch, switch_off
):
    pump_on(rig)
    seen = watch_first_byte(rig, monkeypatch)
    damage(rig.db)
    before = Path(rig.db.path).read_bytes()

    assert confirmed(await switch_off(rig))

    assert not pump_is_on(rig) and pump_writes(rig) == [0]
    assert [item["state"] for item in seen[0]] == ["maybe_sent"]
    assert rig.service.interlocked() and not rig.service.transport_stopped()
    assert rig.service.ledger.unwritable == "damaged"
    for _ in range(3):
        rig.clock.advance(60)
        assert not rig.service.ledger.catch_up()
        assert await rig.service.pump_off() is True
    assert pump_writes(rig) == [0] * 4
    assert rig.service.interlocked()
    assert Path(rig.db.path).read_bytes() == before
    assert len(stored(spare_path(rig.db))) == 4  # kept for a start on a repaired file


async def test_a_host_never_read_from_a_damaged_ledger_sends_nothing(rig, restart):
    """Another program may be the one that controls this device."""
    fresh = restart()
    damage(rig.db)

    with pytest.raises(sqlite3.DatabaseError):
        await fresh.pump_off()

    assert rig.writes() == []


@pytest.mark.parametrize("how", MENDED)
async def test_a_protection_write_is_recorded_in_the_spare_ledger_then_sent(rig, monkeypatch, how):
    number = protection_right(rig)
    seen = watch_first_byte(rig, monkeypatch)
    mend = break_db(rig.db, how)

    record = await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "protect"))

    assert record.state is CONFIRMED and len(rig.writes()) == 1
    assert rig.sim.config["device"]["light"]["mOnOff"] == 0
    assert [(item["request_id"], item["state"]) for item in seen[0]] == [("protect", "maybe_sent")]
    mend()
    assert rig.service.ledger.catch_up()
    assert records(rig)[-1] == record.model_dump(mode="json")


async def test_protection_cannot_be_sent_from_a_damaged_ledger(rig):
    """The approved rules and the right cannot be read: the tick fails, as before."""
    number = protection_right(rig)
    damage(rig.db)

    with pytest.raises(sqlite3.DatabaseError):
        await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "protect"))

    assert rig.writes() == []


# --- 3: no ledger can be written -----------------------------------------------------------------


@pytest.mark.parametrize("switch_off", THREE)
@pytest.mark.parametrize("how", HOW)
async def test_a_pump_off_is_sent_when_neither_ledger_can_be_written(rig, caplog, how, switch_off):
    pump_on(rig)
    mend_spare = break_db(spare(rig), "io" if how == "damaged" else how)
    mend = break_db(rig.db, how)

    assert confirmed(await switch_off(rig))

    assert not pump_is_on(rig) and pump_writes(rig) == [0]
    assert '"planned_level":0' in caplog.text and '"state":"confirmed"' in caplog.text
    if how == "damaged":
        return
    mend()
    mend_spare()
    assert rig.service.ledger.catch_up()
    [kept] = records(rig)
    assert (kept["channel"], kept["planned_level"], kept["state"]) == ("pump", 0, "confirmed")


@pytest.mark.parametrize("how", MENDED)
async def test_protection_waits_until_it_can_be_recorded(rig, how):
    number = protection_right(rig)
    mend_spare = break_db(spare(rig), how)
    break_db(rig.db, how)

    with pytest.raises(NotRecorded):
        await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "first"))

    assert rig.writes() == [] and rig.service.receipt("first") is None
    mend_spare()
    record = await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "second"))
    assert record.state is CONFIRMED and len(rig.writes()) == 1


async def test_protection_that_waited_when_both_filled_up_is_voided(rig):
    number = protection_right(rig)
    free, gate = await hold_gate(rig)
    task = asyncio.create_task(rig.service.submit(rig.request(number, Channel.LIGHT, 0, "p")))
    await wait_until(lambda: rig.service.receipt("p") is not None)
    Faulty(rig.db, FULL), Faulty(spare(rig), FULL)
    free.set()

    with pytest.raises(NotRecorded):
        await task

    await gate
    receipt = rig.service.receipt("p")
    assert rig.writes() == [] and receipt.state is VOID


# --- 5: every other write is refused -------------------------------------------------------------


@pytest.mark.parametrize("write", [*ORDINARY, hand_outlet])
@pytest.mark.parametrize("how", HOW)
async def test_any_other_write_is_refused_and_sends_nothing(rig, how, write):
    sending = write(rig)
    mend = break_db(rig.db, how)

    with pytest.raises((Denied, sqlite3.Error)) as refused:
        await sending

    assert rig.writes() == [] and not rig.service.irrigating()
    if how == "damaged":  # not even readable
        return
    assert (refused.value.code, refused.value.reason) == ("unsettled", "ledger_unwritable")
    assert stored(spare_path(rig.db)) == [] and records(rig) == []
    mend()
    for right in rig.service.rights_at_rest():
        await rig.service.handover(right.number, "test")
    assert (await write(rig)).state is CONFIRMED  # the next write works, at once


@pytest.mark.parametrize("change", ["grant", "handover", "onsite", "safety", "bump"])
async def test_rights_and_safety_are_refused_and_stay_as_they_were(rig, change):
    number = rig.stage_right()
    rig.service._set_interlock("irrigation-0")
    Faulty(rig.db, FULL)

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

    assert refused.value.reason == "ledger_unwritable"
    assert rig.service.right(number).revoked_at is None and rig.service.interlocked()
    assert [right.number for right in rig.service.rights_at_rest()] == [number]
    assert rig.writes() == [] and stored(spare_path(rig.db)) == []


async def test_a_really_full_ledger_refuses_and_works_again_once_there_is_space(rig):
    number = rig.stage_right()
    mend = break_db(rig.db, "full")

    with pytest.raises(Denied) as refused:
        await rig.service.submit(rig.request(number, Channel.LIGHT, 40, "a"))
    with pytest.raises(Denied) as kept:
        await rig.service.handover(number, "test")

    assert refused.value.__cause__.sqlite_errorcode == FULL
    assert kept.value.__cause__.sqlite_errorcode == FULL
    assert rig.writes() == [] and not rig.db.connection.in_transaction
    mend()
    record = await rig.service.submit(rig.request(number, Channel.LIGHT, 40, "a"))
    assert record.state is CONFIRMED and len(rig.writes()) == 1
    await rig.service.handover(number, "test")
    assert rig.service.right(number).revoked_at is not None


async def test_rights_at_rest_says_nothing_about_a_damaged_ledger(rig):
    rig.stage_right()
    damage(rig.db)
    with pytest.raises(sqlite3.DatabaseError):
        rig.service.rights_at_rest()

    assert rig.service.rights_at_rest() is None  # known by now


async def test_a_ledger_that_cannot_be_read_counts_as_interlocked(rig):
    Faulty(rig.db, IOERR, lambda sql, _params: "FROM control_meta" in sql)

    assert rig.service.interlocked() and not rig.service.transport_stopped()
    assert rig.service.pump_off_clearance(0.0) is None
    with pytest.raises((Denied, sqlite3.Error)):
        await stage_level(rig)
    assert rig.writes() == []


# --- 6: each single write of a pump-off fails ----------------------------------------------------


def state_is(state):
    """Picks the statement that stores an action in ``state``."""
    return lambda sql, params: "control_actions" in sql and state in params and "SELECT" not in sql


def meta_is(key):
    return lambda sql, params: "INTO control_meta" in sql and params[:1] == (key,)


def event_is(kind):
    return lambda sql, params: "INTO control_events" in sql and kind in params


STEPS = {
    "intent": state_is("pending"),
    "maybe sent": state_is("maybe_sent"),
    "confirmed": state_is("confirmed"),
    "unknown": state_is("unknown"),
    "failed": state_is("failed"),
    "interlock": meta_is("interlock"),
    "pump_off": event_is("pump_off"),
    "interlock event": event_is("interlock"),
    "press": event_is("pump_off_command"),
}


@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize("device_answers", [True, False])
@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("switch_off", THREE)
async def test_no_single_write_holds_a_pump_off_back(rig, switch_off, step, device_answers, both):
    if device_answers:
        pump_on(rig)
    rig.sim.fail_off = not device_answers
    Faulty(rig.db, FULL, STEPS[step])
    if both:
        Faulty(spare(rig), IOERR, STEPS[step])

    assert confirmed(await switch_off(rig)) is device_answers

    assert pump_writes(rig) and set(pump_writes(rig)) == {0}
    assert rig.service.interlocked() is not device_answers
    sent = len(rig.writes())
    if not device_answers:  # sent again, though the ledger still fails
        rig.sim.fail_off = False
        assert await rig.service.pump_off() is True
        assert len(rig.writes()) == sent + 1


@pytest.mark.parametrize("table", ["control_actions", "control_meta", "control_host"])
@pytest.mark.parametrize("switch_off", THREE)
async def test_no_single_read_holds_a_pump_off_back(rig, switch_off, table):
    pump_on(rig)
    Faulty(rig.db, IOERR, lambda sql, _params: "SELECT" in sql and f"FROM {table}" in sql)

    assert confirmed(await switch_off(rig))

    assert not pump_is_on(rig) and pump_writes(rig) == [0]


# --- 7: a watering -------------------------------------------------------------------------------


@pytest.mark.parametrize("spare_too", [False, True])
@pytest.mark.parametrize("answers", [True, False])
@pytest.mark.parametrize("how", HOW)
async def test_the_pump_goes_off_on_time_when_the_disk_fills_up_during_the_run(
    rig, how, answers, spare_too
):
    run = asyncio.create_task(watering(rig))
    await wait_until(lambda: rig.sim.on_event.is_set() and not rig.service.gate.locked())
    rig.sim.fail_off = not answers
    mends = [break_db(spare(rig), "io")] if spare_too else []
    mends.append(break_db(rig.db, how))

    record = await run

    assert record.state is (CONFIRMED if answers else UNKNOWN)
    assert pump_writes(rig)[0] == 1 and set(pump_writes(rig)[1:]) == {0}
    assert pump_is_on(rig) is not answers and not rig.service.irrigating()
    if how == "damaged":
        assert rig.service.interlocked()
        return
    assert rig.service.interlocked() is not answers
    for mend in mends:
        mend()
    assert rig.service.ledger.catch_up()
    assert records(rig) == [record.model_dump(mode="json")]
    assert rig.service.interlocked() is not answers


async def test_a_pump_on_that_cannot_be_marked_sent_is_not_sent(rig):
    """The intent was stored, then the disk was full. The failed start is no start: no cooldown."""
    Faulty(rig.db, FULL, STEPS["maybe sent"])
    rig.sim.fail_off = True  # also when a pump-off could not be confirmed now

    with pytest.raises(Denied) as refused:
        await watering(rig)

    assert refused.value.reason == "ledger_unwritable"
    assert refused.value.__cause__.sqlite_errorcode == FULL
    assert rig.writes() == [] and not rig.service.interlocked()
    assert not rig.service.irrigating() and rig.service.cooldown.elapsed() is None
    assert rig.service.receipt("x").state is VOID


async def test_a_pump_off_voids_a_waiting_watering_on_a_full_disk(rig):
    free, gate = await hold_gate(rig)
    caller = asyncio.create_task(watering(rig))
    await wait_until(lambda: rig.service.receipt("x") is not None)
    fill(rig.db)
    off = asyncio.create_task(rig.service.pump_off())
    await asyncio.sleep(0)
    free.set()

    record = await caller

    assert await off is True and record.state is VOID
    await gate
    assert pump_writes(rig) == [0]


async def test_protection_voids_a_waiting_write_when_the_disk_fills_up(rig):
    """The void fails in the middle of its step: it is then kept in the spare ledger."""
    protect = protection_right(rig)
    free, gate = await hold_gate(rig)
    ordinary = asyncio.create_task(stage_level(rig))
    await wait_until(lambda: rig.service.receipt("x") is not None)
    fault = Faulty(rig.db, FULL)
    first = asyncio.create_task(rig.service.submit(rig.request(protect, Channel.LIGHT, 0, "p")))
    await wait_until(lambda: rig.service.receipt("p") is not None)
    fault.stop()
    free.set()

    with pytest.raises(Denied) as refused:
        await ordinary

    assert (await first).state is CONFIRMED and refused.value.reason == "right_voided"
    await gate
    assert len(rig.writes()) == 1 and rig.sim.config["device"]["light"]["mOnOff"] == 0


# --- 8: a mistake of the program -----------------------------------------------------------------


@pytest.mark.parametrize("error", ["constraint", "program"])
@pytest.mark.parametrize("name", ["insert_action", "update_action", "event", "unsettled"])
@pytest.mark.parametrize("switch_off", THREE)
async def test_a_mistake_of_the_program_is_raised_after_the_pump_off(
    rig, monkeypatch, switch_off, name, error
):
    pump_on(rig)

    def broken(*_args, **_kwargs):
        if error == "program":
            raise TypeError("simulated mistake")
        raise sqlite3.IntegrityError("simulated constraint")

    monkeypatch.setattr(rig.service.ledger, name, broken)
    if switch_off is by_operator and name == "event":  # the note of the press is only logged
        assert confirmed(await switch_off(rig))
    else:
        with pytest.raises((TypeError, sqlite3.IntegrityError), match="simulated"):
            await switch_off(rig)

    assert not pump_is_on(rig) and pump_writes(rig) == [0]


@pytest.mark.parametrize("name", ["set_meta", "event"])
async def test_a_mistake_never_loses_the_interlock_nor_leaves_the_run_open(rig, monkeypatch, name):
    run = asyncio.create_task(watering(rig))
    await wait_until(lambda: rig.sim.on_event.is_set() and not rig.service.gate.locked())
    rig.sim.fail_off = True

    def broken(*_args, **_kwargs):
        raise TypeError("simulated mistake")

    monkeypatch.setattr(rig.service.ledger, name, broken)
    with pytest.raises(TypeError):
        await run

    assert rig.service.interlocked() and not rig.service.irrigating()


async def test_a_pump_on_is_not_sent_after_a_mistake_of_the_program(rig):
    Faulty(rig.db, CONSTRAINT, STEPS["maybe sent"])

    with pytest.raises(sqlite3.IntegrityError):
        await watering(rig)

    assert rig.writes() == [] and rig.service.cooldown.elapsed() is None


# --- 9 and 12: the disk is full now and then, and a commit that failed only in name ---------------


async def test_a_disk_that_is_full_now_and_then_keeps_every_fact_once_and_in_order(rig):
    writes = {"count": 0}

    def every_other(sql, _params):
        if not sql.startswith(("INSERT", "UPDATE")):
            return False
        writes["count"] += 1
        return writes["count"] % 2 == 1

    fault = Faulty(rig.db, FULL, every_other)
    ids = []
    for _ in range(50):
        rig.clock.advance(1)
        assert await rig.service.pump_off() is True
        ids.append(rig.service.last_pump_off_id())
    fault.stop()

    assert rig.service.ledger.catch_up()
    kept = records(rig)
    assert [item["request_id"] for item in kept] == ids
    assert {item["state"] for item in kept} == {"confirmed"}
    assert [event["request_id"] for event in events_in(rig.db.path, "pump_off")] == ids
    assert stored(spare_path(rig.db)) == []
    assert pump_writes(rig) == [0] * 50


async def test_a_commit_that_reports_an_error_but_is_stored_repeats_nothing(rig, restart):
    """An I/O error at the commit: the file may hold it all the same after a power cut."""

    class Liar(Faulty):
        def execute(self, sql, params=()):
            found = self.real.execute(sql, params)
            if sql == "COMMIT" and len(self.failed) < 1:
                self.failed.append(sql)
                raise sqlite_error(IOERR)
            return found

    fault = Faulty(rig.db, FULL)
    assert await rig.service.pump_off() is True
    fault.stop()
    liar = Liar(rig.db, IOERR)
    assert not rig.service.ledger.catch_up()  # stored, but told otherwise
    liar.stop()
    fault = Faulty(rig.db, FULL)
    assert await rig.service.pump_off() is True  # waits behind it
    fault.stop()

    fresh = restart()  # the process ended here
    await fresh.startup()

    kept = [item["request_id"] for item in records(rig)]
    assert len(kept) == len(set(kept)) == 2
    assert len(events_in(rig.db.path, "pump_off")) == 2


async def test_only_a_real_write_ends_it(rig):
    """An empty transaction works on a full disk; and with nothing waiting it is tried again only
    every few seconds."""
    fault = Faulty(rig.db, FULL)
    with pytest.raises(Denied):
        rig.stage_right()
    ledger = rig.service.ledger
    fault.failed.clear()
    assert ledger.unwritable == "full"
    assert [ledger.catch_up() for _ in range(3)] == [False] * 3 and fault.failed == []

    rig.clock.advance(PROBE_SECONDS)
    assert not ledger.catch_up() and len(fault.failed) == 1
    fault.stop()
    assert not ledger.catch_up()
    rig.clock.advance(PROBE_SECONDS)
    assert ledger.catch_up() and ledger.unwritable is None


# --- memory --------------------------------------------------------------------------------------


async def test_memory_keeps_a_limited_number_and_the_interlock(rig, monkeypatch, caplog):
    assert MEMORY_ACTIONS == 5000
    monkeypatch.setattr("growbridge.control.late_ledger.MEMORY_ACTIONS", 3)
    fault, other = Faulty(rig.db, FULL), Faulty(spare(rig), FULL)
    rig.sim.fail_off = True
    assert await rig.service.pump_off() is False
    unconfirmed = rig.service.last_pump_off_id()
    rig.sim.fail_off = False
    ids = []
    for _ in range(5):
        rig.clock.advance(1)
        assert await rig.service.pump_off() is True
        ids.append(rig.service.last_pump_off_id())

    assert rig.service.interlocked() and "given up" in caplog.text
    fault.stop(), other.stop()
    assert rig.service.ledger.catch_up()
    assert [item["request_id"] for item in records(rig)] == [unconfirmed, *ids[-2:]]
    assert rig.service.interlocked()


async def test_memory_stays_bounded_while_no_pump_off_is_confirmed(rig, monkeypatch):
    """Each one leaves an action and two events; of what is given up the first interlock stays."""
    monkeypatch.setattr("growbridge.control.late_ledger.MEMORY_ACTIONS", 5)
    fault, other = Faulty(rig.db, FULL), Faulty(spare(rig), FULL)
    rig.sim.fail_off = True
    rig.bridge.readback_interval = 0
    ids = []
    for _ in range(40):
        rig.clock.advance(1)
        assert await rig.service.pump_off() is False
        ids.append(rig.service.last_pump_off_id())

    ledger = rig.service.ledger
    for held in (ledger._waiting, ledger._missing):
        assert list(held.actions) == ids[-5:]
        kinds = [event.kind for event in held.events]
        assert kinds.count("pump_off") == 5 and kinds.count("interlock") == 6
        first = next(event for event in held.events if event.kind == "interlock")
        assert first.detail["request_id"] == ids[0]
    assert rig.service.interlocked()
    fault.stop(), other.stop()
    assert ledger.catch_up() and rig.service.interlocked()
    kept = [event["request_id"] for event in events_in(rig.db.path, "interlock")]
    assert kept == [ids[0], *ids[-5:]]


async def test_facts_only_in_memory_reach_the_spare_ledger_with_the_next_one(rig):
    fill(rig.db)
    fault = Faulty(spare(rig), FULL)
    assert await rig.service.pump_off() is True
    first = rig.service.last_pump_off_id()
    fault.stop()
    assert stored(spare_path(rig.db)) == []

    assert await rig.service.pump_off() is True

    kept = stored(spare_path(rig.db))
    assert [item["request_id"] for item in kept] == [first, rig.service.last_pump_off_id()]


async def test_a_record_that_fits_alone_is_stored_although_the_missing_ones_do_not(rig):
    """A protection write needs its record on disk; many old ones must not keep it off."""
    number = protection_right(rig)
    fill(rig.db)
    fault = Faulty(spare(rig), FULL)
    assert await rig.service.pump_off() is True
    old = rig.service.last_pump_off_id()
    fault.picks = lambda sql, params: old in params  # only that one does not fit

    record = await rig.service.submit(rig.request(number, Channel.LIGHT, 0, "protect"))

    assert record.state is CONFIRMED and pump_writes(rig) == [0] and len(rig.writes()) == 2
    kept = stored(spare_path(rig.db))
    assert [(item["request_id"], item["state"]) for item in kept] == [("protect", "confirmed")]
    fault.stop()
    assert await rig.service.pump_off() is True
    assert {item["request_id"] for item in stored(spare_path(rig.db))} >= {old, "protect"}


async def test_a_confirmed_pump_off_clears_the_interlock_only_once_it_can_be_stored(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    mend = break_db(rig.db, "full")

    assert await rig.service.pump_off() is True

    assert rig.service.interlocked() and rig.service.ledger_locked()
    mend()
    assert not rig.service.ledger_locked()
    assert rig.service.interlocked()  # the merge clears nothing
    assert await rig.service.operator_pump_off(press("later"))
    assert rig.service.interlocked()  # nor does a person's pump-off
    assert await rig.service.pump_off() is True
    assert not rig.service.interlocked()


async def test_the_recovery_number_read_last_counts_while_it_cannot_be_read(rig):
    """For the operator's session; a write right is still checked against the ledger itself."""
    number = rig.stage_right()
    raised = rig.service.bump_recovery("test")
    Faulty(rig.db, IOERR, lambda sql, _params: "FROM control_meta" in sql)

    assert rig.service.recovery_number() == raised
    with pytest.raises((Denied, sqlite3.Error)):
        await rig.service.submit(rig.request(number, Channel.LIGHT, 40))
    assert rig.writes() == []
