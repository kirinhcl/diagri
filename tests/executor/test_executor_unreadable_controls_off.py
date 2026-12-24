"""The control ledger becomes unreadable during a run. With device control on that alone sends the
interlock's pump-off; with it off, only a sign that the pump may be on does. Every test looks at
the commands the simulated device received."""

import sqlite3

import pytest
from full_disk_support import IOERR, Faulty, break_db, damage
from test_executor_locked_ledger import switch_offs
from test_executor_unwritable_ledger import damage_actions

from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.control.ledger import FLAG_INTERLOCK
from growbridge.control.service import PUMP_OFF_TRIES

BREAKS = ("io", "damaged")
OFF = pytest.mark.parametrize("settings", [False], indirect=True, ids=["off"])
BOTH = pytest.mark.parametrize("settings", [False, True], indirect=True, ids=["off", "on"])


@pytest.fixture
def settings(settings, request):
    """The rig's settings, with device control as the test's parameter says."""
    return settings.model_copy(update={"controls_enabled": request.param})


def every(_sql, _params) -> bool:
    return True


def unreadable(rig, how="io") -> None:
    """No statement on the control ledger works any more, or its file is damaged."""
    if how == "damaged":
        damage(rig.control.db)
    else:
        Faulty(rig.control.db, IOERR, every)


async def second(rig) -> int:
    """A second passes, then one tick; how many pump-offs reached the device in it. The rest of
    the tick may fail: it cannot read the safety rules."""
    before = switch_offs(rig)
    await rig.pass_time(1)
    try:
        await rig.tick()
    except sqlite3.Error:
        pass
    return switch_offs(rig) - before


def pump(rig) -> int:
    return rig.sim.config["outlet"]["O4"]["mOnOff"]


def pump_action(rig, state: ActionState, **fields) -> ActionRecord:
    now = rig.clock.now()
    return ActionRecord(
        request_id="pumpoff-1",
        state=state,
        channel=Channel.PUMP,
        planned_level=0,
        right_number=0,
        right_kind=RightKind.PROTECTION,
        trigger="watchdog",
        created_at=now,
        sent_at=now,
        **fields,
    )


@BOTH
@pytest.mark.parametrize("how", BREAKS)
async def test_an_unreadable_ledger_alone_sends_only_with_control_on(rig, how):
    controls = rig.control.controls_enabled()
    assert await second(rig) == 0
    unreadable(rig, how)

    sent = [await second(rig) for _ in range(65)]

    assert [i + 1 for i, count in enumerate(sent) if count] == ([1, 31, 61] if controls else [])
    assert len(rig.written()) == sum(sent)  # and nothing else was written


@BOTH
@pytest.mark.parametrize("how", BREAKS)
async def test_a_pump_that_reads_on_is_switched_off(rig, how):
    await second(rig)
    unreadable(rig, how)
    await second(rig)
    rig.sim.external_change("outlet", "O4", mOnOff=1)

    sent = [await second(rig) for _ in range(5)]

    assert sum(sent) >= 1 and sent[0] == 1
    assert pump(rig) == 0


@OFF
@pytest.mark.parametrize("spare_too", [False, True])
async def test_an_unconfirmed_pump_off_is_repeated_until_confirmed(rig, spare_too):
    """The interlock set after the ledger became unreadable: in the spare ledger, or in memory."""
    await second(rig)
    unreadable(rig)
    if spare_too:
        break_db(rig.control.ledger.spare.db, "io")
    rig.sim.external_change("outlet", "O4", mOnOff=1)
    rig.sim.fail_off = True

    sent = [await second(rig) for _ in range(4)]

    assert sent == [PUMP_OFF_TRIES] * 4 and rig.control.interlocked()
    rig.sim.fail_off = False
    assert await second(rig) == 1 and pump(rig) == 0


@OFF
@pytest.mark.parametrize("how", BREAKS)
@pytest.mark.parametrize("read", [False, True], ids=["only set", "read by a tick"])
async def test_an_interlock_of_this_run_still_sends(rig, how, read):
    """Set and stored by this run; no tick has to have read it before the ledger fails."""
    await second(rig)
    rig.sim.fail_off = True
    assert await rig.control.pump_off("watchdog") is False
    if read:
        assert await second(rig) == PUMP_OFF_TRIES
    unreadable(rig, how)

    assert await second(rig) == PUMP_OFF_TRIES
    rig.sim.fail_off = False
    assert await second(rig) == 1


@OFF
async def test_an_interlock_merged_from_the_spare_ledger_still_sends(rig):
    """It went into the ledger when that worked again, and no tick has read it there."""
    await second(rig)
    fault = Faulty(rig.control.db, IOERR, every)
    rig.control.ledger.set_flag(FLAG_INTERLOCK, True)
    fault.stop()
    rig.clock.advance(60)
    assert rig.control.ledger.catch_up()
    unreadable(rig)

    assert await second(rig) == 1


@OFF
@pytest.mark.parametrize("how", BREAKS)
async def test_an_interlock_cleared_before_sends_nothing(rig, how):
    rig.control.ledger.set_flag(FLAG_INTERLOCK, True)
    assert await second(rig) == 1  # confirmed, and it clears the interlock
    assert await second(rig) == 0
    unreadable(rig, how)

    assert [await second(rig) for _ in range(35)] == [0] * 35


@OFF
@pytest.mark.parametrize("state", [ActionState.MAYBE_SENT, ActionState.UNKNOWN])
@pytest.mark.parametrize("spare_too", [False, True])
async def test_an_unsettled_pump_action_outside_the_ledger_sends(rig, state, spare_too):
    """A pump action without a known result that only the spare ledger or memory holds."""
    await second(rig)
    unreadable(rig)
    if spare_too:
        break_db(rig.control.ledger.spare.db, "io")
    rig.control.ledger.insert_action(pump_action(rig, state), "print")

    assert await second(rig) == 1


@OFF
@pytest.mark.parametrize("settled", [False, True])
async def test_a_stored_pump_action_counts_until_it_is_settled(rig, settled):
    """Only the flags cannot be read; the actions can."""
    await second(rig)
    fields = {"settled_at": rig.clock.now()} if settled else {}
    record = pump_action(rig, ActionState.UNKNOWN, **fields)
    rig.control.ledger.insert_action(record, "print")
    Faulty(rig.control.db, IOERR, lambda sql, _params: "control_meta" in sql)

    assert await second(rig) == (0 if settled else 1)


def damage_found(rig, flag: str) -> None:
    """The ledger is known to be damaged, but its flags can still be read: the interlock's stored
    value is ``flag``."""
    ledger = rig.control.ledger
    damage_actions(rig.control.db)
    with pytest.raises(sqlite3.DatabaseError):
        rig.control.db.query("SELECT * FROM control_actions")
    assert ledger.damaged()
    assert ledger.meta(FLAG_INTERLOCK, "0") == flag


@OFF
async def test_damage_alone_sends_nothing_while_the_flag_reads_clear(rig):
    await second(rig)
    damage_found(rig, flag="0")

    assert [await second(rig) for _ in range(35)] == [0] * 35
    assert rig.written() == []


@OFF
async def test_a_flag_stored_as_set_sends_from_a_damaged_ledger(rig):
    """Written past the control service, so that only the stored flag says it."""
    await second(rig)
    rig.control.db.execute(
        "INSERT OR REPLACE INTO control_meta VALUES (?, ?)", (FLAG_INTERLOCK, "1")
    )
    damage_found(rig, flag="1")

    assert await second(rig) == 1


@OFF
async def test_an_interlock_this_run_knows_sends_though_a_damaged_ledger_reads_clear(rig):
    """What a damaged file says may be wrong. So an interlock cleared just before, which no tick
    has read since, still counts too."""
    await second(rig)
    rig.control.ledger.set_flag(FLAG_INTERLOCK, True)
    rig.control.ledger.set_flag(FLAG_INTERLOCK, False)
    damage_found(rig, flag="0")

    assert await second(rig) == 1


@OFF
@pytest.mark.parametrize("state", [ActionState.MAYBE_SENT, ActionState.UNKNOWN])
async def test_an_unsettled_pump_action_sends_though_a_damaged_ledger_reads_clear(rig, state):
    await second(rig)
    damage_found(rig, flag="0")
    rig.control.ledger.insert_action(pump_action(rig, state), "print")

    assert await second(rig) == 1


@OFF
@pytest.mark.parametrize("how", BREAKS)
async def test_the_ledger_is_still_no_evidence_for_anything(rig, how):
    """The old write path does not count as stopped, and no stage gets its evidence."""
    await second(rig)
    unreadable(rig, how)
    await second(rig)

    assert not rig.control.interlocked()
    assert not rig.control.transport_stopped()
    assert rig.control.pump_off_clearance(0.0) is None
