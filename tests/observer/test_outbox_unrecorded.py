"""The outbox while its database cannot be written: a notification that was sent is not sent again
at every delivery, and its outcome is recorded once the database can be written again."""

import asyncio
import logging
import sqlite3
from contextlib import contextmanager

import pytest

from growbridge.archive import db as db_module
from growbridge.observer.outbox import Outbox

BASE = 10.0
CAP = 40.0
MANY_PAGES = 1_000_000


class FakeChannel:
    """Answers with ``outcomes`` in turn, then with the last one for ever."""

    def __init__(self, *outcomes, on_send=None):
        self.outcomes = list(outcomes)
        self.on_send = on_send
        self.sent: list[str] = []

    async def send(self, text):
        self.sent.append(text)
        if self.on_send is not None:
            self.on_send()
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


@pytest.fixture
def outbox(db, clock):
    return Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)


def fill(db):
    """No room for one more delivery, as on a full disk: the file may not grow, and the smallest
    possible rows have taken what was left in it."""
    db.execute("PRAGMA max_page_count = 1")  # SQLite raises this to the present size
    with pytest.raises(sqlite3.OperationalError, match="full"):
        while True:
            db.execute(
                "INSERT INTO observer_deliveries(event_id, channel, outcome, at) "
                "VALUES ('', '', '', 0)"
            )


def make_room(db):
    db.execute(f"PRAGMA max_page_count = {MANY_PAGES}")


@contextmanager
def locked(db):
    """Another connection holds the write lock."""
    other = sqlite3.connect(db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        yield
    finally:
        other.close()


@pytest.fixture
def short_wait(db, monkeypatch):
    monkeypatch.setattr(db_module, "BUSY_SECONDS", 0.2)
    db.execute("PRAGMA busy_timeout = 200")


def deliveries(db):
    rows = db.query(
        "SELECT event_id, outcome, at FROM observer_deliveries WHERE event_id != '' ORDER BY id"
    )
    return [tuple(row) for row in rows]


async def fails(outbox, channels):
    with pytest.raises(sqlite3.Error):
        await outbox.deliver(channels)


async def test_an_accepted_notification_is_sent_once_while_the_disk_is_full(db, outbox, clock):
    channel = FakeChannel("accepted")
    outbox.queue_notification("e1", "telegram", "hot")
    fill(db)
    sent_at = clock.now()

    for _ in range(200):  # the error surfaces every time, longer than the slowest backoff
        await fails(outbox, {"telegram": channel})
        clock.advance(1)

    assert channel.sent == ["hot"]
    assert outbox.status("e1", "telegram") == "pending"

    make_room(db)
    await outbox.deliver({"telegram": channel})
    await outbox.deliver({"telegram": channel})

    assert channel.sent == ["hot"]
    assert outbox.status("e1", "telegram") == "accepted"
    assert deliveries(db) == [("e1", "accepted", sent_at)]


async def test_no_write_waits_for_the_lock_after_one_has_failed(
    db, outbox, short_wait, monkeypatch
):
    channel = FakeChannel("accepted")
    for number in range(5):
        outbox.queue_notification(f"e{number}", "telegram", f"text {number}")
    waits, begin = [], db._begin

    def recorded_begin(wait):
        waits.append(wait)
        begin(wait)

    monkeypatch.setattr(db, "_begin", recorded_begin)

    with locked(db):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await outbox.deliver({"telegram": channel})
        first, waits[:] = list(waits), []
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await outbox.deliver({"telegram": channel})

    assert channel.sent == [f"text {number}" for number in range(5)]  # all of them, once
    assert first == [True, False, False, False, False]
    assert waits == [False] * 5  # what is safe in memory never holds up the event loop

    await outbox.deliver({"telegram": channel})
    assert [event for event, _, _ in deliveries(db)] == [f"e{number}" for number in range(5)]


async def test_unknown_and_failed_are_sent_again_by_the_usual_backoff(db, outbox, clock):
    channel = FakeChannel("unknown", "failed", "unknown", "accepted")
    outbox.queue_notification("e1", "telegram", "hot")
    fill(db)
    start, sent_at = clock.now(), []

    for _ in range(100):
        before = len(channel.sent)
        await fails(outbox, {"telegram": channel})
        if len(channel.sent) > before:
            sent_at.append(clock.now() - start)
        clock.advance(1)

    assert sent_at == [0.0, 10.0, 30.0, 70.0]  # delays of 10, 20 and 40 s

    make_room(db)
    await outbox.deliver({"telegram": channel})

    assert outbox.status("e1", "telegram") == "accepted"
    assert db.one("SELECT attempts FROM observer_outbox")["attempts"] == 4
    outcomes = ("unknown", "failed", "unknown", "accepted")
    assert deliveries(db) == [
        ("e1", outcome, start + at) for outcome, at in zip(outcomes, sent_at, strict=True)
    ]


async def test_the_backoff_goes_on_where_it_was_once_the_outcome_is_recorded(db, outbox, clock):
    channel = FakeChannel("failed")
    outbox.queue_notification("e1", "telegram", "hot")
    fill(db)
    await fails(outbox, {"telegram": channel})

    make_room(db)
    clock.advance(BASE - 1)
    await outbox.deliver({"telegram": channel})
    assert len(channel.sent) == 1  # counted from the send, not from the late record
    clock.advance(1)
    await outbox.deliver({"telegram": channel})
    assert len(channel.sent) == 2


async def test_unrecorded_sends_count_towards_the_slower_repeats_of_an_unknown_one(db, clock):
    limited = Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP, max_attempts=2)
    channel = FakeChannel("unknown")
    limited.queue_notification("e1", "telegram", "hot")
    fill(db)

    for _ in range(5):
        await fails(limited, {"telegram": channel})
        clock.advance(CAP)

    assert len(channel.sent) == 2


async def test_a_worse_message_is_sent_at_once_and_both_sends_are_recorded(db, outbox, clock):
    channel = FakeChannel("accepted")
    outbox.queue_alert("e1", "telegram", "warning", "warm")
    fill(db)
    await fails(outbox, {"telegram": channel})
    make_room(db)
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    fill(db)

    for _ in range(3):
        await fails(outbox, {"telegram": channel})
        clock.advance(1)
    assert channel.sent == ["[warning] warm", "[critical] hot"]

    make_room(db)
    assert await outbox.deliver({"telegram": channel}) == 0
    assert outbox.status("e1", "telegram") == "accepted"
    assert outbox.results("e1", "telegram") == ("accepted", "accepted")


async def test_a_record_of_the_milder_message_leaves_the_worse_one_pending(db, outbox):
    channel = FakeChannel("accepted")
    outbox.queue_alert("e1", "telegram", "warning", "warm")
    fill(db)
    await fails(outbox, {"telegram": channel})
    make_room(db)
    outbox.queue_alert("e1", "telegram", "critical", "hot")

    assert await outbox.deliver({"telegram": channel}) == 1
    assert channel.sent == ["[warning] warm", "[critical] hot"]
    assert outbox.results("e1", "telegram") == ("accepted", "accepted")


async def test_an_outcome_that_cannot_be_stored_does_not_hold_up_the_others(db, outbox):
    broken, fine = FakeChannel(None), FakeChannel("accepted")
    outbox.queue_notification("e1", "email", "first")
    outbox.queue_notification("e2", "telegram", "second")

    for _ in range(3):
        await fails(outbox, {"email": broken, "telegram": fine})

    assert outbox.status("e2", "telegram") == "accepted"
    assert (broken.sent, fine.sent) == (["first"], ["second"])


async def test_a_later_different_error_is_logged_without_the_text(db, outbox, caplog):
    broken = FakeChannel(None)  # an outcome the table refuses
    filling = FakeChannel("accepted", on_send=lambda: fill(db))
    outbox.queue_notification("e1", "email", "secret one")
    outbox.queue_notification("e2", "telegram", "secret two")

    with caplog.at_level(logging.WARNING, logger="growbridge.observer.outbox"):
        with pytest.raises(sqlite3.IntegrityError):
            await outbox.deliver({"email": broken, "telegram": filling})
        [message] = caplog.messages
        assert "e2" in message and "telegram" in message and "OperationalError" in message

        caplog.clear()
        with pytest.raises(sqlite3.Error):  # the same for the outcomes kept in memory
            await outbox.deliver({"email": broken, "telegram": filling})
        assert len(caplog.messages) == 1
    assert "secret" not in caplog.text


async def test_a_later_error_of_the_same_kind_is_not_logged(db, outbox, caplog):
    for number in range(3):
        outbox.queue_notification(f"e{number}", "telegram", f"text {number}")
    fill(db)

    with caplog.at_level(logging.WARNING, logger="growbridge.observer.outbox"):
        await fails(outbox, {"telegram": FakeChannel("accepted")})

    assert caplog.messages == []  # the error that is raised names the cause


async def test_a_cancel_during_a_later_send_keeps_the_unrecorded_outcome(db, outbox):
    waiting = asyncio.Event()

    class SilentChannel:
        async def send(self, text):
            waiting.set()
            await asyncio.Event().wait()

    telegram, email = FakeChannel("accepted"), FakeChannel("accepted")
    outbox.queue_notification("e1", "telegram", "first")
    outbox.queue_notification("e2", "email", "second")
    fill(db)

    job = asyncio.create_task(outbox.deliver({"telegram": telegram, "email": SilentChannel()}))
    reached = asyncio.create_task(waiting.wait())
    await asyncio.wait([job, reached], return_when=asyncio.FIRST_COMPLETED)
    reached.cancel()
    assert waiting.is_set()  # the first failure did not end the delivery
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    make_room(db)
    await outbox.deliver({"telegram": telegram, "email": email})

    assert (telegram.sent, email.sent) == (["first"], ["second"])
    assert outbox.results("e1", "telegram") == ("accepted",)
    assert outbox.results("e2", "email") == ("accepted",)


async def test_a_cancel_that_meets_the_failing_write_keeps_the_outcome(db, outbox):
    channel = FakeChannel("accepted", on_send=lambda: job.cancel())
    outbox.queue_notification("e1", "telegram", "hot")
    fill(db)

    job = asyncio.create_task(outbox.deliver({"telegram": channel}))
    await asyncio.wait([job])
    make_room(db)
    await outbox.deliver({"telegram": channel})

    assert channel.sent == ["hot"]
    assert outbox.results("e1", "telegram") == ("accepted",)


async def test_an_accepted_notification_is_not_overdue_while_its_record_waits(db, outbox, clock):
    outbox.queue_notification("e1", "telegram", "first")
    clock.advance(5)
    second = clock.now()
    outbox.queue_notification("e2", "email", "second")
    fill(db)

    await fails(outbox, {"telegram": FakeChannel("accepted")})

    assert outbox.status("e1", "telegram") == "pending"
    assert outbox.oldest_undelivered() == second  # the others still count
    assert outbox.oldest_undelivered(["telegram"]) is None


@pytest.mark.parametrize("outcome", ["unknown", "failed"])
async def test_a_notification_not_accepted_counts_while_its_record_waits(
    db, outbox, clock, outcome
):
    queued_at = clock.now()
    outbox.queue_notification("e1", "telegram", "hot")
    fill(db)
    channel = FakeChannel(outcome, "accepted")

    await fails(outbox, {"telegram": channel})
    assert outbox.oldest_undelivered() == queued_at

    clock.advance(BASE)
    await fails(outbox, {"telegram": channel})
    assert outbox.oldest_undelivered() is None  # the last send is the one that counts


async def test_a_worse_message_after_an_unrecorded_accepted_one_starts_a_new_age(db, outbox, clock):
    outbox.queue_alert("e1", "telegram", "warning", "warm")
    fill(db)
    await fails(outbox, {"telegram": FakeChannel("accepted")})
    make_room(db)
    clock.advance(5000)

    outbox.queue_alert("e1", "telegram", "critical", "hot")

    assert outbox.oldest_undelivered() == clock.now()  # undelivered, but only since now


@pytest.mark.parametrize("outcome", ["unknown", "failed"])
async def test_a_worse_message_keeps_the_age_when_the_unrecorded_one_was_not_accepted(
    db, outbox, clock, outcome
):
    queued_at = clock.now()
    outbox.queue_alert("e1", "telegram", "warning", "warm")
    fill(db)
    await fails(outbox, {"telegram": FakeChannel(outcome)})
    make_room(db)
    clock.advance(5000)

    outbox.queue_alert("e1", "telegram", "critical", "hot")

    assert outbox.oldest_undelivered() == queued_at


async def test_a_restart_forgets_the_unrecorded_outcome(db, clock, outbox):
    channel = FakeChannel("accepted")
    outbox.queue_notification("e1", "telegram", "hot")
    fill(db)
    await fails(outbox, {"telegram": channel})
    make_room(db)

    reopened = Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)
    await reopened.deliver({"telegram": channel})

    assert channel.sent == ["hot", "hot"]  # the duplicate is the accepted cost
