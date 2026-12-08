"""A treatment factor applied as hours a day (a photoperiod) is counted on the run sheet."""

from photoperiod_support import LONG, SHORT, photoperiod_catalog, photoperiod_protocol

from growbridge.archive.models import Channel, ChannelPlan, Ownership, TimedAction
from growbridge.planning.daily_hours import TOLERANCE_MINUTES, minutes_on
from growbridge.planning.requirements import requirements
from growbridge.planning.treatment import check_treatment
from growbridge.sim.fixtures import make_run_sheet


def actions(*pairs):
    return tuple(
        TimedAction(id=f"light-{n}", channel=Channel.LIGHT, at=at, level=level)
        for n, (at, level) in enumerate(pairs)
    )


def hours(*pairs, **overrides):
    return make_run_sheet(timed_actions=actions(*pairs), **overrides)


def test_minutes_on_counts_the_minutes_the_light_is_on():
    assert minutes_on(actions(("06:00", 80), ("15:00", 0))) == 540


def test_a_schedule_across_midnight_counts_the_night():
    assert minutes_on(actions(("20:00", 80), ("08:00", 0))) == 720


def test_a_single_action_holds_all_day():
    assert minutes_on(actions(("06:00", 80))) == 1440
    assert minutes_on(actions(("06:00", 0))) == 0


def test_no_actions_are_never_on():
    assert minutes_on(()) == 0


def test_a_photoperiod_treatment_needs_its_hours_on_the_sheet():
    sheet, protocol, catalog = (
        hours(("06:00", 80), ("15:00", 0)),
        photoperiod_protocol(),
        photoperiod_catalog(),
    )
    assert check_treatment(sheet, protocol, 1, catalog) == ()
    (finding,) = check_treatment(sheet, protocol, 2, catalog)
    assert finding.code == "treatment_not_applied" and finding.blocking
    wanted = {
        "kind": "daily_hours",
        "channel": "light",
        "level": None,
        "other": None,
        "hours": 9.0,
        "wanted": 18.0,
    }
    assert wanted in finding.params["problems"]
    assert "light is on 9 h a day, not 18 h" in finding.message


def test_five_minutes_off_is_within_tolerance():
    protocol, catalog = photoperiod_protocol(), photoperiod_catalog()
    assert TOLERANCE_MINUTES == 5
    assert check_treatment(hours(("06:00", 80), ("15:05", 0)), protocol, 1, catalog) == ()
    assert check_treatment(hours(("06:00", 80), ("15:06", 0)), protocol, 1, catalog) != ()


def test_without_the_catalog_a_photoperiod_is_not_checked():
    sheet = hours(("06:00", 80), ("15:00", 0))
    assert check_treatment(sheet, photoperiod_protocol(), 2) == ()


def test_a_photoperiod_on_a_device_owned_light_is_not_applied():
    plans = (ChannelPlan(channel=Channel.LIGHT, ownership=Ownership.DEVICE, retained_level=80),)
    sheet = make_run_sheet(channels=plans, timed_actions=())
    (finding,) = check_treatment(sheet, photoperiod_protocol(), 1, photoperiod_catalog())
    kinds = [p["kind"] for p in finding.params["problems"]]
    assert kinds == ["not_host"]  # the level and the hours both name the light: one problem


def test_requirements_follow_the_factor_order_and_the_catalog():
    catalog = photoperiod_catalog()
    got = requirements(SHORT, catalog)
    assert [(r.factor, r.channel, r.measure, r.value) for r in got] == [
        ("light", Channel.LIGHT, "level", 80),
        ("photoperiod", Channel.LIGHT, "daily_hours", 9),
    ]
    assert [r.measure for r in requirements(LONG, None)] == ["level"]


# --- what the device recorded ------------------------------------------------------------------

from datetime import date, datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from growbridge.planning.daily_hours import hours_by_day  # noqa: E402
from growbridge.planning.treatment import delivered_hours, unread_hours  # noqa: E402

HEL = "Europe/Helsinki"
STEP = 600  # a sample every ten minutes


def epoch(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(HEL)).timestamp()


def light_points(start, end, on=("06:00", "15:00"), skip=None, extra=None):
    """(time, level) every ten minutes from ``start`` to ``end`` (Helsinki); the light is 80
    between ``on`` hours of each day (``extra`` maps a date to other on-hours)."""
    points = []
    t = epoch(start)
    while t < epoch(end):
        local = datetime.fromtimestamp(t, ZoneInfo(HEL))
        lo, hi = (extra or {}).get(local.date(), on)
        clock = local.strftime("%H:%M")
        if not (skip and skip[0] <= t < skip[1]):
            points.append((t, 80 if lo <= clock < hi else 0))
        t += STEP
    return points


def timed(points):
    return [(t, {"light": {"level": level}, "outlet": {}}) for t, level in points]


def test_recorded_hours_count_complete_days_only():
    points = light_points("2026-12-08T23:50", "2026-12-11T12:00")

    assert hours_by_day(points, HEL) == {date(2026, 12, 9): 9.0, date(2026, 12, 10): 9.0}


def test_a_day_with_a_long_gap_is_not_counted():
    skip = (epoch("2026-12-10T10:00"), epoch("2026-12-10T10:16"))
    points = light_points("2026-12-08T23:50", "2026-12-11T12:00", skip=skip)

    assert hours_by_day(points, HEL) == {date(2026, 12, 9): 9.0}


def test_a_dst_day_is_23_hours_long_and_still_counts():
    points = light_points("2026-03-28T23:50", "2026-03-30T00:10")

    assert hours_by_day(points, HEL) == {date(2026, 3, 29): 9.0}


def test_unrecorded_levels_leave_their_day_incomplete():
    points = [
        (t, None if t == epoch("2026-12-09T12:00") else v)
        for t, v in light_points("2026-12-08T23:50", "2026-12-10T00:10")
    ]

    assert hours_by_day(points, HEL) == {}


def test_delivered_hours_report_days_off_by_more_than_15_minutes():
    extra = {date(2026, 12, 9): ("06:00", "15:10"), date(2026, 12, 10): ("06:00", "15:30")}
    samples = timed(light_points("2026-12-08T23:50", "2026-12-11T00:10", extra=extra))

    (problem,) = delivered_hours(samples, SHORT, photoperiod_catalog(), None, HEL)

    assert problem == {
        "channel": "light",
        "kind": "daily_hours",
        "hours": 9.0,
        "days": [{"date": "2026-12-10", "hours": 9.5}],
    }


def test_no_complete_day_leaves_the_channel_unread():
    samples = timed(light_points("2026-12-09T06:00", "2026-12-09T12:00"))

    assert unread_hours(samples, SHORT, photoperiod_catalog(), None, HEL) == ["light"]
    assert delivered_hours(samples, SHORT, photoperiod_catalog(), None, HEL) == []


def test_a_complete_day_leaves_nothing_unread():
    samples = timed(light_points("2026-12-08T23:50", "2026-12-10T00:10"))

    assert unread_hours(samples, SHORT, photoperiod_catalog(), None, HEL) == []


def test_without_a_daily_hours_factor_nothing_is_added():
    samples = timed(light_points("2026-12-08T23:50", "2026-12-10T00:10"))
    plain = SHORT.model_copy(update={"factors": {"light": 80}})

    assert delivered_hours(samples, plain, photoperiod_catalog(), None, HEL) == []
    assert unread_hours(samples, plain, photoperiod_catalog(), None, HEL) == []
