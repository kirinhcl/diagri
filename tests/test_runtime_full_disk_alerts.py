"""The real runtime while the alert database cannot be written: people see the alerts, each channel
gets a critical one once, and the pump and the tick do not notice."""

import sqlite3
import sys
from collections import Counter
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import RecordingChannel, World, local
from full_disk_support import FULL, HOW, Faulty, break_db, break_file, sqlite_error

from growbridge.archive.db import Database
from growbridge.config import Settings
from growbridge.sim.clock import FakeClock

CHANNELS = ("email", "telegram")


class Heartbeat:
    def __init__(self):
        self.signals = []

    async def ping(self):
        self.signals.append("ping")
        return True

    async def fail(self):
        self.signals.append("fail")
        return True


@pytest.fixture
def beats():
    return Heartbeat(), Heartbeat()  # the host's and the run's


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        auto_research=True,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world, beats):
    instance = await world.boot(
        channels={name: RecordingChannel() for name in CHANNELS}, heartbeats=beats
    )
    await world.beat(instance)
    await instance.backups.task
    for _ in range(3):
        await world.beat(instance)
    assert instance.last_health.ok and instance.failing == set()
    for channel in instance.channels.values():
        channel.sent.clear()
    return instance


def pump_on(world):
    world.sim.external_change("outlet", "O4", mOnOff=1)


def pump_is_on(world) -> bool:
    return world.sim.config["outlet"]["O4"]["mOnOff"] == 1


def opened(runtime) -> dict[str, list]:
    found = {}
    for alert in runtime.book.open():
        found.setdefault(alert.kind, []).append(alert)
    return found


def rows(runtime, table) -> list[dict]:
    return [dict(row) for row in runtime.book.db.query(f"SELECT * FROM {table}")]


# --- the alerts are seen and sent -----------------------------------------------------------------


@pytest.mark.parametrize("how", HOW)
async def test_with_every_database_broken_people_are_told_once(world, runtime, how):
    for db in runtime.databases:
        break_db(db, how) if db is runtime.control.db else break_file(db, how)
    pump_on(world)

    await world.beat(runtime)

    assert not pump_is_on(world)
    # with a damaged ledger the watchdog's step ends in an error, which the alert tick_step tells
    told = "tick_step" if how == "damaged" else "pump_unexpected"
    assert opened(runtime)[told][0].severity == "critical"
    runtime.alert("demo", "mild", "only a warning", "warning")
    for _ in range(40):
        await world.beat(runtime)
    [alert] = opened(runtime)["ledger_unwritable"]
    assert alert.params == {"cause": how}
    assert "outbox" not in runtime.failing
    critical = [a for a in runtime.book.open() if a.severity == "critical"]
    for channel in runtime.channels.values():
        sent = Counter(channel.sent)
        assert set(sent.values()) == {1}
        assert all(text.startswith("[critical] ") for text in sent)
        assert {f"[critical] {a.message}" for a in critical if a.count == 1} <= set(sent)
        assert how == "damaged" or any("pump was on" in text for text in sent)
        assert f"[critical] {alert.message}" in sent


@pytest.mark.parametrize("how", ["full", "readonly", "io"])
async def test_what_waited_is_stored_once_and_not_sent_again(world, runtime, how):
    mend = break_file(runtime.book.db, how)
    runtime.alert("demo", "bad", "bad")
    runtime.alert("demo", "mild", "mild", "warning")
    raised = world.clock.now()
    for _ in range(5):
        await world.beat(runtime)
    assert [c.sent for c in runtime.channels.values()] == [["[critical] bad"]] * 2
    mend()
    for _ in range(15):
        await world.beat(runtime)

    for channel in runtime.channels.values():
        assert channel.sent == ["[critical] bad", "[warning] mild"]
    stored = [a for a in rows(runtime, "observer_alerts") if a["kind"] == "demo"]
    assert [(a["key"], a["first_at"], a["count"]) for a in stored] == [
        ("bad", raised, 1),
        ("mild", raised, 1),
    ]
    ids = {a["event_id"] for a in stored}
    notices = [n for n in rows(runtime, "observer_outbox") if n["event_id"] in ids]
    assert [n["status"] for n in notices] == ["accepted"] * 4
    sends = [d for d in rows(runtime, "observer_deliveries") if d["event_id"] in ids]
    assert len(sends) == 4
    assert runtime.failing == set() and runtime.last_health.values["alert_write"] == 0.0


async def test_a_damaged_alert_database_stops_no_step(world, runtime, beats):
    runtime.alert("demo", "before", "told before")
    for _ in range(2):
        await world.beat(runtime)
    break_file(runtime.book.db, "damaged")
    runtime.alert("demo", "after", "told after")
    pump_on(world)
    signals = len(beats[0].signals)

    for _ in range(130):
        await world.beat(runtime)

    assert not pump_is_on(world)
    assert runtime.failing <= {"backup"}  # a damaged file cannot be copied
    assert {"before", "after"} <= {alert.key for alert in runtime.book.open()}
    for channel in runtime.channels.values():
        assert channel.sent.count("[critical] told before") == 1
        assert channel.sent.count("[critical] told after") == 1
    assert len(beats[0].signals) >= signals + 2
    assert runtime.last_health.failures == ("offsite_backup",)  # its time is in the damaged file
    assert beats[1].signals[-1] == "fail"


async def test_no_channel_queues_nothing(world):
    runtime = await world.boot(channels={})
    Faulty(runtime.book.db, FULL)
    runtime.alert("demo", "k", "m")
    await world.beat(runtime)
    assert not runtime.outbox.waiting and "demo" in opened(runtime)


# --- the run health -------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["full", "locked"])
async def test_control_records_that_cannot_be_written_for_a_minute_fail_the_run_health(
    world, runtime, beats, how
):
    if how == "locked":
        blocker = sqlite3.connect(runtime.control.db.path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        mend = blocker.close
    else:
        mend = break_file(runtime.control.db, how)
    pump_on(world)
    await world.beat(runtime)  # the pump-off could not be recorded
    await world.beat(runtime)
    waited = runtime.last_health.values["control_write"]
    assert waited is not None and waited <= 1.0
    await world.beat(runtime, 60.0 - waited)
    assert runtime.last_health.values["control_write"] == 60.0
    assert "control_write" not in runtime.last_health.failures

    await world.beat(runtime)

    assert "control_write" in runtime.last_health.failures
    assert beats[1].signals[-1] == "fail"
    assert "control_write" in opened(runtime)["run_health"][0].params["failures"]
    mend()
    for _ in range(2):
        await world.beat(runtime, 10.0)
    assert runtime.last_health.values["control_write"] == 0.0
    assert runtime.last_health.ok and beats[1].signals[-1] == "ping"


async def test_a_full_alert_database_fails_the_run_health_after_ten_minutes(world, runtime, beats):
    Faulty(runtime.book.db, FULL)
    runtime.alert("demo", "k", "m")
    for _ in range(10):
        await world.beat(runtime, 60.0)
    assert runtime.last_health.values["alert_write"] == 600.0 and runtime.last_health.ok

    await world.beat(runtime)

    assert runtime.last_health.failures == ("alert_write",)
    assert beats[1].signals[-1] == "fail"
    await world.beat(runtime)
    for channel in runtime.channels.values():
        assert channel.sent == ["[critical] m", "[critical] Run health failing: alert_write"]


# --- a disk that comes and goes -------------------------------------------------------------------


async def test_a_disk_that_comes_and_goes_sends_each_message_once(world, runtime):
    faults = []
    for second in range(600):
        if second % 6 == 0:
            faults = [Faulty(db, FULL) for db in (runtime.archive.db, runtime.control.db)]
            runtime.control._set_interlock("test")  # something to record
        elif second % 6 == 3:
            while faults:
                faults.pop().stop()
        await world.beat(runtime)

    unwritable = [a for a in rows(runtime, "observer_alerts") if a["kind"] == "ledger_unwritable"]
    assert len(unwritable) == 1 and unwritable[0]["count"] > 10
    for channel in runtime.channels.values():
        critical = Counter(text for text in channel.sent if text.startswith("[critical] "))
        assert len(critical) >= 2 and set(critical.values()) == {1}


async def test_another_failure_of_the_same_step_is_told_after_a_full_disk(world, runtime):
    def full_disk():
        raise sqlite_error(FULL, "database or disk is full")

    def broken_rule():
        raise RuntimeError("the interlock step failed")

    for failure in (full_disk, broken_rule, full_disk, broken_rule):
        await runtime._guarded("executor", failure)
        await world.beat(runtime)  # the real step works: the alert closes
        assert "executor" not in runtime.failing
        await world.beat(runtime, 300.0)

    steps = [a for a in rows(runtime, "observer_alerts") if a["kind"] == "tick_step"]
    texts = [
        "executor: OperationalError: database or disk is full",
        "executor: RuntimeError: the interlock step failed",
    ]
    assert [(a["message"], a["count"]) for a in steps] == [(text, 2) for text in texts]
    for channel in runtime.channels.values():
        sent = [text for text in channel.sent if "executor: " in text]
        assert sent == [f"[critical] {text}" for text in texts]


# --- a restart while it lasts ---------------------------------------------------------------------


async def test_a_restart_while_it_lasts_sends_each_message_once_more_at_most(
    world, runtime, monkeypatch
):
    break_file(runtime.book.db, "readonly")
    pump_on(world)
    for _ in range(3):
        runtime.alert("demo", "still", "still so")
        await world.beat(runtime)
    channels = runtime.channels
    await runtime.stop()
    opens = Database.__init__

    def read_only(db, path):
        opens(db, path)
        if Path(path).stem == "observer":
            db.connection.execute("PRAGMA query_only = ON")

    monkeypatch.setattr(Database, "__init__", read_only)

    for _ in range(2):
        restarted = await world.boot(channels=channels)
        for _ in range(5):
            restarted.alert("demo", "still", "still so")
            await world.beat(restarted)
        assert restarted.failing == set() and "demo" in opened(restarted)
        await restarted.stop()

    for channel in channels.values():
        sent = Counter(channel.sent)
        assert sent["[critical] still so"] == 3  # once by each of the three processes
        assert max(sent.values()) <= 3
