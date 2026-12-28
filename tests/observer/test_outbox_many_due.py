"""Thousands of notifications due at once: the work of a delivery grows with their number and not
with its square, the event loop runs between two sends, and the rules of the turns still hold.
Rows looked at and turns of the loop are counted, never time."""

import asyncio
import random
import sqlite3
from contextlib import contextmanager

import pytest

from growbridge.observer.outbox import OVERDUE_TURN, Outbox

BASE, CAP = 30.0, 1800.0
MANY = 10_000
LOOKS_PER_ROW = 10  # rows read or looked at in one delivery, for each notification
TURN_LIMIT = 100_000  # of the loop; a test that needs more hangs


class Channel:
    """Answers at once, so a send alone never gives the loop back."""

    def __init__(self, outcome="failed", on_send=lambda text: None):
        self.outcome, self.on_send = outcome, on_send
        self.sent = []

    async def send(self, text):
        self.sent.append(text)
        self.on_send(text)
        return self.outcome


class Work:
    """Counts the rows an outbox reads and looks at; stops a delivery that does far too much."""

    def __init__(self, outbox, monkeypatch, limit):
        self.looks, self.limit = 0, limit
        self._count(outbox.db, "query", len, monkeypatch)
        self._count(outbox._rows, "unfinished", len, monkeypatch)
        self._count(outbox, "_over", lambda _: 1, monkeypatch)
        self._count(outbox, "_row", lambda _: 1, monkeypatch)

    def _count(self, owner, name, size, monkeypatch):
        real = getattr(owner, name)

        def counted(*args, **kwargs):
            found = real(*args, **kwargs)
            self.looks += size(found)
            assert self.looks <= self.limit, "the work grows with sends times rows"
            return found

        monkeypatch.setattr(owner, name, counted)


class Turns:
    """Counts the turns of the event loop that another task gets."""

    def __init__(self):
        self.count = 0

    async def _run(self):
        while True:
            self.count += 1
            assert self.count < TURN_LIMIT
            await asyncio.sleep(0)

    async def during(self, work):
        ticker = asyncio.create_task(self._run())
        try:
            return await work
        finally:
            ticker.cancel()


@pytest.fixture
def outbox(db, clock):
    db.execute("PRAGMA synchronous = OFF")  # only quicker: nothing here is about a crash
    return Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)


def fill_table(db, clock, rows):
    """``rows``: (event id, channel, attempts, seconds since it was queued, seconds overdue)."""
    now = clock.now()
    with db.transaction():
        db.connection.executemany(
            "INSERT INTO observer_outbox(event_id, channel, text, status, attempts, created_at,"
            " next_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (event, channel, f"[critical] {event}", "failed", attempts, now - age, now - late)
                for event, channel, attempts, age, late in rows
            ],
        )


def backlog(count, channel="email"):
    return [(f"old{number:05}", channel, 0, count - number, 1.0) for number in range(count)]


@contextmanager
def locked(db):
    db.never_wait()
    other = sqlite3.connect(db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        yield
    finally:
        other.close()


# --- the work and the loop ------------------------------------------------------------------------


@pytest.mark.parametrize("writable", [True, False])
async def test_a_channel_that_fails_at_once_neither_holds_the_loop_nor_multiplies_the_work(
    db, clock, outbox, monkeypatch, writable
):
    fill_table(db, clock, backlog(MANY))
    turns, seen = Turns(), []
    channel = Channel(on_send=lambda text: seen.append(turns.count))
    work = Work(outbox, monkeypatch, LOOKS_PER_ROW * MANY)

    if writable:
        await turns.during(outbox.deliver({"email": channel}))
    else:
        with locked(db), pytest.raises(sqlite3.OperationalError, match="locked"):
            await turns.during(outbox.deliver({"email": channel}))

    assert channel.sent == [f"[critical] old{number:05}" for number in range(MANY)]
    assert all(later > earlier for earlier, later in zip(seen, seen[1:], strict=False))
    assert work.looks >= MANY  # the counting sees the work


async def test_the_loop_runs_between_the_records_of_an_earlier_delivery(
    db, clock, outbox, monkeypatch
):
    count = 500
    fill_table(db, clock, backlog(count))
    with locked(db), pytest.raises(sqlite3.OperationalError):
        await outbox.deliver({"email": Channel()})
    turns, seen, record = Turns(), [], outbox._record

    def recorded(*args, **kwargs):
        seen.append(turns.count)
        return record(*args, **kwargs)

    monkeypatch.setattr(outbox, "_record", recorded)
    await turns.during(outbox.deliver({}))

    assert len(seen) == count
    assert all(later > earlier for earlier, later in zip(seen, seen[1:], strict=False))
    assert not outbox.waiting


async def test_outcomes_stored_meanwhile_by_the_tick_are_recorded_once(db, clock, outbox):
    count = 20
    fill_table(db, clock, backlog(count))
    with locked(db), pytest.raises(sqlite3.OperationalError):
        await outbox.deliver({"email": Channel("accepted")})

    async def tick():
        with db.transaction():
            written = outbox.write_late()
        outbox.stored(written)

    await asyncio.gather(outbox.deliver({}), tick())

    assert not outbox.waiting
    for number in range(count):
        assert outbox.results(f"old{number:05}", "email") == ("accepted",)


# --- the turns ------------------------------------------------------------------------------------


def by_the_rules(rows, sends):
    """The order of ``sends`` sends, choosing anew from all ``rows`` each time."""
    left = sorted(rows, key=lambda row: (-row[3], row[0], row[1]))  # oldest first
    turn, count, order = {}, {}, []
    for number in range(1, sends + 1):
        channel = min((row[1] for row in left), key=lambda name: turn.get(name, 0))
        waiting = [row for row in left if row[1] == channel]
        chosen = min(waiting, key=lambda row: row[2])
        if count.get(channel, 0) % OVERDUE_TURN == OVERDUE_TURN - 1:
            longest = max(waiting, key=lambda row: row[4])
            chosen = longest if longest[4] > CAP else chosen
        left.remove(chosen)
        turn[channel], count[channel] = number, count.get(channel, 0) + 1
        order.append((channel, chosen[0]))
    return order


@pytest.mark.parametrize("seed", range(5))
async def test_the_order_is_the_one_of_choosing_anew_after_every_send(db, clock, outbox, seed):
    pick = random.Random(seed)
    rows = [
        (
            f"e{number}",
            pick.choice(["email", "email", "telegram", "sms"]),
            pick.randrange(4),
            pick.randrange(3000, 3050),  # many of the same age
            pick.choice([0.0, 5.0, CAP, CAP + 1, CAP + pick.randrange(900)]),
        )
        for number in range(300)
    ]
    fill_table(db, clock, rows)
    order = []

    def channel(name):
        return Channel(on_send=lambda text: order.append((name, text.removeprefix("[critical] "))))

    await outbox.deliver({name: channel(name) for name in ("email", "telegram", "sms")})

    assert order == by_the_rules(rows, len(rows))


# --- what changes during a delivery ---------------------------------------------------------------


def at_send(number, act):
    """A channel that does ``act`` during its send ``number``."""
    channel = Channel("accepted")

    def on_send(_text):
        if len(channel.sent) == number:
            act()

    channel.on_send = on_send
    return channel


async def test_a_new_alert_takes_the_next_turn_of_its_channel(db, clock, outbox):
    fill_table(db, clock, [(e, c, 1, age, late) for e, c, _, age, late in backlog(300)])
    channel = at_send(5, lambda: outbox.queue_alert("new", "email", "critical", "new"))

    await outbox.deliver({"email": channel})

    assert channel.sent[5] == "[critical] new"
    assert len(channel.sent) == len(set(channel.sent)) == 301


async def test_a_new_alert_on_another_channel_goes_out_after_the_send_under_way(db, clock, outbox):
    fill_table(db, clock, backlog(300))
    telegram, seen = Channel("accepted"), []
    email = at_send(5, lambda: outbox.queue_alert("new", "telegram", "critical", "new"))
    telegram.on_send = lambda text: seen.append(len(email.sent))

    await outbox.deliver({"email": email, "telegram": telegram})

    assert (telegram.sent, seen) == (["[critical] new"], [5])


async def test_a_new_report_takes_the_next_turn_of_its_channel_too(db, clock, outbox):
    fill_table(db, clock, [(e, c, 1, age, late) for e, c, _, age, late in backlog(50)])
    channel = at_send(5, lambda: outbox.queue_notification("report", "email", "the report"))

    await outbox.deliver({"email": channel})

    assert channel.sent[5] == "the report"


async def test_a_new_alert_that_cannot_be_stored_takes_its_turn_too(db, clock, outbox):
    fill_table(db, clock, [(e, c, 1, age, late) for e, c, _, age, late in backlog(50)])
    channel = at_send(5, lambda: outbox.queue_alert("new", "email", "critical", "new"))

    with locked(db), pytest.raises(sqlite3.OperationalError):
        await outbox.deliver({"email": channel})

    assert channel.sent[5] == "[critical] new"


async def test_a_worse_message_replaces_the_milder_one_that_is_still_to_be_sent(outbox, clock):
    for number in range(20):
        outbox.queue_alert(f"e{number}", "email", "warning", f"m{number}")
        clock.advance(1)
    channel = at_send(5, lambda: outbox.queue_alert("e10", "email", "critical", "m10"))

    await outbox.deliver({"email": channel})

    assert "[critical] m10" in channel.sent and "[warning] m10" not in channel.sent
    assert len(channel.sent) == 20


async def test_a_milder_alert_goes_out_once_it_is_stored_meanwhile(db, clock, outbox):
    fill_table(db, clock, backlog(20))
    with locked(db):
        outbox.queue_alert("mild", "email", "warning", "mild")

    def tick():
        with db.transaction():
            written = outbox.write_late()
        outbox.stored(written)

    channel = at_send(5, tick)
    await outbox.deliver({"email": channel})

    assert channel.sent.count("[warning] mild") == 1


async def test_an_alert_that_is_dropped_meanwhile_is_not_sent(db, clock, outbox):
    fill_table(db, clock, backlog(20))
    with locked(db):
        outbox.queue_alert("closed", "email", "critical", "closed")
        channel = at_send(5, lambda: outbox.forget({"closed"}))
        with pytest.raises(sqlite3.OperationalError):
            await outbox.deliver({"email": channel})

    assert len(channel.sent) == 20 and "[critical] closed" not in channel.sent


@pytest.mark.parametrize("step", [60.0, -30 * 86400.0])
async def test_what_the_clock_makes_due_during_a_delivery_is_sent_in_it(db, clock, outbox, step):
    fill_table(db, clock, [*backlog(20), ("later", "email", 1, 100.0, -20.0)])
    channel = at_send(5, lambda: clock.jump(step))

    await outbox.deliver({"email": channel})

    assert "[critical] later" in channel.sent


async def test_a_stop_in_the_middle_loses_and_repeats_nothing(db, clock, outbox):
    count = 200
    fill_table(db, clock, backlog(count))
    channel = at_send(50, lambda: job.cancel())
    job = asyncio.create_task(outbox.deliver({"email": channel}))
    with pytest.raises(asyncio.CancelledError):
        await job
    assert len(channel.sent) == 50

    restarted = Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)
    assert await restarted.deliver({"email": channel}) == count - 50

    assert channel.sent == [f"[critical] old{number:05}" for number in range(count)]
