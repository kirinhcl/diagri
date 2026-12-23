"""An open alert that gets worse is announced again, once per channel and severity reached."""

from types import SimpleNamespace

import pytest

from growbridge.observer.alerts import AlertBook
from growbridge.observer.outbox import Outbox
from growbridge.observer.service import Observer
from growbridge.runtime import Runtime

BASE = 10.0


class Channel:
    """Answers every send with ``outcome``; ``during`` runs once, while a send is under way."""

    def __init__(self, outcome="accepted", during=None):
        self.outcome = outcome
        self.during = during
        self.sent: list[str] = []

    async def send(self, text):
        self.sent.append(text)
        if self.during is not None:
            during, self.during = self.during, None
            during()
        return self.outcome


class Rig:
    def __init__(self, db, clock, channels=("telegram",)):
        self.clock = clock
        self.book = AlertBook(db, clock)
        self.outbox = Outbox(db, clock, base_seconds=BASE, cap_seconds=40, max_attempts=3)
        self.channels = {name: Channel() for name in channels}
        self.observer = Observer(
            SimpleNamespace(active_stage=lambda: None),
            lambda: (),
            self.book,
            self.outbox,
            (),
            clock,
            notify_channels=channels,
        )

    def raise_(self, severity, message="stuck"):
        return self.book.raise_alert("frozen_reading", "temp", severity, message)

    def rise_and_queue(self):
        self.raise_("critical")
        self.observer._queue_open_alerts()

    def announce_like_the_runtime(self, alert):
        Runtime._announce(SimpleNamespace(observer=self.observer, outbox=self.outbox), alert)

    async def beat(self, seconds=1.0):
        await self.observer.tick()
        await self.outbox.deliver(self.channels)
        self.clock.advance(seconds)

    @property
    def sent(self):
        return self.channels["telegram"].sent


@pytest.fixture
def rig(db, clock):
    return Rig(db, clock)


async def test_a_rise_sends_one_new_message_on_every_channel(db, clock):
    rig = Rig(db, clock, ("telegram", "email"))
    rig.raise_("warning")
    await rig.beat()
    rig.raise_("critical", "stuck, protection uses it")
    for _ in range(3):
        await rig.beat()

    expected = ["[warning] stuck", "[critical] stuck, protection uses it"]
    assert rig.channels["telegram"].sent == expected
    assert rig.channels["email"].sent == expected


async def test_a_repeat_at_the_same_severity_or_a_fall_sends_nothing(rig):
    for severity in ("critical", "critical", "warning", "info"):
        rig.raise_(severity)
        await rig.beat()

    assert rig.sent == ["[critical] stuck"]


async def test_a_flapping_alert_sends_one_message_per_severity_reached(rig):
    for severity in ("info", "warning", "info", "warning", "critical", "warning", "critical"):
        rig.raise_(severity)
        await rig.beat()

    assert rig.sent == ["[info] stuck", "[warning] stuck", "[critical] stuck"]


async def test_a_rise_stored_before_a_restart_is_still_sent_after_it(rig, db, clock):
    rig.raise_("warning")
    await rig.beat()
    rig.raise_("critical")  # the process ends here, before the tick queues it

    restarted = Rig(db, clock)
    await restarted.beat()
    await restarted.beat()

    assert restarted.sent == ["[critical] stuck"]


async def test_the_severity_already_sent_is_remembered_over_a_restart(rig, db, clock):
    for severity in ("warning", "critical", "warning"):
        rig.raise_(severity)
        await rig.beat()

    restarted = Rig(db, clock)
    restarted.raise_("critical")
    await restarted.beat()

    assert restarted.sent == []


@pytest.mark.parametrize(
    ("severity_now", "sent"), [("warning", []), ("critical", ["[critical] stuck"])]
)
async def test_an_alert_sent_by_an_earlier_version_is_sent_again_only_if_it_is_worse_now(
    rig, db, severity_now, sent
):
    alert = rig.raise_("warning")
    db.execute(  # the row an earlier version left behind
        "INSERT INTO observer_outbox(event_id, channel, text, status, attempts, created_at,"
        " next_at) VALUES (?, 'telegram', '[warning] stuck', 'accepted', 1, 0, 0)",
        (alert.event_id,),
    )
    rig.raise_(severity_now)

    await rig.beat()
    await rig.beat()

    assert rig.sent == sent


@pytest.mark.parametrize("runtime_first", [True, False])
async def test_the_runtime_and_the_tick_never_announce_the_same_severity_twice(rig, runtime_first):
    alert = rig.raise_("warning")
    if runtime_first:
        rig.announce_like_the_runtime(alert)
        await rig.beat()
    else:
        await rig.beat()
        rig.announce_like_the_runtime(alert)
    await rig.beat()
    rig.raise_("critical")
    await rig.beat()
    rig.announce_like_the_runtime(alert)  # even a late one changes nothing
    await rig.beat()

    assert rig.sent == ["[warning] stuck", "[critical] stuck"]


@pytest.mark.parametrize("outcome", ["failed", "unknown"])
@pytest.mark.parametrize("beats", [1, 6])  # still being retried, and every attempt used up
async def test_a_rise_replaces_an_undelivered_message_and_is_sent_at_once(rig, outcome, beats):
    rig.channels["telegram"].outcome = outcome
    rig.raise_("warning")
    for _ in range(beats):
        await rig.beat(40 if beats > 1 else 1)
    assert set(rig.sent) == {"[warning] stuck"}

    rig.channels["telegram"] = Channel()
    rig.raise_("critical")
    await rig.beat(40)
    assert rig.sent == ["[critical] stuck"]
    for _ in range(3):
        await rig.beat(40)

    assert rig.sent == ["[critical] stuck"]  # and no old "[warning]" after it
    assert rig.outbox.oldest_undelivered() is None


async def test_a_rise_during_the_send_of_the_first_message_is_not_lost(rig):
    channel = rig.channels["telegram"] = Channel(during=rig.rise_and_queue)
    alert = rig.raise_("warning")
    await rig.beat()
    assert rig.outbox.status(alert.event_id, "telegram") == "pending"  # the critical one waits
    await rig.beat()
    await rig.beat()

    assert channel.sent == ["[warning] stuck", "[critical] stuck"]


async def test_a_message_replaced_while_another_is_being_sent_does_not_go_out(rig):
    channel = rig.channels["telegram"] = Channel(during=rig.rise_and_queue)
    rig.outbox.queue_notification("report:p1:2026-11-10", "telegram", "report")
    rig.clock.advance(1)
    rig.raise_("warning")
    await rig.beat()
    await rig.beat()

    assert channel.sent == ["report", "[critical] stuck"]


async def test_a_new_event_after_a_resolve_starts_fresh(rig):
    for _ in range(2):
        for severity in ("warning", "critical"):
            rig.raise_(severity)
            await rig.beat()
        rig.book.resolve("frozen_reading", "temp")

    assert rig.sent == ["[warning] stuck", "[critical] stuck"] * 2


async def test_a_rise_is_not_queued_for_a_channel_without_a_sender(db, clock):
    before = Rig(db, clock, ("telegram", "email"))
    before.raise_("warning")
    await before.observer.tick()  # queued on both, sent on neither

    after = Rig(db, clock, ("telegram",))  # email lost its sender
    after.raise_("critical")
    await after.beat()

    rows = db.query("SELECT channel, text FROM observer_outbox")
    assert {row["channel"]: row["text"] for row in rows} == {
        "telegram": "[critical] stuck",
        "email": "[warning] stuck",
    }


def test_a_rise_keeps_the_age_of_a_message_that_never_got_through(rig, clock):
    first = clock.now()
    rig.outbox.queue_alert("e1", "telegram", "warning", "stuck")
    clock.advance(800)

    assert rig.outbox.queue_alert("e1", "telegram", "critical", "stuck") is True

    assert rig.outbox.oldest_undelivered() == first  # the run health still sees a dead channel


async def test_a_rise_after_a_delivered_message_starts_a_new_age(rig, clock):
    rig.outbox.queue_alert("e1", "telegram", "warning", "stuck")
    await rig.outbox.deliver(rig.channels)
    clock.advance(5000)

    rig.outbox.queue_alert("e1", "telegram", "critical", "stuck")

    assert rig.outbox.oldest_undelivered() == clock.now()


def test_a_queued_text_without_a_severity_is_never_replaced(rig):
    rig.outbox.queue_notification("e1", "telegram", "plain text")

    assert rig.outbox.queue_alert("e1", "telegram", "critical", "stuck") is False


def test_a_queued_text_without_a_severity_is_logged_once_and_never_quoted(rig, caplog):
    for channel in ("telegram", "email"):
        rig.outbox.queue_notification("e1", channel, "plain text")

    for _ in range(3):  # the tick asks again for as long as the alert is open
        for channel in ("telegram", "email"):
            rig.outbox.queue_alert("e1", channel, "critical", "stuck")

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2
    for message, channel in zip(warnings, ("telegram", "email"), strict=True):
        assert "e1" in message and channel in message
        assert "plain text" not in message and "stuck" not in message


async def test_an_alert_with_a_readable_severity_logs_no_warning(rig, caplog):
    for severity in ("warning", "warning", "critical", "info"):
        rig.raise_(severity)
        await rig.beat()

    assert [r for r in caplog.records if r.levelname == "WARNING"] == []
