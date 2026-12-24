"""The light-dark watch: the light should be giving light but PPFD stays near 0
(design 2026-12-01-light-dark-alert). It informs only, and only a lit sample closes it."""

import pytest
from observer_support import DAY_START

from growbridge.archive.store import Archive
from growbridge.observer.alerts import AlertBook
from growbridge.observer.light_watch import CHECK_SECONDS, LightWatch

MIN = 60.0


class Rig:
    def __init__(self, db, clock, tmp_path, make_sample):
        self.archive = Archive(db, tmp_path / "archive", clock)
        self.book = AlertBook(db, clock)
        self.clock, self.make_sample = clock, make_sample
        self.outlet = None
        self.watch = self.new_watch()
        clock.wall = DAY_START
        self.end = 0.0

    def new_watch(self):
        return LightWatch(self.archive, self.book, lambda: self.outlet, self.clock)

    def feed(self, minutes, *, on=1, level=50, ppfd=0, o1=None):
        """One sample a minute; ``ppfd=None`` leaves PPFD out, ``o1=None`` the outlets."""
        for _ in range(int(minutes)):
            data = {"light": {"on": on, "level": level}, "sensor": {}}
            if ppfd is not None:
                data["sensor"]["ppfd"] = ppfd
            if o1 is not None:
                data["outlet"] = {"O1": {"on": o1}}
            self.archive.append_sample(self.make_sample(self.end, data))
            self.end += MIN
        self.clock.wall = DAY_START + self.end
        self.clock.mono += minutes * MIN

    async def check(self):
        self.clock.mono += CHECK_SECONDS
        return await self.watch.tick()

    def alerts(self):
        return [a for a in self.book.open() if (a.kind, a.key) == ("light_dark", "light")]


@pytest.fixture
def rig(db, clock, tmp_path, make_sample):
    return Rig(db, clock, tmp_path, make_sample)


async def test_fifteen_dark_minutes_raise_one_critical_alert(rig):
    rig.feed(16)
    await rig.check()

    [alert] = rig.alerts()
    assert (alert.severity, alert.code) == ("critical", "light_dark")
    assert alert.params == {
        "sensor": "ppfd",
        "value": 0,
        "level": 50,
        "since_at": DAY_START,
        "channel": "light",
        "outlet": None,
        "min_level": 10,
        "floor": 5.0,
        "duration_seconds": 900.0,
    }
    assert "LIGHT2" in alert.message  # the advice reaches Telegram too


async def test_fourteen_dark_minutes_raise_nothing(rig):
    rig.feed(15)  # samples at minutes 0..14
    await rig.check()

    assert rig.alerts() == []


async def test_lights_off_at_night_raise_nothing(rig):
    for _ in range(12):
        rig.feed(5, on=0)
        await rig.check()

    assert rig.alerts() == []


async def test_a_lit_sample_resolves_the_alert(rig):
    rig.feed(16)
    await rig.check()
    rig.feed(1, ppfd=272)
    await rig.check()

    assert rig.alerts() == []


async def test_a_night_of_off_samples_keeps_the_alert_open_with_its_start(rig):
    rig.feed(16)
    await rig.check()
    [opened] = rig.alerts()
    for _ in range(96):  # 8 h with the lamp off
        rig.feed(5, on=0)
        await rig.check()
    assert [a.event_id for a in rig.alerts()] == [opened.event_id]

    rig.feed(20)
    await rig.check()

    [alert] = rig.alerts()
    assert alert.event_id == opened.event_id
    assert alert.count > opened.count
    assert alert.params["since_at"] == DAY_START


async def test_a_new_watch_keeps_the_start_of_an_alert_already_open(rig):
    rig.feed(16)
    await rig.check()
    rig.feed(60, on=0)  # unchecked: a restart in the night
    rig.feed(20)
    rig.watch = rig.new_watch()

    await rig.check()

    [alert] = rig.alerts()
    assert alert.params["since_at"] == DAY_START


async def test_a_run_older_than_the_window_is_dated_from_the_lookback(rig):
    rig.feed(120)  # dark for two hours before the first check

    await rig.check()

    [alert] = rig.alerts()
    assert alert.params["since_at"] == DAY_START
    assert "for 119 min" in alert.message


async def test_a_lit_minute_between_checks_closes_the_alert(rig):
    rig.feed(16)
    await rig.check()
    [opened] = rig.alerts()
    rig.feed(1, ppfd=272)  # minute 16: the light worked
    rig.feed(4)  # dark again before the next check
    await rig.check()
    assert rig.alerts() == []

    rig.feed(12)  # dark from minute 17 to 32: a new run of 15 minutes

    await rig.check()
    [alert] = rig.alerts()
    assert alert.event_id != opened.event_id
    assert alert.params["since_at"] == DAY_START + 17 * MIN


async def test_a_lit_sample_during_a_stall_closes_the_alert(rig):
    rig.feed(16)
    await rig.check()
    rig.feed(1, ppfd=272)
    rig.feed(59)  # no check for an hour: the lit minute is outside the last 30 minutes

    await rig.check()

    [alert] = rig.alerts()
    assert alert.params["since_at"] == DAY_START + 17 * MIN


async def test_a_dark_alert_keeps_the_highest_ppfd_and_the_latest_level(rig):
    rig.feed(16)
    await rig.check()
    rig.feed(5, ppfd=3)
    await rig.check()
    rig.feed(5, level=60, ppfd=1)
    await rig.check()

    [alert] = rig.alerts()
    assert (alert.params["value"], alert.params["level"]) == (3, 60)


async def test_samples_without_ppfd_are_not_evidence(rig):
    for _ in range(12):
        rig.feed(5, ppfd=None)
        await rig.check()

    assert rig.alerts() == []


async def test_a_switched_outlet_that_is_off_is_not_dark(rig):
    rig.outlet = 1
    rig.feed(30, o1=0)
    await rig.check()
    rig.feed(30)  # the outlet does not say: unknown
    await rig.check()
    assert rig.alerts() == []

    rig.feed(16, o1=1)
    await rig.check()

    [alert] = rig.alerts()
    assert alert.params["outlet"] == 1
    assert alert.params["since_at"] == DAY_START + 60 * MIN


async def test_checks_at_most_every_five_minutes(rig):
    assert await rig.watch.tick() is True
    assert await rig.watch.tick() is False
    rig.clock.mono += CHECK_SECONDS - 1
    assert await rig.watch.tick() is False
    rig.clock.mono += 1
    assert await rig.watch.tick() is True
