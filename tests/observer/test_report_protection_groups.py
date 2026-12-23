"""Repeated writes of one protection rule share a line of the daily report, and none is lost."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.observer.report import protection_lines

TZ = "Europe/Helsinki"
FAILED = {"state": ActionState.FAILED, "error_code": "readback_level"}
NOT_SENT = {"state": ActionState.FAILED, "error_code": "not_sent"}
SETTLED = {"state": ActionState.UNKNOWN, "error_code": "settled_applied"}
HOT = "protect:hot: light -> 0"


def at(clock: str) -> float:
    hour, minute = map(int, clock.split(":"))
    return datetime(2026, 11, 10, hour, minute, tzinfo=ZoneInfo(TZ)).timestamp()


def write(clock: str, rule: str = "hot", request: str | None = None, **fields) -> ActionRecord:
    values = {
        "request_id": request or f"{rule}-{clock}",
        "state": ActionState.CONFIRMED,
        "channel": Channel.LIGHT,
        "planned_level": 0,
        "right_number": 1,
        "right_kind": RightKind.PROTECTION,
        "trigger": f"protect:{rule}",
        "created_at": at(clock),
    }
    return ActionRecord(**{**values, **fields})


def lines(*actions: ActionRecord) -> list[str]:
    return list(protection_lines(actions, TZ))


def test_a_single_write_keeps_its_line():
    assert lines(write("14:02")) == [HOT]
    assert lines(write("14:02", **FAILED)) == [f"{HOT} (not confirmed)"]


def test_repeats_with_one_ending_share_a_line_with_count_and_local_times():
    repeats = [write(f"14:{minute:02d}", **FAILED) for minute in range(2, 32)]

    assert lines(*repeats) == [f"{HOT} (not confirmed), 30 writes, first at 14:02, last at 14:31"]


def test_confirmed_repeats_share_a_line_too():
    assert lines(write("08:00"), write("17:30")) == [
        f"{HOT}, 2 writes, first at 08:00, last at 17:30"
    ]


def test_another_ending_in_between_starts_a_new_line():
    writes = [
        write("14:00", **FAILED),
        write("14:01", **FAILED),
        write("14:02"),
        write("14:03", **FAILED),
        write("14:04", **NOT_SENT),
        write("14:05", **SETTLED),
    ]

    assert lines(*writes) == [
        f"{HOT} (not confirmed), 2 writes, first at 14:00, last at 14:01",
        HOT,
        f"{HOT} (not confirmed)",
        f"{HOT} (not set)",
        f"{HOT} (confirmed later)",
    ]


def test_another_level_in_between_starts_a_new_line():
    writes = [write("14:00"), write("14:01", planned_level=20), write("14:02")]

    assert lines(*writes) == [HOT, "protect:hot: light -> 20", HOT]


def test_another_channel_of_the_rule_has_its_own_line():
    writes = [write("14:00"), write("14:01", channel=Channel.EXHAUST), write("14:02")]

    assert lines(*writes) == [
        f"{HOT}, 2 writes, first at 14:00, last at 14:02",
        f"protect:hot: {Channel.EXHAUST.value} -> 0",
    ]


def test_two_rules_whose_writes_alternate_give_one_line_each_in_order_of_first_write():
    writes = [
        write(f"14:{minute:02d}", rule="hot" if minute % 2 else "dry", **FAILED)
        for minute in range(1, 7)
    ]

    assert lines(*writes) == [
        f"{HOT} (not confirmed), 3 writes, first at 14:01, last at 14:05",
        "protect:dry: light -> 0 (not confirmed), 3 writes, first at 14:02, last at 14:06",
    ]


def test_the_states_of_one_request_count_once_and_the_last_archived_one_decides():
    writes = [
        write("14:00", request="a", state=ActionState.PENDING),
        write("14:01", request="b", state=ActionState.PENDING),
        write("14:01", request="b", **FAILED),
        write("14:00", request="a", **FAILED),  # settled after the later request
    ]

    assert lines(*writes) == [f"{HOT} (not confirmed), 2 writes, first at 14:00, last at 14:01"]


def test_a_clock_set_back_neither_reorders_nor_splits_a_group():
    writes = [
        write("14:10", **FAILED),
        write("14:11", **FAILED),
        write("13:40", **FAILED),
        write("13:41", rule="dry"),
    ]

    assert lines(*writes) == [
        f"{HOT} (not confirmed), 3 writes, first at 14:10, last at 13:40",
        "protect:dry: light -> 0",
    ]


def test_the_counts_of_all_lines_add_up_to_the_requests():
    endings = [FAILED, FAILED, {}, NOT_SENT, NOT_SENT, NOT_SENT, SETTLED]
    writes = [
        write(f"14:{i:02d}", "hot" if i % 3 else "dry", planned_level=i // 20, **endings[i % 7])
        for i in range(60)
    ]

    counts = [re.search(r", (\d+) writes, ", line) for line in lines(*writes)]

    assert any(counts)
    assert sum(int(c[1]) if c else 1 for c in counts) == len(writes)


def test_writes_of_other_triggers_are_left_out():
    assert lines(write("14:00", trigger="schedule:lights")) == []
