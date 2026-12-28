"""A failure of the system that comes and goes is one event: it is announced once, not at every
return. Every other kind of alert is a new event each time."""

import pytest
from full_disk_support import FULL, Faulty

from growbridge.observer.alerts import REOPEN_SECONDS, AlertBook, awaits_reading
from growbridge.observer.outbox import Outbox
from growbridge.ports import Actor

ALICE = Actor(kind="operator", id="alice")
STEP = {"step": "executor"}
FULL_TEXT = "executor: OperationalError: database or disk is full"
NO_SPACE = "executor: OSError: [Errno 28] No space left on device: "
FLAPPING = [  # kind, key, then params and message of one failure and of another
    ("tick_step", "executor", (STEP, FULL_TEXT), (STEP, "executor: RuntimeError: rule 3 failed")),
    ("tick_step", "executor", (STEP, "executor: E: rule 3"), (STEP, "executor: E: rule 7")),
    ("tick_step", "executor", (STEP, NO_SPACE + "'a'"), (STEP, "executor: OSError: [Errno 5] x")),
    ("ledger_unwritable", "control", ({"cause": "full"}, "m"), ({"cause": "io"}, "m")),
]


class Rig:
    def __init__(self, db, clock):
        self.db, self.clock = db, clock
        self.book = AlertBook(db, clock, "ac5")
        self.outbox = Outbox(db, clock, 30, 1800)
        self.announced = 0

    def raise_(self, kind, key, params, message="m"):
        code = None if params is None else kind
        alert = self.book.raise_alert(kind, key, "critical", message, code=code, params=params)
        self.outbox.queue_alert(alert.event_id, "email", alert.severity, alert.message)
        self.announced = self.db.one("SELECT COUNT(*) AS n FROM observer_outbox")["n"]
        return alert

    def came_and_went(self, *args):
        alert = self.raise_(*args)
        assert self.book.resolve(args[0], args[1]) is True
        return alert


@pytest.fixture
def rig(db, clock):
    return Rig(db, clock)


@pytest.mark.parametrize(("kind", "key", "failure", "_other"), FLAPPING)
def test_the_same_failure_within_half_an_hour_is_the_same_event(rig, kind, key, failure, _other):
    first = rig.came_and_went(kind, key, *failure)
    rig.clock.advance(REOPEN_SECONDS)

    again = rig.raise_(kind, key, *failure)

    assert again.event_id == first.event_id
    assert (again.count, again.first_at) == (2, first.first_at)
    assert rig.book.open() == (again,)
    assert rig.announced == 1


def test_a_full_disk_met_at_another_file_is_the_same_failure(rig):
    ids = {
        rig.came_and_went("tick_step", "executor", STEP, f"{NO_SPACE}'part-{number}.tmp'").event_id
        for number in range(5)
    }
    assert len(ids) == rig.announced == 1


def test_another_file_that_is_missing_is_another_failure(rig):
    for name in ("a", "b"):
        text = f"executor: FileNotFoundError: [Errno 2] No such file or directory: '{name}'"
        rig.came_and_went("tick_step", "executor", STEP, text)
    assert rig.announced == 2


def test_it_waits_for_a_reader_again(rig):
    kind, key, failure, _ = FLAPPING[0]
    first = rig.raise_(kind, key, *failure)
    rig.book.mark_read(first.event_id, ALICE)
    rig.book.resolve(kind, key)
    rig.clock.advance(3)
    rig.raise_(kind, key, *failure)

    [shown] = rig.book.open()
    assert awaits_reading(shown, rig.clock.now(), True)


def test_after_half_an_hour_it_is_a_new_event(rig):
    kind, key, failure, _ = FLAPPING[0]
    first = rig.came_and_went(kind, key, *failure)
    rig.clock.advance(REOPEN_SECONDS + 1)
    assert rig.raise_(kind, key, *failure).event_id != first.event_id
    assert rig.announced == 2


@pytest.mark.parametrize(("kind", "key", "failure", "other"), FLAPPING)
def test_another_failure_is_a_new_event(rig, kind, key, failure, other):
    first = rig.came_and_went(kind, key, *failure)
    rig.clock.advance(3)
    second = rig.came_and_went(kind, key, *other)
    assert first.event_id != second.event_id and rig.announced == 2
    rig.clock.advance(3)
    assert rig.came_and_went(kind, key, *failure).event_id == first.event_id
    assert rig.came_and_went(kind, key, *other).event_id == second.event_id
    assert rig.announced == 2


@pytest.mark.parametrize(("kind", "key", "failure", "other"), FLAPPING)
def test_what_joined_an_open_event_unannounced_is_announced_when_it_comes_back(
    rig, kind, key, failure, other
):
    first = rig.raise_(kind, key, *failure)
    assert rig.raise_(kind, key, *other).event_id == first.event_id
    rig.book.resolve(kind, key)
    assert rig.announced == 1

    second = rig.raise_(kind, key, *other)

    assert second.event_id != first.event_id and rig.announced == 2


@pytest.mark.parametrize("kind", ["pump_unexpected", "pump_watchdog", "run_health"])
def test_every_other_alert_is_new_each_time(rig, kind):
    ids = set()
    for _ in range(3):
        ids.add(rig.came_and_went(kind, "k", None).event_id)
        rig.clock.advance(3)
    assert len(ids) == rig.announced == 3


@pytest.mark.parametrize(("kind", "key", "failure", "_other"), FLAPPING)
@pytest.mark.parametrize("full", [False, True])
def test_ten_minutes_of_coming_and_going_is_one_announcement(rig, full, kind, key, failure, _other):
    if full:
        Faulty(rig.db, FULL)
    ids = set()
    for _ in range(100):
        ids.add(rig.came_and_went(kind, key, *failure).event_id)
        rig.clock.advance(6)
    assert len(ids) == 1
    assert rig.announced == (0 if full else 1)
