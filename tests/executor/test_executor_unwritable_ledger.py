"""The executor while the control ledger cannot be written (a full disk, a read-only or damaged
file, I/O errors): the interlock's pump-off, the watchdog and the protection rules go on."""

import sqlite3
from pathlib import Path

import pytest
from full_disk_support import FULL, HOW, IOERR, PAGE, Faulty, break_db
from test_executor_interlock_resend import pump_offs
from test_executor_locked_ledger import about_to_trip, light, second, switch_offs

from growbridge.archive.models import ActionRecord, ActionState, Channel
from growbridge.control.service import PUMP_OFF_TRIES
from growbridge.ports import Denied

MENDED = ("full", "readonly", "io")


def spare(rig):
    return rig.control.ledger.spare.db


def outlet(rig) -> int:
    return rig.sim.config["outlet"]["O4"]["mOnOff"]


def damage_actions(db) -> None:
    """The first page of the table ``control_actions`` is nonsense, as a new look finds it."""
    root = db.one("SELECT rootpage FROM sqlite_master WHERE name = 'control_actions'")[0]
    assert db.one("PRAGMA page_size")[0] == PAGE
    db.connection.close()  # the write-ahead log is in the file now, and nothing is cached
    with Path(db.path).open("r+b") as file:
        file.seek((root - 1) * PAGE)
        file.write(b"\xa5" * PAGE)
    db.connection = sqlite3.connect(db.path, isolation_level=None, check_same_thread=False)
    db.connection.row_factory = sqlite3.Row


async def interlocked_and_broken(rig, how):
    """The interlock set, the ledger broken, and the next pump-off confirmed."""
    await rig.start()
    await rig.interlock()
    rig.sim.fail_off = False
    mend = break_db(rig.control.db, how)
    assert await second(rig) == 1
    assert rig.control.interlocked()
    return mend


@pytest.mark.parametrize("how", MENDED)
async def test_a_confirmed_pump_off_is_repeated_every_30_s_until_it_can_be_stored(rig, how):
    mend = await interlocked_and_broken(rig, how)
    assert pump_offs(rig)[-1]["confirmed"] is True

    sent = [await second(rig) for _ in range(45)]

    assert [i + 1 for i, count in enumerate(sent) if count] == [30]
    mend()
    assert await second(rig) == 1  # at once, and it clears the interlock
    assert not rig.control.interlocked()
    assert await second(rig) == 0


@pytest.mark.parametrize("how", HOW)
async def test_an_unconfirmed_pump_off_is_sent_on_every_tick(rig, how):
    await rig.start()
    await rig.interlock()
    await rig.pass_time(1)
    await rig.tick()  # the stage is told before
    break_db(spare(rig), "io")
    break_db(rig.control.db, how)

    before = switch_offs(rig)
    for _ in range(3):
        await rig.pass_time(1)
        try:
            await rig.tick()
        except sqlite3.DatabaseError:  # a damaged file: the rest of the tick cannot be read
            assert how == "damaged"

    assert switch_offs(rig) - before == 3 * PUMP_OFF_TRIES


@pytest.mark.parametrize("spare_too", [False, True])
@pytest.mark.parametrize("how", HOW)
async def test_the_pump_found_on_is_switched_off(rig, how, spare_too):
    await rig.start()
    await rig.tick()
    if spare_too:
        break_db(spare(rig), "io")
    break_db(rig.control.db, how)
    rig.sim.external_change("outlet", "O4", mOnOff=1)
    before = switch_offs(rig)
    await rig.pass_time(1)

    try:
        await rig.tick()
    except sqlite3.DatabaseError:
        assert how == "damaged"

    assert outlet(rig) == 0 and switch_offs(rig) == before + 1


@pytest.mark.parametrize("how", MENDED)
async def test_a_protection_rule_acts(rig, how):
    await rig.start()
    await about_to_trip(rig)
    break_db(rig.control.db, how)

    await rig.tick()

    assert await light(rig) == 0 and rig.sim.config["device"]["light"]["mOnOff"] == 0


async def test_a_protection_rule_acts_at_the_next_tick_with_a_record(rig):
    """Neither ledger takes the record: not sent, the tick fails; sent once one of them does."""
    await rig.start()
    await about_to_trip(rig)
    Faulty(rig.control.db, FULL)
    other = Faulty(spare(rig), FULL)
    with pytest.raises(Exception, match="neither the control ledger"):
        await rig.tick()
    assert await light(rig) == 60

    other.stop()
    await rig.pass_time(1)
    await rig.tick()

    assert await light(rig) == 0


async def test_a_read_error_of_one_tick_only_delays_protection(rig):
    await rig.start()
    await about_to_trip(rig)
    before = len(rig.written())
    fault = Faulty(rig.control.db, IOERR, lambda sql, _params: sql.lstrip().startswith("SELECT"))
    with pytest.raises(sqlite3.OperationalError):
        await rig.tick()
    assert ("light", 0) not in rig.written()[before:] and await light(rig) == 60

    fault.stop()
    await rig.pass_time(1)
    await rig.tick()

    assert ("light", 0) in rig.written()[before:] and await light(rig) == 0


async def test_protection_acts_from_a_damaged_ledger_whose_rules_can_be_read(rig):
    """Only the table of the actions is damaged; the rules, the write right and the index of the
    request ids are not. The wiki tells people not to count on it."""
    await rig.start()
    await about_to_trip(rig)
    damage_actions(rig.control.db)
    before = len(rig.written())

    with pytest.raises(Denied, match="cannot be written"):  # a later step of the tick
        await rig.tick()

    assert rig.control.ledger.damaged()
    assert ("light", 0) in rig.written()[before:] and await light(rig) == 0
    rows = spare(rig).query("SELECT record FROM control_actions")
    records = [ActionRecord.model_validate_json(row["record"]) for row in rows]
    assert [(r.planned_level, r.state) for r in records if r.channel is Channel.LIGHT] == [
        (0, ActionState.CONFIRMED)
    ]
    assert rig.state() == "running"


async def test_a_stage_writes_nothing_and_goes_on_once_there_is_space(rig):
    await rig.start()
    fault = Faulty(rig.control.db, FULL)
    before = len(rig.written())

    report = await rig.tick()

    assert len(rig.written()) == before and rig.state() == "running"
    assert {refusal.reason for refusal in report.refusals} == {"ledger_unwritable"}
    fault.stop()
    await rig.pass_time(1)
    await rig.tick()
    assert (await rig.levels())[Channel.LIGHT] == 60 and len(rig.written()) > before
