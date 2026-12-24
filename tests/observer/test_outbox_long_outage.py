"""A channel that is down for long: the outbox keeps trying for seven days, then gives up aloud."""

import logging
import sqlite3
from contextlib import contextmanager

import pytest

from growbridge.observer.outbox import Outbox

MINUTE = 60.0
HOUR = 3600.0
DAY = 24 * HOUR
BASE = 30.0  # the delays of the runtime
CAP = 30 * MINUTE
LOGGER = "growbridge.observer.outbox"


class FakeChannel:
    def __init__(self, clock, outcome):
        self.clock = clock
        self.outcome = outcome
        self.sent: list[tuple[float, str]] = []

    async def send(self, text):
        self.sent.append((self.clock.now(), text))
        return self.outcome

    @property
    def texts(self):
        return [text for _, text in self.sent]

    @property
    def gaps(self):
        times = [at for at, _ in self.sent]
        return [later - earlier for earlier, later in zip(times, times[1:], strict=False)]


@pytest.fixture
def outbox(db, clock):
    return Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)


async def run(outbox, clock, channel, seconds, step=MINUTE):
    """Deliver every ``step`` for ``seconds``, also while the database refuses every write."""
    for _ in range(round(seconds / step)):
        try:
            await outbox.deliver({"telegram": channel})
        except sqlite3.OperationalError:
            pass
        clock.advance(step)


@contextmanager
def locked(db):
    db.never_wait()
    other = sqlite3.connect(db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        yield
    finally:
        other.close()


def given_up(caplog):
    return [message for message in caplog.messages if "given up" in message]


async def test_a_failed_send_is_tried_at_least_every_half_hour_for_seven_days(outbox, clock):
    channel = FakeChannel(clock, "failed")
    outbox.queue_alert("e1", "telegram", "critical", "hot")

    await run(outbox, clock, channel, 7 * DAY - MINUTE)

    assert max(channel.gaps) == CAP
    assert len(channel.sent) > 300
    assert outbox.oldest_undelivered() is not None

    clock.advance(MINUTE)
    sends = len(channel.sent)
    await run(outbox, clock, channel, DAY)
    assert len(channel.sent) == sends


async def test_an_unknown_outcome_is_repeated_every_six_hours_after_twenty_attempts(outbox, clock):
    channel = FakeChannel(clock, "unknown")
    outbox.queue_alert("e1", "telegram", "critical", "hot")

    await run(outbox, clock, channel, 7 * DAY)

    assert max(channel.gaps[:19]) == CAP
    assert set(channel.gaps[19:]) == {6 * HOUR}


async def test_a_failed_send_after_many_unknown_ones_keeps_the_short_delay(outbox, clock):
    channel = FakeChannel(clock, "unknown")
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    await run(outbox, clock, channel, DAY)
    channel.outcome = "failed"
    await run(outbox, clock, channel, DAY)

    assert channel.gaps[-1] == CAP


async def test_after_a_day_the_waiting_alert_arrives_within_half_an_hour_and_once(outbox, clock):
    down, up = FakeChannel(clock, "failed"), FakeChannel(clock, "accepted")
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    await run(outbox, clock, down, DAY)
    works_again = clock.now()

    await run(outbox, clock, up, 2 * DAY)

    [(at, text)] = up.sent
    assert at - works_again <= CAP
    assert text == "[critical] hot"
    assert outbox.oldest_undelivered() is None


async def test_giving_up_is_logged_once_without_the_text_and_ends_the_health_failure(
    db, outbox, clock, caplog
):
    channel = FakeChannel(clock, "failed")
    outbox.queue_alert("e1", "telegram", "critical", "secret")
    outbox.queue_alert("e2", "sms", "critical", "secret")  # a channel without a sender
    await outbox.deliver({"telegram": channel})
    clock.advance(7 * DAY)

    assert outbox.oldest_undelivered() is None
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await run(outbox, clock, channel, HOUR)
        await run(Outbox(db, clock, BASE, CAP), clock, channel, HOUR)  # after a restart too

    first, second = given_up(caplog)
    assert "e1" in first and "telegram" in first
    assert "e2" in second and "sms" in second
    assert "secret" not in caplog.text
    assert len(channel.sent) == 1
    assert outbox.oldest_undelivered() is None


async def test_old_rows_of_an_earlier_version_are_given_up_and_not_sent(db, outbox, clock, caplog):
    rows = (("old", 20, 8 * DAY), ("never-tried", 0, 7 * DAY), ("recent", 20, 6 * DAY))
    for event_id, attempts, age in rows:
        db.execute(
            "INSERT INTO observer_outbox(event_id, channel, text, status, attempts, created_at,"
            " next_at) VALUES (?, 'telegram', ?, 'failed', ?, ?, ?)",
            (event_id, event_id, attempts, clock.now() - age, clock.now() - age + CAP),
        )
    channel = FakeChannel(clock, "accepted")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await run(outbox, clock, channel, HOUR)

    assert channel.texts == ["recent"]
    assert len(given_up(caplog)) == 2


async def test_an_earlier_version_does_not_send_what_was_given_up(db, outbox, clock):
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    clock.advance(7 * DAY)
    await outbox.deliver({})

    due_in_the_earlier_version = db.query(
        "SELECT event_id FROM observer_outbox "
        "WHERE status != 'accepted' AND attempts < 20 AND next_at <= ?",
        (clock.now() + 3650 * DAY,),
    )
    assert due_in_the_earlier_version == []


async def test_a_clock_set_back_does_not_send_what_was_given_up(outbox, clock, caplog):
    channel = FakeChannel(clock, "failed")
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    clock.advance(7 * DAY)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await outbox.deliver({"telegram": channel})
        clock.jump(-5 * DAY)
        await run(outbox, clock, channel, 6 * DAY, step=10 * MINUTE)

    assert channel.sent == []
    assert outbox.oldest_undelivered() is None
    assert len(given_up(caplog)) == 1


@pytest.mark.parametrize("tried", [True, False])
@pytest.mark.parametrize("unwritable", [True, False])
async def test_a_clock_set_back_does_not_hold_up_a_waiting_alert(
    db, outbox, clock, tried, unwritable
):
    down, up = FakeChannel(clock, "failed"), FakeChannel(clock, "accepted")
    outbox.queue_alert("e1", "telegram", "critical", "hot")

    async def set_back_and_deliver():
        if tried:
            await run(outbox, clock, down, HOUR)
        clock.jump(-30 * DAY)
        await run(outbox, clock, up, CAP)

    if unwritable:
        with locked(db):
            await set_back_and_deliver()
    else:
        await set_back_and_deliver()

    assert up.texts == ["[critical] hot"]


async def test_a_small_step_back_does_not_repeat_an_unknown_send_early(outbox, clock):
    channel = FakeChannel(clock, "unknown")
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    await outbox.deliver({"telegram": channel})

    clock.jump(-2)
    await outbox.deliver({"telegram": channel})

    assert len(channel.sent) == 1


async def test_an_alert_queued_while_the_clock_was_behind_is_not_dropped_when_it_is_right(
    outbox, clock
):
    channel = FakeChannel(clock, "accepted")
    clock.jump(-30 * DAY)
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    clock.jump(30 * DAY)

    await outbox.deliver({"telegram": channel})

    assert channel.texts == ["[critical] hot"]


@pytest.mark.parametrize("marked", [True, False])  # by a delivery, before the worse message
async def test_a_worse_message_for_a_given_up_alert_is_sent_as_a_new_one(outbox, clock, marked):
    down, up = FakeChannel(clock, "failed"), FakeChannel(clock, "accepted")
    outbox.queue_alert("e1", "telegram", "warning", "warm")
    await outbox.deliver({"telegram": down})
    clock.advance(7 * DAY)
    if marked:
        await outbox.deliver({"telegram": down})

    assert outbox.queue_alert("e1", "telegram", "warning", "warm") is False
    assert outbox.queue_alert("e1", "telegram", "critical", "hot") is True
    assert outbox.oldest_undelivered() == clock.now()

    await run(outbox, clock, down, 6 * DAY)  # it has seven days of its own
    await run(outbox, clock, up, HOUR)
    assert up.texts == ["[critical] hot"]


async def test_a_worse_message_for_one_waiting_over_a_day_has_seven_days_of_its_own(outbox, clock):
    down, up = FakeChannel(clock, "failed"), FakeChannel(clock, "accepted")
    outbox.queue_alert("e1", "telegram", "warning", "warm")
    await run(outbox, clock, down, 7 * DAY - HOUR)

    outbox.queue_alert("e1", "telegram", "critical", "hot")
    assert outbox.oldest_undelivered() == clock.now()
    await run(outbox, clock, down, 6 * DAY)
    await run(outbox, clock, up, HOUR)

    assert up.texts == ["[critical] hot"]


@pytest.mark.parametrize(("waited", "keeps_age"), [(DAY, True), (DAY + 1, False)])
def test_a_worse_message_keeps_the_age_of_one_waiting_up_to_a_day(outbox, clock, waited, keeps_age):
    first = clock.now()
    outbox.queue_alert("e1", "telegram", "warning", "warm")
    clock.advance(waited)

    outbox.queue_alert("e1", "telegram", "critical", "hot")

    assert outbox.oldest_undelivered() == (first if keeps_age else clock.now())


async def test_outcomes_kept_in_memory_stay_bounded(db, outbox, clock, caplog):
    channel = FakeChannel(clock, "failed")
    outbox.queue_alert("e1", "telegram", "critical", "secret")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with locked(db):
            await run(outbox, clock, channel, 2 * DAY)
            assert len(outbox._unrecorded["e1", "telegram"]) == 20
        assert max(channel.gaps) == CAP  # the backoff went on
        lost = len(channel.sent) - 20
        assert len([m for m in caplog.messages if "is not recorded" in m]) == lost

    await outbox.deliver({})
    assert len(outbox.results("e1", "telegram")) == 20
    assert db.one("SELECT attempts FROM observer_outbox")["attempts"] == len(channel.sent)
    assert "secret" not in caplog.text


async def test_giving_up_waits_for_a_database_that_can_be_written_but_sends_nothing(
    db, outbox, clock, caplog
):
    channel = FakeChannel(clock, "failed")
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with locked(db):
            await run(outbox, clock, channel, HOUR)
            clock.advance(7 * DAY)
            sends = len(channel.sent)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                await outbox.deliver({"telegram": channel})
            assert outbox.oldest_undelivered() is None
        await run(outbox, clock, channel, HOUR)

    assert len(channel.sent) == sends
    assert len(given_up(caplog)) == 1


async def test_a_late_record_does_not_revive_what_was_given_up(db, outbox, clock, caplog):
    channel = FakeChannel(clock, None)  # an outcome the table refuses, so it stays in memory
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(2):
            with pytest.raises(sqlite3.IntegrityError):
                await outbox.deliver({"telegram": channel})
            clock.advance(7 * DAY)
        [kept] = outbox._unrecorded["e1", "telegram"]
        outbox._unrecorded["e1", "telegram"] = (type(kept)(kept.text, "failed", 1, kept.at, 0.0),)
        await run(outbox, clock, channel, HOUR)

    assert outbox.results("e1", "telegram") == ("failed",)
    assert len(channel.sent) == 1
    assert len(given_up(caplog)) == 1


async def test_an_accepted_send_that_is_not_recorded_yet_is_never_given_up(
    db, outbox, clock, caplog
):
    channel = FakeChannel(clock, "accepted")
    outbox.queue_alert("e1", "telegram", "critical", "hot")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with locked(db):
            await run(outbox, clock, channel, HOUR)
            clock.advance(7 * DAY)
            await run(outbox, clock, channel, HOUR)
        await run(outbox, clock, channel, HOUR)

    assert outbox.status("e1", "telegram") == "accepted"
    assert len(channel.sent) == 1
    assert given_up(caplog) == []
