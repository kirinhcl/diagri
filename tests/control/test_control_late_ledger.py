"""``LateLedger`` by itself: what waits for the ledger, how it is read with it, and how it is
written into it exactly once, whatever ends the process or breaks the spare ledger."""

import sqlite3

import pytest
from full_disk_support import FULL, IOERR, Faulty, sqlite_error
from locked_ledger_support import Holder, events_in, protection_right, spare_path, stored
from test_control_pump_off_voids_waiting import pump_writes

from growbridge.archive.db import Database
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.control.late_ledger import LateLedger, NotRecorded
from growbridge.control.ledger import FLAG_INTERLOCK, FLAG_TRANSPORT_STOPPED
from growbridge.executor.interlock import InterlockPumpOff
from growbridge.ports import Denied

PENDING, SENT = ActionState.PENDING, ActionState.MAYBE_SENT
CONFIRMED, UNKNOWN = ActionState.CONFIRMED, ActionState.UNKNOWN


class Files:
    """A ledger's files, opened again and again as by one process after another."""

    def __init__(self, folder):
        self.path = folder / "control.sqlite3"
        self.spare = folder / "control_late.sqlite3"
        self.opened, self.holders = [], []
        self.now = 7.0  # monotonic; it stands still unless a test moves it

    def open(self) -> LateLedger:
        db = Database(self.path)
        db.never_wait(lambda: self.now)
        self.opened.append(LateLedger(db, lambda: self.now))
        return self.opened[-1]

    def hold(self, path=None) -> Holder:
        self.holders.append(Holder(path or self.path))
        return self.holders[-1]

    def close(self) -> None:
        for holder in self.holders:
            holder.free()
        for ledger in self.opened:
            if ledger.spare is not None:
                ledger.spare.db.close()
            ledger.db.close()


@pytest.fixture
def files(tmp_path):
    made = Files(tmp_path)
    yield made
    made.close()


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

    with pytest.raises(sqlite3.IntegrityError), ledger.transaction():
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


# --- many facts wait: writing them all is tried once in a tick -----------------------------------


class NoCommit(Faulty):
    """Takes every row and refuses the commit, which is when a large try costs most. ``tries``
    counts how often the rows of ``first`` were written: once by each try to write all."""

    def __init__(self, db, first: str):
        super().__init__(db, IOERR)
        self.first, self.tries = first, 0

    def execute(self, sql, params=()):
        if "INTO control_actions" in sql and params[0] == self.first:
            self.tries += 1
        if sql == "COMMIT":
            raise sqlite_error(IOERR)
        return self.real.execute(sql, params)


def refuses(db, request_id: str) -> Faulty:
    """The disk has a little room: only the row of this action does not fit any more, so ``failed``
    has one entry for each try to write all."""
    return Faulty(db, FULL, lambda sql, params: "INSERT" in sql and params[:1] == (request_id,))


@pytest.fixture
def few(monkeypatch):
    monkeypatch.setattr("growbridge.control.late_ledger.FEW", 3)


async def backlog(rig, *databases) -> str:
    """More than a few facts wait: two pump-offs that were not confirmed, with ``databases``
    refusing every write. Returns the id of the first."""
    rig.db.never_wait(rig.clock.monotonic)
    faults = [Faulty(db, FULL) for db in databases]
    rig.sim.fail_off = True
    assert await rig.service.pump_off() is False
    first = rig.service.last_pump_off_id()
    assert await rig.service.pump_off() is False
    for fault in faults:
        fault.stop()
    return first


async def test_many_waiting_facts_are_tried_once_in_a_tick(rig, few):
    fault = NoCommit(rig.db, await backlog(rig, rig.db))
    ledger, before = rig.service.ledger, len(pump_writes(rig))

    rig.clock.advance(1)
    assert not ledger.catch_up()  # the tick's own step
    assert fault.tries == 1
    assert await rig.service.pump_off() is False
    assert rig.service.ledger_locked()  # asked by the executor in the same tick

    assert fault.tries == 1
    assert len(pump_writes(rig)) > before and rig.service.interlocked()
    assert len(stored(spare_path(rig.db))) == 3
    rig.clock.advance(1)
    assert not ledger.catch_up()
    assert fault.tries == 2


async def test_a_pump_off_alone_tries_many_facts_once(rig, few):
    """No tick met the error before: its first write does, and the others do not repeat it."""
    holder = Holder(rig.db.path)
    fault = NoCommit(rig.db, await backlog(rig))
    holder.free()

    assert await rig.service.pump_off() is False

    assert fault.tries == 1 and len(stored(spare_path(rig.db))) == 3


@pytest.mark.parametrize("how", [NoCommit, refuses])
async def test_many_facts_are_merged_in_the_first_tick_that_can(rig, few, how):
    """Until then a write is refused or goes to the spare ledger, also when there is room again."""
    fault = how(rig.db, await backlog(rig, rig.db))
    rig.clock.advance(1)
    assert not rig.service.ledger.catch_up()
    assert await rig.service.pump_off() is False
    with pytest.raises(Denied) as refused:
        rig.stage_right()
    assert refused.value.reason == "ledger_unwritable"
    fault.stop()
    rig.sim.fail_off = False

    assert await rig.service.pump_off() is True
    assert rig.service.interlocked()

    rig.clock.advance(1)
    assert rig.service.ledger.catch_up()
    assert await rig.service.pump_off() is True
    assert not rig.service.interlocked() and stored(spare_path(rig.db)) == []
    assert len(stored(rig.db.path)) == 5


async def test_the_executor_sends_the_pump_off_again_in_the_tick_of_the_merge(rig, few):
    """Not only 30 seconds after the confirmed one: it is the one that clears the interlock."""
    fault = NoCommit(rig.db, await backlog(rig, rig.db))
    executor, ledger = InterlockPumpOff(rig.service, rig.clock), rig.service.ledger
    rig.sim.fail_off = False
    rig.clock.advance(1)
    assert not ledger.catch_up() and executor.due()
    assert await executor.send() is True
    sent = len(pump_writes(rig))
    fault.stop()
    assert not executor.due()  # the same tick: confirmed, and not merged yet

    rig.clock.advance(1)
    await rig.refresh()
    assert ledger.catch_up() and executor.due()
    assert await executor.send() is True

    assert pump_writes(rig)[sent:] == [0] and not rig.service.interlocked()


class Damaged(Faulty):
    """The row of ``first`` meets a damaged page. ``after`` is all that was asked from then on."""

    def __init__(self, db, first: str):
        super().__init__(db, sqlite3.SQLITE_CORRUPT, lambda _sql, params: first in params)
        self.after = []

    def execute(self, sql, params=()):
        if self.failed:
            self.after.append(sql)
        return super().execute(sql, params)


async def test_a_ledger_found_damaged_by_the_merge_is_not_written_again(rig, few):
    fault = Damaged(rig.db, await backlog(rig, rig.db))
    rig.clock.advance(1)

    assert not rig.service.ledger.catch_up()

    assert fault.after == ["ROLLBACK"] and rig.service.ledger.damaged()
    before = len(pump_writes(rig))
    assert await rig.service.pump_off() is False
    rig.clock.advance(1)
    assert not rig.service.ledger.catch_up()
    assert len(pump_writes(rig)) > before
    assert [sql for sql in fault.after[1:] if not sql.startswith("SELECT")] == []


def test_a_lock_uses_no_try_up(files, few):
    """It stops the merge before the first row, so it costs nothing and is met anew each time."""
    ledger = files.open()
    holder = files.hold()
    for n in range(5):
        ledger.event("pump_off", {"n": n}, float(n))
    assert not ledger.catch_up()
    holder.free()

    ledger.event("pump_off", {"n": 5}, 5.0)

    assert [event["n"] for event in events_in(files.path, "pump_off")] == [0, 1, 2, 3, 4, 5]


def test_a_mistake_of_the_program_is_told_by_every_write(files, few):
    ledger = files.open()
    holder = files.hold()
    for n in range(5):
        ledger.insert_action(record(f"off-{n}"), "print")
    holder.free()
    ledger.db.execute(
        "CREATE TRIGGER broken BEFORE INSERT ON control_actions"
        " BEGIN SELECT RAISE(FAIL, 'simulated mistake'); END"
    )

    for _ in range(2):
        with pytest.raises(sqlite3.IntegrityError, match="simulated"):
            ledger.catch_up()
        with pytest.raises(sqlite3.IntegrityError, match="simulated"), ledger.transaction():
            pass
    ledger.insert_action(record("off-5"), "print")

    assert len(stored(files.spare)) == 6 and stored(files.path) == []


def test_a_stop_tries_whatever_was_tried_before(files, few):
    ledger = files.open()
    holder = files.hold()
    for n in range(5):
        ledger.insert_action(record(f"off-{n}"), "print")
    holder.free()
    fault = refuses(ledger.db, "off-0")
    assert not ledger.catch_up()
    fault.stop()

    ledger.close()

    assert len(stored(files.path)) == 5


async def test_what_only_memory_holds_is_tried_once_in_a_tick_too(rig, few):
    spare = rig.service.ledger.spare.db
    number = protection_right(rig)
    first = await backlog(rig, rig.db, spare)
    main, fault = Faulty(rig.db, FULL), NoCommit(spare, first)
    rig.clock.advance(1)
    assert not rig.service.ledger.catch_up()

    assert await rig.service.pump_off() is False

    assert fault.tries == 1 and stored(spare_path(rig.db)) == []
    fault.stop()
    request = rig.request(number, Channel.LIGHT, 0, "protect")  # its own record is enough for it
    assert (await rig.service.submit(request)).state is CONFIRMED
    assert [item["request_id"] for item in stored(spare_path(rig.db))] == ["protect"]
    rig.clock.advance(1)
    assert not rig.service.ledger.catch_up()
    assert await rig.service.pump_off() is False
    assert len(stored(spare_path(rig.db))) == 5
    main.stop()


async def test_asking_about_a_locked_ledger_gives_the_spare_one_no_new_try(rig, few):
    spare = rig.service.ledger.spare.db
    first = await backlog(rig, rig.db, spare)
    holder, fault = Holder(rig.db.path), NoCommit(spare, first)
    rig.clock.advance(1)
    for _ in range(2):  # one tick, in which the executor asks before each pump-off
        assert rig.service.ledger_locked()
        assert await rig.service.pump_off() is False
    assert fault.tries == 1

    rig.clock.advance(1)
    assert rig.service.ledger_locked()
    assert await rig.service.pump_off() is False

    assert fault.tries == 2
    holder.free()


async def merged_but_not_emptied(rig) -> str:
    """A merged batch is still in the spare file, and more than a few newer facts are only in
    memory. Returns the first of these."""
    rig.db.never_wait(rig.clock.monotonic)
    rig.sim.fail_off = True
    lock = Holder(rig.db.path)
    assert await rig.service.pump_off() is False
    lock.free()
    lock = Holder(spare_path(rig.db))
    rig.clock.advance(1)
    assert rig.service.ledger.catch_up()
    lock.free()
    assert len(stored(spare_path(rig.db))) == 1
    return await backlog(rig, rig.db, rig.service.ledger.spare.db)


async def test_a_protection_write_replaces_a_merged_batch_by_its_own_record(rig, few, restart):
    """The newer facts do not fit in its place, and that was found out in this tick already."""
    number = protection_right(rig)
    newer = await merged_but_not_emptied(rig)
    main, little = Faulty(rig.db, FULL), refuses(rig.service.ledger.spare.db, newer)
    rig.clock.advance(1)
    assert not rig.service.ledger.catch_up()
    before = len(pump_writes(rig))
    assert await rig.service.pump_off() is False
    assert len(pump_writes(rig)) > before and len(little.failed) == 1

    request = rig.request(number, Channel.LIGHT, 0, "protect")
    assert (await rig.service.submit(request)).state is CONFIRMED

    assert rig.sim.config["device"]["light"]["mOnOff"] == 0 and len(little.failed) == 1
    assert stored(spare_path(rig.db))[-1]["request_id"] == "protect"
    main.stop(), little.stop()
    again = restart()  # the first process ended here
    assert again.ledger.catch_up() and again.receipt("protect").state is CONFIRMED
    kept = [item["request_id"] for item in stored(rig.db.path)]
    assert len(kept) == len(set(kept))


async def test_a_protection_write_no_ledger_takes_waits_though_a_pump_off_goes(rig, few):
    number = protection_right(rig)
    await merged_but_not_emptied(rig)
    main, fault = Faulty(rig.db, FULL), Faulty(rig.service.ledger.spare.db, FULL)
    rig.clock.advance(1)
    assert not rig.service.ledger.catch_up()
    before = len(pump_writes(rig))
    assert await rig.service.pump_off() is False
    assert len(pump_writes(rig)) > before
    sent, request = len(rig.writes()), rig.request(number, Channel.LIGHT, 0, "protect")

    with pytest.raises(NotRecorded):
        await rig.service.submit(request)

    assert len(rig.writes()) == sent and rig.service.receipt("protect") is None
    fault.stop()
    rig.clock.advance(1)
    assert not rig.service.ledger.catch_up()
    assert (await rig.service.submit(request)).state is CONFIRMED
    assert len(rig.writes()) == sent + 1
    main.stop()
