import asyncio
import logging
import sqlite3

import pytest

from growbridge.observer import outbox as outbox_module
from growbridge.observer.outbox import Outbox

BASE = 10.0
CAP = 40.0


class FakeChannel:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.sent: list[str] = []

    async def send(self, text):
        self.sent.append(text)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def outbox(db, clock):
    return Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)


def test_queue_is_idempotent_per_event_and_channel(outbox):
    assert outbox.queue_notification("e1", "telegram", "hot") is True
    assert outbox.queue_notification("e1", "telegram", "hot again") is False
    assert outbox.queue_notification("e1", "email", "hot") is True
    assert outbox.queue_notification("e2", "telegram", "cold") is True


def test_an_alert_queued_already_and_not_worse_needs_no_lock(outbox, db):
    outbox.queue_alert("e1", "telegram", "warning", "hot")
    outbox.queue_notification("e2", "telegram", "opens with no severity")
    db.never_wait()
    blocker = sqlite3.connect(db.path, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        assert outbox.queue_alert("e1", "telegram", "warning", "hot") is False
        assert outbox.queue_alert("e1", "telegram", "info", "warm") is False
        assert outbox.queue_alert("e2", "telegram", "critical", "hot") is False
        assert db.locked_since is None  # no write was tried

        for event_id in ("e1", "new"):  # worse, and not queued yet: they wait in memory
            assert outbox.queue_alert(event_id, "telegram", "critical", "very hot") is False
        assert db.locked_since is not None and outbox.waiting
    finally:
        blocker.close()
    assert outbox.queue_alert("next", "telegram", "critical", "very hot") is True
    assert not outbox.waiting
    texts = db.query("SELECT event_id, text FROM observer_outbox WHERE event_id != 'e2'")
    hot = "[critical] very hot"
    assert {tuple(row) for row in texts} == {("e1", hot), ("new", hot), ("next", hot)}


async def test_accepted_notification_is_not_sent_twice(outbox):
    channel = FakeChannel("accepted")
    outbox.queue_notification("e1", "telegram", "hot")

    assert await outbox.deliver({"telegram": channel}) == 1
    assert await outbox.deliver({"telegram": channel}) == 0

    assert channel.sent == ["hot"]
    assert outbox.status("e1", "telegram") == "accepted"
    assert outbox.oldest_undelivered() is None


async def test_failed_delivery_backs_off_exponentially_up_to_the_cap(outbox, clock):
    channel = FakeChannel("failed")
    outbox.queue_notification("e1", "telegram", "hot")
    delays = []

    await outbox.deliver({"telegram": channel})
    for _ in range(5):
        before = len(channel.sent)
        waited = 0.0
        while len(channel.sent) == before:
            clock.advance(1)
            waited += 1
            await outbox.deliver({"telegram": channel})
        delays.append(waited)

    assert delays == [10.0, 20.0, 40.0, 40.0, 40.0]


async def test_unknown_outcome_is_kept_and_retried_until_accepted(outbox, clock):
    channel = FakeChannel("unknown", "accepted")
    outbox.queue_notification("e1", "telegram", "hot")

    await outbox.deliver({"telegram": channel})
    assert outbox.status("e1", "telegram") == "unknown"
    assert outbox.oldest_undelivered() is not None

    assert await outbox.deliver({"telegram": channel}) == 0  # still backing off
    clock.advance(BASE)
    assert await outbox.deliver({"telegram": channel}) == 1

    assert outbox.status("e1", "telegram") == "accepted"
    assert outbox.results("e1", "telegram") == ("unknown", "accepted")
    assert channel.sent == ["hot", "hot"]  # a duplicate message is the accepted cost


async def test_channel_exception_counts_as_unknown(outbox):
    outbox.queue_notification("e1", "telegram", "hot")

    await outbox.deliver({"telegram": FakeChannel(RuntimeError("socket closed"))})

    assert outbox.status("e1", "telegram") == "unknown"


async def test_channels_are_independent(outbox, clock):
    telegram, email = FakeChannel("accepted"), FakeChannel("failed", "accepted")
    outbox.queue_notification("e1", "telegram", "hot")
    outbox.queue_notification("e1", "email", "hot")

    await outbox.deliver({"telegram": telegram, "email": email})
    clock.advance(BASE)
    await outbox.deliver({"telegram": telegram, "email": email})

    assert len(telegram.sent) == 1
    assert len(email.sent) == 2
    assert outbox.status("e1", "email") == "accepted"


async def test_unconfigured_channel_is_left_pending(outbox):
    outbox.queue_notification("e1", "sms", "hot")

    assert await outbox.deliver({"telegram": FakeChannel("accepted")}) == 0

    assert outbox.status("e1", "sms") == "pending"
    assert outbox.oldest_undelivered() is not None


@pytest.mark.parametrize(("outcome", "sends"), [("failed", 5), ("unknown", 2)])
async def test_only_unknown_outcomes_slow_down_at_the_configured_attempts(
    db, clock, outcome, sends
):
    limited = Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP, max_attempts=2)
    channel = FakeChannel(outcome)
    limited.queue_notification("e1", "telegram", "hot")

    for _ in range(5):
        await limited.deliver({"telegram": channel})
        clock.advance(CAP)

    assert len(channel.sent) == sends
    assert limited.oldest_undelivered() is not None  # still reported as undelivered


async def test_queue_survives_a_new_outbox_on_the_same_database(db, clock, outbox):
    outbox.queue_notification("e1", "telegram", "hot")
    channel = FakeChannel("accepted")

    reopened = Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)

    assert await reopened.deliver({"telegram": channel}) == 1
    assert reopened.oldest_undelivered() is None


def test_oldest_undelivered_is_the_creation_time_of_the_oldest(outbox, clock):
    assert outbox.oldest_undelivered() is None
    first = clock.now()
    outbox.queue_notification("e1", "telegram", "a")
    clock.advance(100)
    outbox.queue_notification("e2", "telegram", "b")

    assert outbox.oldest_undelivered() == first


def test_oldest_undelivered_can_be_limited_to_channels_that_have_a_sender(outbox, clock):
    outbox.queue_notification("e1", "sms", "a")
    clock.advance(100)
    second = clock.now()
    outbox.queue_notification("e2", "telegram", "b")

    assert outbox.oldest_undelivered(["telegram", "email"]) == second
    assert outbox.oldest_undelivered([]) is None


async def test_channel_exception_is_logged_by_type_without_its_message(outbox, caplog):
    outbox.queue_notification("e1", "telegram", "hot")

    with caplog.at_level(logging.WARNING, logger="growbridge.observer.outbox"):
        await outbox.deliver({"telegram": FakeChannel(RuntimeError("secret-token-xyz"))})

    assert "RuntimeError" in caplog.text
    assert "secret-token-xyz" not in caplog.text


async def test_backoff_exponent_is_capped_so_it_cannot_overflow(db, clock):
    big = Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP, max_attempts=10_000)
    big.queue_notification("e1", "telegram", "hot")
    db.execute("UPDATE observer_outbox SET attempts = 5000")

    await big.deliver({"telegram": FakeChannel("failed")})

    row = db.one("SELECT attempts, next_at FROM observer_outbox")
    assert row["attempts"] == 5001
    assert row["next_at"] == clock.now() + CAP


class SilentChannel:
    """A channel whose sends never answer."""

    async def send(self, text):
        await asyncio.Event().wait()


async def test_a_send_that_does_not_answer_in_time_is_unknown_and_the_next_is_still_tried(
    outbox, monkeypatch
):
    monkeypatch.setattr(outbox_module, "SEND_LIMIT_SECONDS", 0.05)
    outbox.queue_notification("e1", "slow", "first")
    outbox.queue_notification("e2", "fast", "second")

    channels = {"slow": SilentChannel(), "fast": FakeChannel("accepted")}
    await asyncio.wait_for(outbox.deliver(channels), 2.0)

    assert outbox.results("e1", "slow") == ("unknown",)  # backs off like any unknown outcome
    assert outbox.status("e2", "fast") == "accepted"
