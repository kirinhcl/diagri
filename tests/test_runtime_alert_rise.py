"""An alert the runtime raises is queued at once for each severity it reaches, before the tick."""

import sys
from pathlib import Path

import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import RecordingChannel, World, local

from growbridge.config import Settings
from growbridge.sim.clock import FakeClock

KIND, KEY = "backup", "databases"


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        pump_cooldown_seconds=0,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


def about(channel: RecordingChannel) -> list[str]:
    """What was sent about the alert of these tests."""
    return [text for text in channel.sent if "backup is" in text]


def queued(runtime) -> list[str]:
    rows = runtime.outbox.db.query(
        "SELECT text FROM observer_outbox WHERE text LIKE '%backup is%' ORDER BY channel"
    )
    return [row["text"] for row in rows]


async def test_a_critical_that_is_over_before_the_next_tick_is_sent(world):
    channel = RecordingChannel()
    runtime = await world.boot(channels={"telegram": channel})
    runtime.alert(KIND, KEY, "backup is late", "warning")
    await world.beat(runtime)

    runtime.alert(KIND, KEY, "backup is failing", "critical")
    runtime.resolve_alert(KIND, KEY)  # the observer never sees it open as critical
    await world.beat(runtime)

    assert about(channel) == ["[warning] backup is late", "[critical] backup is failing"]


async def test_a_critical_that_falls_back_before_the_next_tick_is_sent_once(world):
    channel = RecordingChannel()
    runtime = await world.boot(channels={"telegram": channel})
    runtime.alert(KIND, KEY, "backup is late", "warning")
    await world.beat(runtime)

    for _ in range(3):
        runtime.alert(KIND, KEY, "backup is failing", "critical")
        runtime.alert(KIND, KEY, "backup is late", "warning")
        await world.beat(runtime)

    assert about(channel) == ["[warning] backup is late", "[critical] backup is failing"]


async def test_a_repeat_at_the_same_severity_writes_nothing_to_the_outbox(world):
    runtime = await world.boot(channels={"telegram": RecordingChannel()})
    runtime.alert(KIND, KEY, "backup is failing", "critical")
    alert = next(a for a in runtime.book.open() if a.kind == KIND)
    before = runtime.outbox.db.connection.total_changes

    runtime._announce(alert)

    assert runtime.outbox.db.connection.total_changes == before
    assert queued(runtime) == ["[critical] backup is failing"]


async def test_a_rise_is_queued_on_no_channel_without_a_sender(world):
    runtime = await world.boot(channels={})
    runtime.alert(KIND, KEY, "backup is late", "warning")
    runtime.alert(KIND, KEY, "backup is failing", "critical")

    assert queued(runtime) == []


async def test_a_rise_that_cannot_be_queued_does_not_raise_and_is_sent_at_the_next_tick(
    world, monkeypatch
):
    channel = RecordingChannel()
    runtime = await world.boot(channels={"telegram": channel})
    runtime.alert(KIND, KEY, "backup is late", "warning")
    await world.beat(runtime)
    attempts = []

    def broken(*args):
        attempts.append(args)
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(runtime.outbox, "queue_alert", broken)
        assert runtime._alert(KIND, KEY, "backup is failing", "critical") is True  # it is stored
    assert len(attempts) == 1
    await world.beat(runtime)

    assert about(channel) == ["[warning] backup is late", "[critical] backup is failing"]
