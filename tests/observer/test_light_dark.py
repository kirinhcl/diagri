"""Stored samples classed as unknown, off, dark or lit, and the trailing run of dark samples
(design 2026-12-01-light-dark-alert)."""

import pytest

from growbridge.observer.light_dark import classify, dark_run, latest_evidence, light_series

MIN = 60.0
ON = {"on": 1, "level": 50}
SHOW = {
    "dark": (ON, 0),
    "lit": (ON, 272),
    "off": ({"on": 0, "level": 0}, 0),
    "unknown": (ON, None),
}


def series(*spans):
    """(kind, first minute, last minute), both included, one sample a minute."""
    rows = []
    for kind, first, last in spans:
        light, ppfd = SHOW[kind]
        for minute in range(first, last + 1):
            rows.append((minute * MIN, {"light": light, "outlet": None, "ppfd": ppfd}))
    return light_series(rows, None)


@pytest.mark.parametrize(
    ("level", "ppfd", "kind"),
    [
        (50, 0, "dark"),
        (50, 4.9, "dark"),
        (50, 5, "lit"),
        (9, 0, "off"),
        (10, 0, "dark"),
        (None, 0, "unknown"),
        (50, None, "unknown"),
        (50, float("nan"), "unknown"),
        (50, True, "unknown"),
    ],
)
def test_classify_needs_a_known_level_and_a_number(level, ppfd, kind):
    assert classify(level, ppfd) == kind


def test_fifteen_dark_minutes_make_a_run_of_fifteen():
    run = dark_run(series(("dark", 0, 15)))

    assert (run.first_at, run.last_at, run.open_start) == (0.0, 900.0, True)


def test_a_lit_sample_ends_the_run():
    assert dark_run(series(("dark", 0, 20), ("lit", 21, 21))) is None

    run = dark_run(series(("dark", 0, 10), ("lit", 11, 11), ("dark", 12, 20)))

    assert (run.first_at, run.open_start) == (720.0, False)


def test_the_lamp_going_off_after_the_run_does_not_hide_it():
    points = series(("dark", 0, 16), ("off", 17, 30))

    assert latest_evidence(points).at == 960.0
    run = dark_run(points)
    assert (run.first_at, run.last_at) == (0.0, 960.0)


def test_off_samples_break_a_run():
    run = dark_run(series(("off", 0, 5), ("dark", 6, 14)))

    assert (run.first_at, run.last_at, run.open_start) == (360.0, 840.0, False)


def test_unknown_samples_are_skipped_but_a_gap_over_ten_minutes_breaks():
    short = dark_run(series(("dark", 0, 5), ("unknown", 6, 10), ("dark", 11, 20)))
    long = dark_run(series(("dark", 0, 5), ("unknown", 6, 16), ("dark", 17, 25)))

    assert short.first_at == 0.0
    assert (long.first_at, long.open_start) == (1020.0, False)


def test_level_and_max_ppfd_come_from_the_run():
    rows = [
        (0.0, {"light": {"on": 1, "level": 40}, "outlet": None, "ppfd": 0}),
        (60.0, {"light": {"on": 1, "level": 40}, "outlet": None, "ppfd": 3}),
        (120.0, {"light": {"on": 1, "level": 60}, "outlet": None, "ppfd": 1}),
    ]

    run = dark_run(light_series(rows, None))

    assert (run.level, run.max_ppfd) == (60, 3.0)


def test_no_evidence_is_no_run():
    assert latest_evidence(series(("off", 0, 30), ("unknown", 31, 40))) is None
    assert dark_run(series(("off", 0, 30))) is None
    assert dark_run([]) is None


def test_the_series_follows_the_switched_outlet():
    rows = [
        (0.0, {"light": ON, "outlet": {"O1": {"on": 0}}, "ppfd": 0}),
        (60.0, {"light": ON, "outlet": {}, "ppfd": 0}),
        (120.0, {"light": ON, "outlet": {"O1": {"on": 1}}, "ppfd": 0}),
    ]

    assert [p.kind for p in light_series(rows, 1)] == ["off", "unknown", "dark"]
    assert [p.kind for p in light_series(rows, None)] == ["dark", "dark", "dark"]
