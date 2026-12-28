"""Alerts and notifications while the alert database takes no write, for whatever reason: a critical
one is sent from memory once, everything is stored once afterwards, and nothing is sent again."""

import sqlite3

import pytest
from full_disk_support import CONSTRAINT, FULL, IOERR, WRITES, Faulty, break_file

from growbridge.archive.db import cannot_write
from growbridge.observer import late_alerts
from growbridge.observer.alerts import AlertBook
from growbridge.observer.late_alerts import REST_SECONDS, WriteGate
from growbridge.observer.outbox import GIVE_UP_SECONDS, Outbox
from growbridge.ports import Actor
from growbridge.runtime_locks import LockedAlerts

ALICE = Actor(kind="operator", id="alice")
MENDABLE = ("full", "readonly", "io", "locked")
BASE, CAP = 30.0, 1800.0
MINUTE, HOUR = 60.0, 3600.0


class FakeChannel:
    """Answers with ``outcomes`` in turn, then with the last one for ever."""

    def __init__(self, clock, *outcomes):
        self.clock, self.outcomes = clock, list(outcomes) or ["accepted"]
        self.sent, self.times = [], []
        self.on_send = lambda: None

    async def send(self, text):
        self.sent.append(text)
        self.times.append(self.clock.monotonic())
        self.on_send()
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


class Chats:
    """Two chats: the second accepts from its third message on."""

    def __init__(self, clock):
        self.clock, self.got, self.refused = clock, [], 0

    async def send(self, text):
        raise AssertionError("a channel that can leave out chats is asked to")

    async def send_missing(self, text, reached):
        for chat in {0, 1} - reached:
            self.got.append((self.clock.monotonic(), chat, text))
            if chat == 0 or self.refused == 2:
                reached.add(chat)
            else:
                self.refused += 1
        return "accepted" if reached == {0, 1} else "unknown"


class Rig:
    """The alert book and the outbox as the runtime has them."""

    def __init__(self, db, clock, channels):
        self.db, self.clock, self.channels = db, clock, channels
        self.gate = WriteGate(db, clock, REST_SECONDS)
        self.book = AlertBook(db, clock, "ac5", self.gate)
        self.outbox = Outbox(db, clock, BASE, CAP, gate=self.gate)
        self.locked = LockedAlerts(self.book, self.outbox, clock)
        db.never_wait(clock.monotonic)

    def announce(self, alert):
        for channel in self.channels:
            self.outbox.queue_alert(alert.event_id, channel, alert.severity, alert.message)

    def raise_(self, key="k", severity="critical", message="m", kind="demo"):
        alert = self.book.raise_alert(kind, key, severity, message)
        self.announce(alert)
        return alert

    async def tick(self, seconds=1.0):
        """What a tick of the runtime does with alerts, in its order."""
        self.clock.advance(seconds)
        for alert in self.book.open():
            self.announce(alert)
        try:
            await self.outbox.deliver(self.channels)
        except sqlite3.Error as error:
            assert cannot_write(error) is not None
        self.locked.step()

    def rows(self, table):
        return [dict(row) for row in self.db.query(f"SELECT * FROM {table} ORDER BY rowid")]


@pytest.fixture
def email(clock):
    return FakeChannel(clock)


@pytest.fixture
def rig(db, clock, email):
    return Rig(db, clock, {"email": email})


@pytest.fixture
def broken(rig):
    """``broken(how)`` stops every write; returns what ends that."""
    held = []

    def start(how):
        if how != "locked":
            return break_file(rig.db, how)
        blocker = sqlite3.connect(rig.db.path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        held.append(blocker)
        return blocker.close

    yield start
    for blocker in held:
        blocker.close()


# --- shown and sent at once, stored once ----------------------------------------------------------


@pytest.mark.parametrize("how", (*MENDABLE, "damaged"))
async def test_a_critical_alert_shows_and_is_sent_once_a_milder_one_waits(rig, broken, email, how):
    broken(how)
    bad = rig.raise_("bad", "critical", "the pump")
    mild = rig.raise_("mild", "warning", "the filter")

    assert {a.event_id for a in rig.book.open()} == {bad.event_id, mild.event_id}
    for _ in range(50):
        await rig.tick()

    assert email.sent == ["[critical] the pump"]
    assert {a.event_id for a in rig.book.open()} == {bad.event_id, mild.event_id}


@pytest.mark.parametrize("how", MENDABLE)
async def test_everything_is_stored_once_with_the_times_it_happened(rig, broken, email, how):
    mend = broken(how)
    rig.clock.advance(1)
    bad = rig.raise_("bad", "critical", "the pump")
    mild = rig.raise_("mild", "warning", "the filter")
    raised = rig.clock.now()
    await rig.tick()
    sent = rig.clock.now()
    assert rig.book.resolve("demo", "bad")
    mend()
    for _ in range(20):
        await rig.tick()

    alerts = rig.rows("observer_alerts")
    assert [(a["event_id"], a["first_at"], a["count"]) for a in alerts] == [
        (bad.event_id, raised, 1),
        (mild.event_id, raised, 1),
    ]
    assert (alerts[0]["resolved_at"], alerts[1]["resolved_at"]) == (sent, None)
    notices = rig.rows("observer_outbox")
    assert [(n["event_id"], n["status"], n["created_at"]) for n in notices] == [
        (bad.event_id, "accepted", raised),
        (mild.event_id, "accepted", raised),
    ]
    deliveries = rig.rows("observer_deliveries")
    assert [d["event_id"] for d in deliveries] == [bad.event_id, mild.event_id]
    assert deliveries[0]["at"] == sent
    assert email.sent == ["[critical] the pump", "[warning] the filter"]
    assert rig.locked.age() == 0.0


async def test_a_closed_critical_alert_is_still_sent(rig, broken, email):
    broken("full")
    rig.raise_()
    rig.book.resolve("demo", "k")
    await rig.tick()
    assert email.sent == ["[critical] m"]


async def test_a_worse_message_takes_the_place_of_a_stored_one(rig, broken, email):
    alert = rig.raise_(severity="warning", message="warm")
    mend = broken("full")
    rig.raise_(severity="critical", message="hot")
    rig.raise_(severity="warning", message="warm again")

    for _ in range(3):
        await rig.tick()
    assert email.sent == ["[critical] hot"]
    mend()
    for _ in range(20):
        await rig.tick()

    assert email.sent == ["[critical] hot"]
    assert rig.outbox.results(alert.event_id, "email") == ("accepted",)


# --- what was read before ------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["damaged", "unreadable"])
async def test_a_file_that_cannot_be_read_hides_nothing_and_repeats_nothing(
    rig, broken, email, how
):
    old, gone = rig.raise_("old"), rig.raise_("gone")
    rig.clock.advance(1)  # so it is sent last
    waiting = rig.raise_("waiting", "warning", "stored but not sent")
    email.outcomes = ["accepted", "accepted", "failed", "accepted"]
    await rig.tick()
    rig.book.resolve("demo", "gone")
    if how == "damaged":
        broken(how)
    else:
        Faulty(rig.db, IOERR, lambda _sql, _params: True)
    new = rig.raise_("new")

    assert {a.key for a in rig.book.open()} == {"old", "waiting", "new"}
    assert rig.book.get(old.event_id) == old
    assert rig.book.resolve("demo", "gone") is False
    for _ in range(100):
        await rig.tick()
    assert rig.book.resolve("demo", "old") is True
    assert {a.event_id for a in rig.book.open()} == {waiting.event_id, new.event_id}

    assert email.sent.count("[critical] m") == 3  # old, gone and new, each once
    assert email.sent.count("[warning] stored but not sent") == 2  # queued before: tried again
    assert gone.event_id not in {a.event_id for a in rig.book.open()}


async def test_a_damaged_file_is_not_written_again(rig, broken, email):
    broken("damaged")
    rig.raise_("first")
    assert rig.db.damaged is not None
    watch = Faulty(rig.db, FULL, lambda sql, _params: sql.startswith((*WRITES, "BEGIN")))

    rig.raise_("second")
    for _ in range(30):
        await rig.tick()
    with pytest.raises(sqlite3.DatabaseError):
        rig.book.mark_read(rig.book.open()[0].event_id, ALICE)

    assert watch.failed == []
    assert len(email.sent) == 2
    assert rig.locked.age() > 0


async def test_a_failed_read_is_logged_once_for_each_cause(rig, caplog):
    rig.raise_()
    fault = Faulty(rig.db, IOERR, lambda sql, _params: sql.startswith("SELECT"))
    for _ in range(5):
        await rig.tick()
    fault.stop()
    break_file(rig.db, "damaged")
    for _ in range(5):
        await rig.tick()

    lines = [m for m in caplog.messages if m.startswith("alerts cannot be read")]
    assert [("(io)" in line, "(damaged)" in line) for line in lines] == [
        (True, False),
        (False, True),
    ]


# --- retries --------------------------------------------------------------------------------------


async def test_retries_from_memory_keep_the_usual_times_and_recipients(tmp_path, clock, broken):
    """One story without a fault, one with it throughout, one where it ends in between."""
    from growbridge.archive.db import Database

    seen = []
    for ends_after in (None, 10 * HOUR, 20 * MINUTE):
        db = Database(tmp_path / f"{ends_after}.db")
        mail = FakeChannel(clock, "failed", "unknown", "failed", "failed", "unknown", "accepted")
        chats = Chats(clock)
        rig = Rig(db, clock, {"email": mail, "telegram": chats})
        start = clock.monotonic()
        fault = None if ends_after is None else Faulty(db, FULL)
        rig.raise_()
        while clock.monotonic() - start < 4 * HOUR:
            await rig.tick(10.0)
            if fault is not None and clock.monotonic() - start >= ends_after:
                fault.stop()
                fault = None
        seen.append(([at - start for at in mail.times], [(t - start, c) for t, c, _ in chats.got]))
        db.close()

    assert len(seen[0][0]) == 6 and [c for _, c in seen[0][1]] == [0, 1, 1, 1]
    assert seen[1] == seen[0]
    assert seen[2] == seen[0]


async def test_after_seven_days_it_is_given_up_from_memory(rig, broken, email, caplog):
    email.outcomes = ["failed"]
    mend = broken("full")
    alert = rig.raise_(message="secret")
    while rig.clock.monotonic() < 1000 + GIVE_UP_SECONDS + HOUR:
        await rig.tick(600.0)
    sends = len(email.sent)
    for _ in range(10):
        await rig.tick(600.0)
    assert len(email.sent) == sends > 300
    assert len([m for m in caplog.messages if "is given up" in m]) == 1
    assert rig.outbox.oldest_undelivered() is None
    mend()
    await rig.tick(600.0)

    assert rig.outbox.status(alert.event_id, "email") == "given_up"
    assert len(email.sent) == sends and "secret" not in caplog.text


async def test_a_database_that_recovers_during_the_send_gets_one_record(rig, broken, email):
    mend = broken("full")
    alert = rig.raise_()

    def recovers():
        mend()
        rig.clock.advance(REST_SECONDS)
        rig.locked.step()

    email.on_send = recovers
    for _ in range(20):
        await rig.tick()

    assert email.sent == ["[critical] m"]
    assert rig.outbox.results(alert.event_id, "email") == ("accepted",)
    assert rig.outbox.status(alert.event_id, "email") == "accepted"


# --- storing what waited --------------------------------------------------------------------------


@pytest.mark.parametrize("code", [FULL, CONSTRAINT])
@pytest.mark.parametrize(
    "where",
    [
        "INSERT INTO observer_alerts",
        "INSERT INTO observer_outbox",
        "INSERT INTO observer_deliveries",
        "COMMIT",
    ],
)
async def test_a_failure_anywhere_while_storing_loses_and_repeats_nothing(
    rig, broken, email, where, code
):
    mend = broken("full")
    alerts = [rig.raise_("a", message="one"), rig.raise_("b", message="two")]
    await rig.tick()
    mend()
    rig.clock.advance(REST_SECONDS)
    fault = Faulty(rig.db, code, lambda sql, _params: sql.startswith(where))
    try:
        rig.locked.step()
    except sqlite3.Error as error:
        assert cannot_write(error) is None
    assert fault.failed
    fault.stop()
    assert {a.event_id for a in rig.book.open()} == {a.event_id for a in alerts}
    assert rig.locked.age() > 0

    for _ in range(20):
        await rig.tick()

    assert [row["event_id"] for row in rig.rows("observer_alerts")] == [a.event_id for a in alerts]
    assert [row["status"] for row in rig.rows("observer_outbox")] == ["accepted"] * 2
    assert len(rig.rows("observer_deliveries")) == 2
    assert sorted(email.sent) == ["[critical] one", "[critical] two"]
    assert rig.locked.age() == 0.0


async def test_a_mistake_of_the_program_refuses_that_alert_alone(rig):
    fault = Faulty(rig.db, CONSTRAINT)
    with pytest.raises(sqlite3.IntegrityError):
        rig.book.raise_alert("demo", "k", "critical", "m")
    fault.stop()

    assert rig.book.open() == () and rig.book.late == {}
    assert rig.locked.age() == 0.0


async def test_an_older_alert_that_is_refused_does_not_take_the_new_one_with_it(rig, broken, email):
    mend = broken("full")
    old = rig.raise_("old", message="one")
    mend()
    rig.clock.advance(REST_SECONDS)
    insert = "INSERT INTO observer_alerts"
    fault = Faulty(
        rig.db, CONSTRAINT, lambda sql, params: sql.startswith(insert) and old.event_id in params
    )

    new = rig.raise_("new", message="two")

    assert fault.failed
    assert {a.event_id for a in rig.book.open()} == {old.event_id, new.event_id}
    await rig.outbox.deliver(rig.channels)
    assert sorted(email.sent) == ["[critical] one", "[critical] two"]
    with pytest.raises(sqlite3.IntegrityError):
        rig.locked.step()
    fault.stop()
    rig.locked.step()
    assert len(rig.rows("observer_alerts")) == 2


async def test_a_mistake_while_giving_up_is_raised_after_a_full_disk(db, clock):
    outbox = Outbox(db, clock, BASE, CAP)
    channels = {"email": FakeChannel(clock)}
    outbox.queue_alert("old", "elsewhere", "critical", "m")
    clock.advance(GIVE_UP_SECONDS)
    outbox.queue_alert("new", "email", "critical", "m")
    Faulty(db, FULL, lambda sql, _params: sql.startswith("INSERT INTO observer_deliveries"))
    Faulty(db, CONSTRAINT, lambda sql, _params: "SET status = 'given_up'" in sql)

    for _ in range(2):  # at the second, the outcome of the first is tried before the giving up
        with pytest.raises(sqlite3.IntegrityError):
            await outbox.deliver(channels)

    assert channels["email"].sent == ["[critical] m"]


# --- how often a write is tried -------------------------------------------------------------------


async def test_a_full_disk_is_tried_every_ten_seconds_at_most(rig):
    fault = Faulty(rig.db, FULL)
    for number in range(9):
        rig.raise_(str(number))
        await rig.tick()
    assert len(fault.failed) == 1
    await rig.tick()
    assert len(fault.failed) == 2


async def test_a_lock_is_tried_every_time(rig, broken):
    mend = broken("locked")
    rig.raise_("a")
    mend()
    rig.raise_("b")
    assert [row["key"] for row in rig.rows("observer_alerts")] == ["a", "b"]


# --- the limit ------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["full", "locked"])
async def test_beyond_the_limit_the_least_important_closed_alert_goes(
    rig, broken, email, caplog, how, monkeypatch
):
    monkeypatch.setattr(late_alerts, "KEPT_CLOSED", 3)
    stored = rig.raise_("stored")
    mend = broken(how)

    def closed(key, severity):
        rig.clock.advance(1)
        rig.raise_(key, severity, key)
        rig.book.resolve("demo", key)

    rig.book.resolve("demo", "stored")
    still_open = rig.raise_("open", "warning")
    closed("sent", "critical")
    await rig.tick()  # the critical ones so far are sent
    email.outcomes = ["failed"]
    closed("urgent", "critical")
    closed("mild", "warning")
    rig.locked.step()
    assert "dropped" not in caplog.text
    closed("late", "warning")
    rig.locked.step()
    closed("later", "critical")
    rig.locked.step()

    kept = {alert.key for alert in rig.book.late.values()}
    assert kept == {"stored", "open", "urgent", "late", "later"}  # first "sent", then "mild"
    assert len([m for m in caplog.messages if "dropped" in m and "1 " in m]) == 2
    assert still_open in rig.book.open()
    mend()
    for _ in range(12):
        await rig.tick()
    keys = [row["key"] for row in rig.rows("observer_alerts")]
    assert sorted(keys) == ["late", "later", "open", "stored", "urgent"]
    assert rig.book.get(stored.event_id).resolved_at is not None
    assert "[warning] mild" not in email.sent
    assert len(rig.rows("observer_outbox")) == 5
