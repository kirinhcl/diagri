"""Alerts while another program holds the alert database's write lock: they are kept in memory, look
as usual to every caller, and end in the database once, as if there had been no lock."""

import sqlite3

import pytest

from growbridge.archive.db import is_busy
from growbridge.observer.alerts import AlertBook, awaits_reading
from growbridge.observer.late_alerts import WriteGate
from growbridge.observer.outbox import Outbox
from growbridge.ports import Actor
from growbridge.runtime_locks import LockedAlerts

ALICE = Actor(kind="operator", id="alice")
STAGE = ("stage", "st1")


class Rig:
    """An alert book as the runtime has it: every raise is announced on one channel."""

    def __init__(self, db, clock):
        self.db, self.clock = db, clock
        gate = WriteGate(db, clock)
        self.book = AlertBook(db, clock, device_id="ac5", gate=gate)
        self.outbox = Outbox(db, clock, base_seconds=30, cap_seconds=60, gate=gate)
        self.locked = LockedAlerts(self.book, self.outbox, clock)
        db.never_wait(clock.monotonic)

    def raise_(self, key="k", severity="warning", message="m", kind="demo", scope=None, **more):
        self.clock.advance(1)
        alert = self.book.raise_alert(kind, key, severity, message, scope, **more)
        self.outbox.queue_alert(alert.event_id, "email", alert.severity, alert.message)
        return alert

    def resolve(self, key="k", kind="demo", scope=None):
        self.clock.advance(1)
        return self.book.resolve(kind, key, scope)

    def stored(self):
        rows = self.db.query("SELECT * FROM observer_alerts ORDER BY rowid")
        return [dict(row) for row in rows]

    def queued(self):
        rows = self.db.query("SELECT event_id, text FROM observer_outbox ORDER BY rowid")
        return [tuple(row) for row in rows]


@pytest.fixture
def rig(db, clock):
    return Rig(db, clock)


@pytest.fixture
def lock(db):
    """``lock()`` takes the write lock as another program would; returns the release."""
    held = []

    def take():
        blocker = sqlite3.connect(db.path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        held.append(blocker)
        return blocker.close  # rolls back

    yield take
    for blocker in held:
        blocker.close()


# --- while it is locked --------------------------------------------------------------------------


def test_a_new_alert_is_open_at_once_and_stored_once_afterwards(rig, lock):
    release = lock()
    alert = rig.raise_(scope=STAGE, code="data_gap", params={"sensor": "temp"})

    assert rig.book.open() == (alert,)
    assert rig.book.get(alert.event_id) == alert
    assert rig.book.open_for_scope({"demo"}, STAGE) == (alert,)
    assert rig.stored() == [] and rig.queued() == []
    release()
    rig.clock.advance(100)
    rig.locked.step()
    rig.locked.step()

    (row,) = rig.stored()
    assert row["event_id"] == alert.event_id
    assert (row["first_at"], row["last_at"], row["count"]) == (alert.first_at, alert.last_at, 1)
    assert rig.book.get(alert.event_id) == alert  # read from the database now
    assert rig.queued() == [(alert.event_id, "[warning] m")]


def test_the_same_story_ends_the_same_with_and_without_a_lock(rig, lock):
    """Raised, repeated, worse, milder, closed and raised anew; an alert open before, too."""

    def story(key, during=lambda: None):
        ids = [rig.raise_(key, "warning", "one").event_id]
        rig.book.mark_read(ids[0], ALICE)
        during()
        ids.append(rig.raise_(key, "info", "two").event_id)
        ids.append(rig.raise_(key, "critical", "three").event_id)
        ids.append(rig.raise_(key, "warning", "four").event_id)
        assert rig.resolve(key) is True
        assert rig.resolve(key) is False
        ids.append(rig.raise_(key, "warning", "five").event_id)
        assert ids[0] == ids[1] == ids[2] == ids[3] != ids[4]
        return ids[0]

    def outcome(key):
        rows = [row for row in rig.stored() if row["key"] == key]
        start = rows[0]["first_at"]
        shown = []
        for row in rows:
            times = ("first_at", "last_at", "resolved_at", "read_at")
            relative = {n: None if row[n] is None else row[n] - start for n in times}
            shown.append({**row, **relative, "key": "", "event_id": ""})
        return shown

    free = story("free")
    releases = []
    held = story("held", lambda: releases.append(lock()))
    assert [a.message for a in rig.book.open() if a.key == "held"] == ["five"]
    releases[0]()
    rig.locked.step()

    assert outcome("held") == outcome("free")
    assert [(r["count"], r["severity"]) for r in outcome("held")] == [
        (4, "warning"),
        (1, "warning"),
    ]
    texts = dict(rig.queued())
    assert len(rig.queued()) == len(texts) == 4
    assert texts[held] == texts[free] == "[critical] three"  # the worst it reached, not the last


def test_an_alert_opened_and_closed_meanwhile_is_stored_and_announced_once(rig, lock):
    release = lock()
    alert = rig.raise_(severity="critical")
    assert rig.resolve() is True
    assert rig.book.open() == ()
    release()
    rig.locked.step()

    (row,) = rig.stored()
    assert (row["first_at"], row["resolved_at"]) == (alert.first_at, alert.first_at + 1)
    assert rig.queued() == [(alert.event_id, "[critical] m")]


def test_an_alert_read_before_waits_for_a_reader_again_when_it_got_worse(rig, lock):
    alert = rig.raise_()
    rig.book.mark_read(alert.event_id, ALICE, "seen")
    release = lock()
    rig.raise_(severity="critical")
    now = rig.clock.now()
    (shown,) = rig.book.open()
    assert awaits_reading(shown, now, True)
    release()
    rig.locked.step()

    (kept,) = rig.book.open()
    assert kept == shown
    assert (kept.read_by, kept.read_severity, kept.severity) == ("alice", "warning", "critical")
    assert awaits_reading(kept, now, True)
    assert rig.queued() == [(alert.event_id, "[critical] m")]


def test_marking_read_fails_while_locked_and_works_afterwards(rig, lock):
    release = lock()
    alert = rig.raise_()
    with pytest.raises(sqlite3.OperationalError) as caught:
        rig.book.mark_read(alert.event_id, ALICE, "fixed")
    assert is_busy(caught.value)
    assert rig.book.get(alert.event_id).read_at is None
    release()

    rig.book.mark_read(alert.event_id, ALICE, "fixed")  # before the runtime has stored the alert
    rig.locked.step()

    (row,) = rig.stored()
    assert (row["read_by"], row["read_severity"], row["count"]) == ("alice", "warning", 1)
    assert [note.note for note in rig.book.notes_of("demo", "k")] == ["fixed"]


def test_closing_nothing_needs_no_lock(rig, lock):
    rig.raise_()
    rig.resolve()
    before = rig.stored()
    lock()

    assert rig.resolve() is False
    assert rig.resolve("never raised") is False

    assert rig.db.locked_since is None  # nothing was even tried
    assert rig.stored() == before


def test_an_unscoped_event_from_before_scopes_is_closed_by_a_scoped_one(rig, lock):
    old = rig.raise_()
    release = lock()
    new = rig.raise_(scope=STAGE)
    assert [a.event_id for a in rig.book.open()] == [new.event_id]
    release()
    rig.locked.step()

    assert [(r["event_id"], r["resolved_at"]) for r in rig.stored()] == [
        (old.event_id, new.first_at),
        (new.event_id, None),
    ]


# --- storing what waited -------------------------------------------------------------------------


def test_the_next_change_stores_what_waits_first(rig, lock):
    release = lock()
    first, second = rig.raise_("a"), rig.raise_("b")
    release()

    third = rig.raise_("c")

    ids = [first.event_id, second.event_id, third.event_id]
    assert [row["event_id"] for row in rig.stored()] == ids
    assert [event_id for event_id, _ in rig.queued()] == ids


def test_a_second_lock_before_everything_is_stored_loses_and_doubles_nothing(rig, lock):
    release = lock()
    alert = rig.raise_()
    rig.locked.step()
    release()
    release = lock()
    rig.locked.step()
    rig.raise_(severity="critical", message="worse")
    release()
    rig.locked.step()

    assert [(r["event_id"], r["count"]) for r in rig.stored()] == [(alert.event_id, 2)]
    assert rig.queued() == [(alert.event_id, "[critical] worse")]


def test_a_failure_halfway_keeps_everything_for_the_next_try(rig, lock, monkeypatch):
    release = lock()
    first, second = rig.raise_("a"), rig.raise_("b")
    release()
    write = rig.outbox._write_row

    def fails_on_the_second(row):
        if row["event_id"] == second.event_id:
            raise sqlite3.OperationalError("disk I/O error")
        write(row)

    with monkeypatch.context() as patch:
        patch.setattr(rig.outbox, "_write_row", fails_on_the_second)
        with pytest.raises(sqlite3.OperationalError):
            rig.locked.step()
    assert rig.stored() == [] and rig.queued() == []
    assert len(rig.book.open()) == 2

    rig.locked.step()

    ids = [first.event_id, second.event_id]
    assert [row["event_id"] for row in rig.stored()] == ids
    assert [event_id for event_id, _ in rig.queued()] == ids


def test_a_change_inside_a_transaction_that_is_rolled_back_stays_in_memory(rig, lock):
    release = lock()
    waiting = rig.raise_("a")
    release()

    with pytest.raises(RuntimeError), rig.db.transaction():
        rig.book.resolve("demo", "a")
        raise RuntimeError("the outer work failed")
    assert rig.stored() == []
    rig.locked.step()

    (row,) = rig.stored()
    assert row["event_id"] == waiting.event_id and row["resolved_at"] is not None


def test_an_alert_stored_before_the_lock_is_still_announced_after_it(rig, lock):
    alert = rig.book.raise_alert("demo", "k", "warning", "m")
    release = lock()
    assert rig.outbox.queue_alert(alert.event_id, "email", "warning", "m") is False
    assert rig.book.resolve("demo", "k") is True
    release()
    rig.locked.step()

    assert rig.queued() == [(alert.event_id, "[warning] m")]


@pytest.mark.parametrize("message", ["\ud800", None])
@pytest.mark.parametrize("again", [False, True])
def test_an_alert_that_can_never_be_stored_does_not_hold_up_the_others(rig, lock, message, again):
    """Refused at once, as without a lock, and not when everything that waits is stored."""
    if again:
        rig.raise_("bad", message="fine at first")
    release = lock()
    good = rig.raise_("good")
    with pytest.raises(ValueError):
        rig.raise_("bad", message=message)
    release()
    rig.locked.step()

    assert good.event_id in [row["event_id"] for row in rig.stored()]
    assert [row["count"] for row in rig.stored()] == [1] * (1 + again)


def test_the_age_counts_whatever_keeps_alerts_from_being_stored(rig, lock, monkeypatch):
    release = lock()
    rig.raise_()
    release()

    def broken():
        raise RuntimeError("broken")

    with monkeypatch.context() as patch:
        patch.setattr(rig.book, "write_late", broken)
        for _ in range(2):
            with pytest.raises(RuntimeError):
                rig.locked.step()
            rig.clock.advance(50)
        assert rig.locked.age() == 100.0
    rig.locked.step()
    assert rig.locked.age() == 0.0


def test_a_really_full_file_keeps_an_alert_in_memory_too(rig):
    limit = rig.db.one("PRAGMA max_page_count")[0]
    rig.db.execute(f"PRAGMA max_page_count = {rig.db.one('PRAGMA page_count')[0]}")
    alert = rig.raise_(message="m" * 100_000)
    assert rig.book.open() == (alert,) and rig.stored() == []
    rig.locked.step()  # a full disk is no failed step
    assert rig.stored() == [] and rig.locked.age() == 0.0  # since just now
    rig.db.execute(f"PRAGMA max_page_count = {limit}")

    rig.locked.step()

    assert [row["event_id"] for row in rig.stored()] == [alert.event_id]
    assert len(rig.queued()) == 1


# --- how long, and the end -----------------------------------------------------------------------


def test_the_age_counts_from_the_first_lock_until_everything_is_stored(rig, lock):
    assert rig.locked.age() == 0.0
    release = lock()
    rig.raise_()
    rig.clock.advance(100)
    rig.locked.step()
    assert rig.locked.age() == 100.0
    release()
    rig.locked.step()
    assert rig.locked.age() == 0.0


def test_a_lock_is_over_once_the_step_finds_it_gone_with_nothing_to_store(rig, lock):
    release = lock()
    with pytest.raises(sqlite3.OperationalError):
        rig.db.execute("DELETE FROM observer_alerts")
    rig.clock.advance(5)
    assert rig.locked.age() == 5.0
    release()
    rig.locked.step()
    assert rig.locked.age() == 0.0


def test_the_last_try_at_a_stop_stores_or_says_what_is_lost(rig, lock, caplog):
    release = lock()
    rig.raise_("a", message="private text")
    rig.locked.close()
    assert "demo a" in caplog.text and "private text" not in caplog.text
    caplog.clear()
    release()
    rig.locked.close()
    assert len(rig.stored()) == len(rig.queued()) == 1
    assert "lost" not in caplog.text
