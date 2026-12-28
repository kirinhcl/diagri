"""The outbox's rows in memory: what is dropped beyond the limit, and that finding it stays cheap.
The work is counted, never timed."""

from types import SimpleNamespace

import pytest

from growbridge.observer import late_alerts
from growbridge.observer.late_alerts import KnownRows, drop_closed, key_of
from growbridge.observer.outbox import Outbox

LIMIT = 200
WAITING = 5 * LIMIT  # unfinished rows, all of which are kept
LOOKS_PER_ROW = 10  # how often one row may be looked at in one pass over all rows


class CountedRow(dict):
    """A row that counts how often any row's status is looked at."""

    looks = 0

    def __getitem__(self, name):
        if name == "status":
            CountedRow.looks += 1
        return super().__getitem__(name)


def row(number, status="pending"):
    return CountedRow(
        event_id=f"e{number:05}", channel="email", status=status, created_at=float(number)
    )


def numbers(rows):
    return [int(found["event_id"][1:]) for found in rows]


def kept(known, count):
    """Which of the rows 0 to ``count`` - 1 are still known."""
    return [number for number in range(count) if known.get(key_of(row(number))) is not None]


@pytest.fixture
def known(monkeypatch):
    monkeypatch.setattr(late_alerts, "KEPT_ROWS", LIMIT)
    CountedRow.looks = 0
    return KnownRows()


# --- the work -------------------------------------------------------------------------------------


def test_a_refill_far_beyond_the_limit_looks_at_each_row_a_few_times(known):
    for _ in range(3):  # as in every tick
        CountedRow.looks = 0
        known.remember_unfinished([row(number) for number in range(WAITING)])
        assert numbers(known.unfinished()) == list(range(WAITING))
        assert CountedRow.looks <= LOOKS_PER_ROW * WAITING


@pytest.mark.parametrize("status", ["pending", "accepted"])
def test_rows_remembered_one_by_one_beyond_the_limit_stay_cheap(known, status):
    known.remember_unfinished([row(number) for number in range(WAITING)])
    CountedRow.looks = 0
    for number in range(WAITING):
        known.remember(row(number, status))
    assert CountedRow.looks <= LOOKS_PER_ROW * WAITING


# --- what is kept ---------------------------------------------------------------------------------


def test_unfinished_rows_are_never_dropped_and_finished_ones_make_room(known):
    for number in range(LIMIT):
        known.remember(row(number, "accepted"))
    waiting = range(LIMIT, LIMIT + WAITING)
    known.remember_unfinished([row(number) for number in waiting])
    assert numbers(known.unfinished()) == list(waiting)
    assert kept(known, LIMIT + WAITING) == list(waiting)


def test_the_finished_rows_not_asked_for_longest_go_first(known):
    known.remember(row(0))  # the oldest of all, but unfinished
    for number in range(1, LIMIT):
        known.remember(row(number, "given_up" if number % 2 else "accepted"))
    known.remember(row(1, "given_up"))  # asked for again
    for number in range(LIMIT, LIMIT + 3):
        known.remember(row(number, "accepted"))
    gone = {2, 3, 4}
    assert kept(known, LIMIT + 3) == [n for n in range(LIMIT + 3) if n not in gone]


def test_a_row_counts_by_its_last_status_alone(known):
    known.remember(row(0))
    known.remember(row(0, "accepted"))
    assert known.unfinished() == []
    known.remember(row(0))  # a worse message took its place
    assert numbers(known.unfinished()) == [0]
    for number in range(1, 2 * LIMIT):
        known.remember(row(number, "accepted"))
    assert kept(known, 2 * LIMIT) == [0, *range(LIMIT + 1, 2 * LIMIT)]


def test_rows_no_longer_in_the_refill_are_finished_and_trimmed_to_the_limit(known):
    known.remember_unfinished([row(number) for number in range(WAITING)])
    known.remember_unfinished([])
    assert known.unfinished() == []
    assert kept(known, WAITING) == list(range(WAITING - LIMIT, WAITING))
    assert known.get(key_of(row(WAITING - 1)))["status"] == "accepted"


def test_a_row_in_memory_stands_for_the_one_in_the_table(known):
    known.remember_unfinished([row(0), row(1)])
    known.remember(row(2, "accepted"))
    for late in (row(0, "given_up"), row(2)):
        known.late[key_of(late)] = late
    assert numbers(known.unfinished()) == [1, 2]
    assert known.forget({"e00000"}) == (("e00000", "email"),)
    assert numbers(known.unfinished()) == [0, 1, 2]


# --- closed alerts that are dropped ---------------------------------------------------------------


class CountedRows(dict):
    """Rows by key that count how often all of them are gone through."""

    passes = 0

    def __iter__(self):
        self.passes += 1
        return super().__iter__()

    def items(self):
        self.passes += 1
        return super().items()

    def values(self):
        self.passes += 1
        return super().values()


class Book:
    """The closed alerts of an alert book that were never stored."""

    def __init__(self, count):
        self.closed = {
            f"e{number:05}": SimpleNamespace(
                event_id=f"e{number:05}", severity="critical", first_at=float(number)
            )
            for number in range(count)
        }

    def closed_unstored(self):
        return tuple(self.closed.values())

    def forget(self, event_id):
        del self.closed[event_id]


def test_dropping_many_alerts_goes_through_the_rows_in_memory_a_few_times(db, clock, monkeypatch):
    monkeypatch.setattr(late_alerts, "KEPT_CLOSED", LIMIT)
    book, outbox = Book(WAITING), Outbox(db, clock, base_seconds=30.0, cap_seconds=1800.0)
    late = CountedRows()
    for event_id in book.closed:
        late[event_id, "email"] = {
            "event_id": event_id,
            "channel": "email",
            "text": "[critical] m",
            "status": "pending",
            "created_at": clock.now(),
        }
    outbox._rows.late = late

    drop_closed(book, outbox)

    kept_ids = [f"e{number:05}" for number in range(WAITING - LIMIT, WAITING)]
    assert late.passes <= 3
    assert list(book.closed) == kept_ids
    assert [event_id for event_id, _ in late] == kept_ids
