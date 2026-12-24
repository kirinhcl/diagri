"""``LockedLedger``, the runtime's step for a locked control ledger: it writes what waits as soon as
the ledger is free, and a lock of 60 seconds is one critical alert that closes by itself."""

from types import SimpleNamespace

import pytest
from full_disk_support import FULL, HOW, Faulty, break_db
from locked_ledger_support import Holder, stored

from growbridge.archive.db import Database
from growbridge.control.late_ledger import PROBE_SECONDS
from growbridge.observer.alerts import AlertBook
from growbridge.ports import Denied
from growbridge.runtime_locks import LOCKED_SECONDS, LockedLedger


@pytest.fixture
def runtime(rig, tmp_path):
    """The parts of the runtime the step uses; ``taken`` False: no alert can be stored."""
    rig.db.never_wait(rig.clock.monotonic)
    db = Database(tmp_path / "alerts.sqlite3")
    book = AlertBook(db, rig.clock, "SIMULATED")
    made = SimpleNamespace(control=rig.service, clock=rig.clock, book=book, taken=True)

    def alert(kind, key, message, severity="critical", scope=None, *, code=None, params=None):
        if made.taken:
            book.raise_alert(kind, key, severity, message, scope, code=code, params=params)
        return made.taken

    def resolve(kind, key, scope=None):
        book.resolve(kind, key, scope)
        return True

    made._alert, made.resolve_alert = alert, resolve
    yield made
    db.close()


@pytest.fixture
def holder(rig):
    held = Holder(rig.db.path)
    yield held
    held.free()


async def test_a_lock_is_told_after_60_seconds_and_closed_after_it(rig, runtime, holder):
    step = LockedLedger()
    assert await rig.service.pump_off() is True  # the lock is met here
    rig.clock.advance(59)
    step.step(runtime)
    assert list(runtime.book.open()) == []

    rig.clock.advance(1)  # 60 seconds exactly
    step.step(runtime)

    assert len(runtime.book.open()) == 1
    step.step(runtime)
    [alert] = runtime.book.open()
    assert (alert.kind, alert.key, alert.severity) == ("database_locked", "control", "critical")
    assert (alert.code, alert.params) == ("database_locked_control", {"database": "control"})
    assert alert.count == 1
    assert stored(rig.db.path) == []
    holder.free()
    step.step(runtime)
    assert list(runtime.book.open()) == []
    assert [item["state"] for item in stored(rig.db.path)] == ["confirmed"]


async def test_an_alert_that_was_not_stored_is_raised_again(rig, runtime, holder):
    step = LockedLedger()
    await rig.service.pump_off()
    rig.clock.advance(LOCKED_SECONDS)
    runtime.taken = False
    step.step(runtime)
    runtime.taken = True

    step.step(runtime)

    assert [alert.kind for alert in runtime.book.open()] == ["database_locked"]


@pytest.mark.parametrize("kind", ["database_locked", "ledger_unwritable", "spare_ledger"])
async def test_an_alert_left_open_by_the_last_process_is_closed(runtime, kind):
    runtime._alert(kind, "control", "m")

    LockedLedger().step(runtime)

    assert list(runtime.book.open()) == []


# --- a full disk and the like --------------------------------------------------------------------


@pytest.mark.parametrize("how", HOW)
async def test_a_ledger_that_cannot_be_written_is_told_at_once(rig, runtime, how):
    step = LockedLedger()
    step.step(runtime)
    mend = break_db(rig.db, how)
    assert await rig.service.pump_off() is True

    step.step(runtime)
    step.step(runtime)

    [alert] = runtime.book.open()
    assert (alert.kind, alert.key, alert.severity) == ("ledger_unwritable", "control", "critical")
    assert (alert.code, alert.params, alert.count) == ("ledger_unwritable", {"cause": how}, 1)
    mend()
    rig.clock.advance(60)
    step.step(runtime)
    assert [a.kind for a in runtime.book.open()] == (
        ["ledger_unwritable"] if how == "damaged" else []
    )


async def test_an_empty_transaction_does_not_close_the_alert_but_a_write_does(rig, runtime):
    fault = Faulty(rig.db, FULL)
    with pytest.raises(Denied):
        rig.stage_right()
    step = LockedLedger()
    for _ in range(3):  # nothing waits; an empty transaction would succeed
        step.step(runtime)
        rig.clock.advance(PROBE_SECONDS)
    assert [alert.kind for alert in runtime.book.open()] == ["ledger_unwritable"]

    fault.stop()
    step.step(runtime)

    assert list(runtime.book.open()) == []


async def test_a_lock_and_a_full_disk_are_not_told_together(rig, runtime):
    step = LockedLedger()
    held = Holder(rig.db.path)
    await rig.service.pump_off()
    rig.clock.advance(LOCKED_SECONDS)
    step.step(runtime)
    assert [alert.kind for alert in runtime.book.open()] == ["database_locked"]
    held.free()
    fault = Faulty(rig.db, FULL)

    step.step(runtime)

    assert [alert.kind for alert in runtime.book.open()] == ["ledger_unwritable"]
    fault.stop()
    step.step(runtime)
    assert list(runtime.book.open()) == []


async def test_a_spare_ledger_that_could_not_be_read_is_told(rig, runtime, restart):
    rig.service.ledger.spare.db.execute("INSERT INTO control_meta VALUES ('late_batch', 'x')")
    rig.service.ledger.spare.db.execute(
        "INSERT INTO control_actions VALUES ('a', '', 'pending', 0, 'not a record')"
    )
    runtime.control = restart()

    LockedLedger().step(runtime)

    [alert] = runtime.book.open()
    assert (alert.kind, alert.code) == ("spare_ledger", "spare_ledger_unread")
