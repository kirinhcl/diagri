"""``LateLedger`` by itself: what waits for the ledger, how it is read with it, and how it is
written into it exactly once, whatever ends the process or breaks the spare ledger."""

import sqlite3

import pytest
from locked_ledger_support import Holder, events_in, spare_path, stored

from growbridge.archive.db import Database
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.control.late_ledger import LateLedger, NotRecorded
from growbridge.control.ledger import FLAG_INTERLOCK, FLAG_TRANSPORT_STOPPED
from growbridge.ports import Denied

PENDING, SENT = ActionState.PENDING, ActionState.MAYBE_SENT
CONFIRMED, UNKNOWN = ActionState.CONFIRMED, ActionState.UNKNOWN


class Files:
    """A ledger's files, opened again and again as by one process after another."""

    def __init__(self, folder):
        self.path = folder / "control.sqlite3"
        self.spare = folder / "control_late.sqlite3"
        self.opened, self.holders = [], []

    def open(self) -> LateLedger:
        db = Database(self.path)
        db.never_wait(lambda: 7.0)
        self.opened.append(LateLedger(db))
        return self.opened[-1]

    def hold(self, path=None) -> Holder:
        self.holders.append(Holder(path or self.path))
        return self.holders[-1]


@pytest.fixture
def files(tmp_path):
    made = Files(tmp_path)
    yield made
    for holder in made.holders:
        holder.free()
    for ledger in made.opened:
        if ledger.spare is not None:
            ledger.spare.db.close()
        ledger.db.close()


def record(request_id="off", state=PENDING, channel=Channel.PUMP, level=0, **extra):
    fields = {"right_number": 0, "right_kind": RightKind.PROTECTION, "created_at": 1.0}
    return ActionRecord(
        request_id=request_id,
        state=state,
        channel=channel,
        planned_level=level,
        trigger="interlock",
        **{**fields, **extra},
    )


def test_the_spare_ledger_is_next_to_the_ledger_and_empty(files):
    ledger = files.open()

    assert spare_path(ledger.db) == files.spare and files.spare.exists()
    assert stored(files.spare) == [] and ledger.catch_up()


def test_both_ledgers_are_read_as_one_and_the_later_record_counts(files):
    ledger = files.open()
    ledger.insert_action(record("run", SENT, level=1), "print-run")
    ledger.event("pump_off", {"n": 1}, 1.0)
    files.hold()

    ledger.update_action(record("run", UNKNOWN, level=1))
    ledger.insert_action(record("off", PENDING), "print-off")
    ledger.event("pump_off", {"n": 2}, 2.0)
    ledger.set_flag(FLAG_INTERLOCK, True)

    assert ledger.action("run") == (record("run", UNKNOWN, level=1), "print-run")
    assert ledger.action("off") == (record("off"), "print-off")
    assert ledger.actions_in(SENT) == []
    assert [item.request_id for item in ledger.actions_in(UNKNOWN, PENDING)] == ["run", "off"]
    assert ledger.actions_in(PENDING, right_number=3) == []
    assert [item.request_id for item in ledger.unsettled()] == ["run"]
    assert ledger.events("pump_off") == [{"n": 1}, {"n": 2}]
    assert [at for at, _, _ in ledger.timed_events("pump_off", "interlock")] == [1.0, 2.0]
    assert ledger.flag(FLAG_INTERLOCK) and not ledger.flag(FLAG_TRANSPORT_STOPPED)


def test_a_request_id_is_recorded_once_during_a_lock_too(files):
    ledger = files.open()
    ledger.insert_action(record("known", CONFIRMED), "print")
    files.hold()

    with pytest.raises(sqlite3.IntegrityError):
        ledger.insert_action(record("known"), "print")


def test_only_the_listed_facts_wait(files):
    ledger = files.open()
    files.hold()

    ledger.set_flag(FLAG_INTERLOCK, True)
    refused = [
        lambda: ledger.set_flag(FLAG_INTERLOCK, False),
        lambda: ledger.set_flag(FLAG_TRANSPORT_STOPPED, True),
        lambda: ledger.event("onsite_check", {}, 1.0),
        lambda: ledger.event("handover", {}, 1.0),
        lambda: ledger.insert_action(record("s", right_kind=RightKind.STAGE), "p"),
        lambda: ledger.insert_action(record("t", right_kind=RightKind.TEST), "p"),
        lambda: ledger.insert_action(record("run", level=1, right_kind=RightKind.MANUAL), "p"),
        lambda: ledger.insert_action(record("o", outlet=4, right_kind=RightKind.HAND), "p"),
        lambda: ledger.update_action(record("off", UNKNOWN, settled_at=2.0)),
        ledger.require_free,
    ]
    for write in refused:
        with pytest.raises(Denied) as error:
            write()
        assert error.value.reason == "ledger_locked"

    assert stored(files.spare) == [] and ledger.flag(FLAG_INTERLOCK)


def test_nothing_goes_past_what_waits(files):
    """The lock is over and the ledger was not told: the next write takes along what waited."""
    ledger = files.open()
    holder = files.hold()
    ledger.event("pump_off", {"n": 1}, 1.0)
    holder.free()

    ledger.event("pump_off", {"n": 2}, 2.0)

    assert events_in(files.path, "pump_off") == [{"n": 1}, {"n": 2}]
    assert events_in(files.spare, "pump_off") == []


def test_a_block_that_fails_leaves_nothing_and_keeps_its_error(files):
    ledger = files.open()

    with pytest.raises(sqlite3.IntegrityError), ledger.transaction(late=True):
        ledger.insert_action(record("off"), "print")
        ledger.insert_action(record("off"), "print")

    assert stored(files.path) == [] and stored(files.spare) == []


def test_an_error_while_facts_wait_does_not_hold_a_pump_off_back(files):
    """The lock is over but what waits cannot be written: a pump-off goes on, the rest fails with
    the real error."""
    ledger = files.open()
    holder = files.hold()
    ledger.insert_action(record("first"), "print")
    holder.free()
    ledger.db.execute(
        "CREATE TRIGGER broken BEFORE INSERT ON control_actions"
        " BEGIN SELECT RAISE(FAIL, 'simulated I/O error'); END"
    )

    ledger.insert_action(record("second"), "print")

    assert [item["request_id"] for item in stored(files.spare)] == ["first", "second"]
    with pytest.raises(sqlite3.Error, match="simulated"):
        ledger.insert_action(record("run", level=1, right_kind=RightKind.MANUAL), "print")
    with pytest.raises(sqlite3.Error, match="simulated"), ledger.transaction():
        pass
    with pytest.raises(sqlite3.Error, match="simulated"):
        ledger.catch_up()
    ledger.db.execute("DROP TRIGGER broken")
    assert ledger.catch_up()
    assert [item["request_id"] for item in stored(files.path)] == ["first", "second"]


def test_what_was_only_in_memory_reaches_the_spare_ledger_with_the_next_fact(files):
    ledger = files.open()
    holder, spare = files.hold(), files.hold(files.spare)
    ledger.insert_action(record("first"), "print")
    ledger.set_flag(FLAG_INTERLOCK, True)
    protect = record("protect", channel=Channel.LIGHT)
    with pytest.raises(NotRecorded):
        ledger.insert_action(protect, "print")
    assert ledger.action("protect") is None
    spare.free()

    ledger.insert_action(protect, "print")

    assert [item["request_id"] for item in stored(files.spare)] == ["first", "protect"]
    holder.free()
    again = files.open()
    assert again.flag(FLAG_INTERLOCK) and again.catch_up()
    assert [item["request_id"] for item in stored(files.path)] == ["first", "protect"]


def test_an_old_batch_the_spare_ledger_kept_is_never_read_again(files):
    """The spare ledger cannot be emptied after a merge, and a later lock's facts were only in
    memory: a new process must not take the old batch for a new one."""
    ledger = files.open()
    holder = files.hold()
    ledger.insert_action(record("a", UNKNOWN), "print")
    ledger.set_flag(FLAG_INTERLOCK, True)
    holder.free()
    spare = files.hold(files.spare)
    assert ledger.catch_up()
    holder = files.hold()
    ledger.insert_action(record("b", CONFIRMED), "print")
    holder.free()
    assert ledger.catch_up()
    ledger.set_flag(FLAG_INTERLOCK, False)
    ledger.update_action(record("a", UNKNOWN, settled_at=5.0))
    spare.free()
    assert [item["request_id"] for item in stored(files.spare)] == ["a"]

    again = files.open()

    assert not again.flag(FLAG_INTERLOCK) and again.unsettled() == []
    assert again.catch_up() and stored(files.spare) == []


def test_a_spare_ledger_that_cannot_be_read_is_left_alone(files, caplog):
    ledger = files.open()
    files.hold()
    ledger.insert_action(record("off"), "print")
    ledger.spare.db.execute("UPDATE control_actions SET record = 'not a record'")

    again = files.open()

    assert again.spare is None and "could not be read" in caplog.text
    assert stored(files.spare, "SELECT '1' FROM control_actions") == [1]


def test_close_writes_what_waits_or_says_what_is_lost(files, caplog):
    ledger = files.open()
    holder = files.hold()
    ledger.insert_action(record("off"), "print")
    holder.free()
    ledger.close()
    assert [item["request_id"] for item in stored(files.path)] == ["off"]

    later = files.open()
    files.hold()
    files.hold(files.spare)
    later.insert_action(record("lost"), "print")
    later.close()
    assert "are lost" in caplog.text
