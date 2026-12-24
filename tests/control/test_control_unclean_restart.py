"""A start after a process that did not say it ended properly, or next to a spare ledger that cannot
be read: something that was only in memory, or only in that file, may be lost, an interlock too. So
the interlock is set, and a confirmed pump-off clears it as always."""

import pytest
from full_disk_support import FULL, Faulty, break_db
from locked_ledger_support import Holder, events_in, spare_path, stored
from test_control_interlock import interlock
from test_control_locked_ledger import pump_is_on, pump_on, watering
from test_control_pump_off_voids_waiting import pump_writes

from growbridge.control.ledger import pump_off_clearance
from growbridge.ports import Denied


def mark(rig) -> str:
    return rig.db.one("SELECT value FROM control_meta WHERE key = 'clean_stop'")[0]


async def started(rig, restart, clean=False) -> None:
    rig.service = restart(clean=clean)
    await rig.service.startup()


async def test_the_first_start_ever_has_nothing_to_lose(rig):
    assert not rig.service.interlocked() and mark(rig) == "0"


async def test_after_a_proper_stop_no_interlock_is_set(rig, restart):
    await started(rig, restart, clean=True)

    assert not rig.service.interlocked() and mark(rig) == "0"
    assert events_in(rig.db.path, "unclean_start") == []


async def test_after_a_crash_the_pump_is_switched_off_once_more(rig, restart):
    pump_on(rig)

    await started(rig, restart)

    assert rig.service.interlocked() and pump_writes(rig) == []
    with pytest.raises(Denied) as refused:
        await watering(rig)
    assert refused.value.code == "interlock"
    assert await rig.service.pump_off() is True
    assert not pump_is_on(rig) and pump_writes(rig) == [0]
    assert not rig.service.interlocked()
    assert len(events_in(rig.db.path, "unclean_start")) == 1


async def test_a_ledger_from_before_this_mark_counts_as_not_ended_properly(rig, restart):
    """Once, at the first start of the version that has the mark."""
    rig.service.ledger.close()
    rig.db.execute("DELETE FROM control_meta WHERE key = 'clean_stop'")

    await started(rig, restart)

    assert rig.service.interlocked()


async def test_the_interlock_of_such_a_start_is_no_evidence_for_a_stage(rig, restart):
    """A stage in recovery for an unconfirmed pump-off still needs that interlock's own end."""
    since = rig.clock.now()
    await started(rig, restart)
    rig.clock.advance(1)

    assert await rig.service.pump_off() is True

    assert events_in(rig.db.path, "interlock") == []
    assert pump_off_clearance(rig.service.ledger, since, rig.clock.now()) is None


async def test_a_real_interlock_before_the_crash_keeps_its_evidence(rig, restart):
    await interlock(rig)
    rig.clock.advance(1)
    since = rig.clock.now()
    await started(rig, restart)
    rig.sim.fail_off = False
    rig.clock.advance(1)

    assert await rig.service.pump_off() is True

    assert pump_off_clearance(rig.service.ledger, since, rig.clock.now()) is not None


async def test_a_stop_that_leaves_facts_unwritten_is_not_proper(rig, restart):
    rig.db.never_wait()
    fault, other = Faulty(rig.db, FULL), Faulty(rig.service.ledger.spare.db, FULL)
    rig.sim.fail_off = True
    assert await rig.service.pump_off() is False  # the interlock is only in memory
    rig.service.ledger.close()
    fault.stop(), other.stop()
    assert mark(rig) == "0"

    await started(rig, restart)

    assert rig.service.interlocked()


async def test_a_stop_during_a_lock_is_not_proper(rig, restart):
    rig.db.never_wait()
    holder = Holder(rig.db.path)
    rig.service.ledger.close()
    holder.free()

    assert mark(rig) == "0"


async def test_a_proper_stop_right_after_the_disk_had_room_again(rig):
    fault = Faulty(rig.db, FULL)
    with pytest.raises(Denied):
        rig.stage_right()
    fault.stop()

    rig.service.ledger.close()  # it does not wait for the next try

    assert mark(rig) == "1"


async def test_the_same_process_may_start_the_service_again(rig):
    await rig.service.startup()

    assert not rig.service.interlocked()


async def test_a_start_that_was_refused_leaves_the_mark(rig, restart):
    rig.service.ledger.close()
    fresh = restart()
    fault = Faulty(rig.db, FULL)
    with pytest.raises(Denied):
        await fresh.startup()
    fault.stop()
    fresh.ledger.close()
    assert mark(rig) == "1"

    await fresh.startup()

    assert not fresh.interlocked()


async def test_who_only_opens_the_ledger_does_not_touch_the_mark(rig, restart):
    """For example the command that raises the recovery number."""
    other = restart()

    other.ledger.close()

    assert mark(rig) == "0"


# --- the spare ledger ----------------------------------------------------------------------------


def garbage(path) -> None:
    path.write_bytes(b"this is no database" * 1000)


def bad_record(path) -> None:
    import sqlite3

    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("INSERT INTO control_meta VALUES ('late_batch', 'late-1')")
    connection.execute("INSERT INTO control_actions VALUES ('a', '', 'pending', 0, 'nonsense')")
    connection.close()


def folder(path) -> None:
    path.mkdir()


@pytest.mark.parametrize("spoil", [garbage, bad_record, folder])
async def test_a_spare_ledger_that_cannot_be_read_sets_the_interlock(rig, restart, spoil):
    pump_on(rig)
    rig.service.ledger.close()
    path = spare_path(rig.db)
    if spoil is not bad_record:
        for file in path.parent.glob("control_late*"):
            file.unlink()
    spoil(path)

    rig.service = restart()

    assert rig.service.ledger.spare_unread and rig.service.interlocked()  # at once
    await rig.service.startup()
    assert rig.db.one("SELECT value FROM control_meta WHERE key = 'interlock'")[0] == "1"
    with pytest.raises(Denied) as refused:
        await watering(rig)
    assert refused.value.code == "interlock"
    assert await rig.service.pump_off() is True
    assert not pump_is_on(rig) and pump_writes(rig) == [0] and not rig.service.interlocked()


async def test_a_missing_spare_ledger_is_made_and_sets_nothing(rig, restart):
    rig.service.ledger.close()
    for file in spare_path(rig.db).parent.glob("control_late*"):
        file.unlink()

    await started(rig, restart)

    assert not rig.service.interlocked() and stored(spare_path(rig.db)) == []


async def test_facts_of_a_full_disk_are_taken_over_after_a_crash(rig, restart):
    rig.sim.fail_off = True
    mend = break_db(rig.db, "full")
    assert await rig.service.pump_off() is False
    first = rig.service.last_pump_off_id()
    mend()

    await started(rig, restart)

    assert rig.service.receipt(first) is not None and rig.service.interlocked()
    assert len(events_in(rig.db.path, "interlock")) == 1
    assert stored(spare_path(rig.db)) == []
