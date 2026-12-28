"""The events of a spare ledger keep the order in which they happened, also when a newer one got
into its file before older ones and the process then ended."""

import pytest
from full_disk_support import FULL, Faulty
from locked_ledger_support import events_in
from test_control_late_ledger import Files, record

from growbridge.archive.models import Channel
from growbridge.control.ledger import FLAG_INTERLOCK

PUMP_OFF = "pump_off"


@pytest.fixture
def files(tmp_path):
    made = Files(tmp_path)
    yield made
    made.close()


def numbers(found) -> list[int]:
    return [detail["n"] for detail in found]


def crossed(files, times=(1.0, 2.0, 3.0)):
    """The ledger is locked; event 1 does not fit into the spare ledger, 2 fits alone, and later
    there is room for all: 1 is written with 3, after 2."""
    ledger = files.open()
    holder = files.hold()
    fault = Faulty(ledger.spare.db, FULL, lambda _sql, params: '{"n": 1}' in params)
    ledger.event(PUMP_OFF, {"n": 1}, times[0])
    ledger.event(PUMP_OFF, {"n": 2}, times[1])
    assert numbers(events_in(files.spare, PUMP_OFF)) == [2]
    fault.stop()
    ledger.event(PUMP_OFF, {"n": 3}, times[2])
    return ledger, holder


def test_events_stored_out_of_order_are_read_in_order_after_a_crash(files):
    _, holder = crossed(files)
    holder.free()

    again = files.open()  # the first process ended here

    assert numbers(again.events(PUMP_OFF)) == [1, 2, 3]
    assert again.catch_up()
    assert numbers(events_in(files.path, PUMP_OFF)) == [1, 2, 3]
    assert events_in(files.spare, PUMP_OFF) == []


def test_the_order_is_that_of_the_events_not_of_a_clock_that_was_set_back(files):
    """By their times a pump-off confirmed before an interlock would come after it, and would pass
    as the one that cleared it."""
    _, holder = crossed(files, times=(100.0, 50.0, 60.0))
    holder.free()

    again = files.open()

    assert again.catch_up()
    assert numbers(events_in(files.path, PUMP_OFF)) == [1, 2, 3]
    assert [at for at, _, _ in again.timed_events(PUMP_OFF)] == [100.0, 50.0, 60.0]


def test_a_later_process_goes_on_behind_what_it_found(files):
    _, holder = crossed(files)
    again = files.open()  # the ledger is still locked

    again.event(PUMP_OFF, {"n": 4}, 4.0)

    assert numbers(events_in(files.spare, PUMP_OFF)) == [1, 2, 3, 4]
    holder.free()
    last = files.open()
    assert last.catch_up()
    assert numbers(events_in(files.path, PUMP_OFF)) == [1, 2, 3, 4]


@pytest.mark.parametrize(
    ("change", "left"),
    [
        ("DELETE FROM control_events WHERE id = 2", [1, 3]),
        ("UPDATE control_events SET id = id + 100", [1, 2, 3]),
    ],
)
def test_new_events_come_after_the_highest_row_found(files, change, left):
    """The rows of a spare file may have a gap, or start high after earlier batches."""
    ledger = files.open()
    files.hold()
    for n in (1, 2, 3):
        ledger.event(PUMP_OFF, {"n": n}, float(n))
    ledger.spare.db.execute(change)
    again = files.open()

    again.event(PUMP_OFF, {"n": 4}, 4.0)
    again.event(PUMP_OFF, {"n": 5}, 5.0)

    assert numbers(events_in(files.spare, PUMP_OFF)) == [*left, 4, 5]


def test_a_new_batch_starts_in_an_emptied_spare_ledger(files):
    ledger, holder = crossed(files)
    holder.free()
    assert ledger.catch_up()
    files.hold()

    ledger.event(PUMP_OFF, {"n": 4}, 4.0)
    ledger.event(PUMP_OFF, {"n": 5}, 5.0)

    assert numbers(events_in(files.spare, PUMP_OFF)) == [4, 5]
    assert numbers(ledger.events(PUMP_OFF)) == [1, 2, 3, 4, 5]


def test_a_merged_batch_still_in_the_file_does_not_block_the_next_one(files):
    """Its rows have the numbers that the next one starts with."""
    ledger, holder = crossed(files)
    holder.free()
    spare = files.hold(files.spare)
    assert ledger.catch_up()
    spare.free()
    files.hold()

    ledger.event(PUMP_OFF, {"n": 4}, 4.0)

    assert numbers(events_in(files.spare, PUMP_OFF)) == [4]


def test_the_other_facts_still_come_through(files):
    ledger, holder = crossed(files)
    protect = record("protect", channel=Channel.LIGHT)
    ledger.set_flag(FLAG_INTERLOCK, True)
    ledger.insert_action(protect, "print")
    holder.free()

    again = files.open()

    assert again.catch_up() and again.flag(FLAG_INTERLOCK)
    assert again.action("protect") == (protect, "print")
