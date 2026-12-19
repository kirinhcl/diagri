from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from growbridge.archive.models import ManualTask, TaskRecord
from growbridge.planning import manual_tasks as mt
from growbridge.sim.fixtures import make_run_sheet

ZONE = ZoneInfo("Europe/Helsinki")
START = datetime(2026, 11, 14, 8, 0, tzinfo=ZONE).timestamp()
DAY = 86400.0
TASKS = (
    ManualTask(id="water", kind="irrigation", at="09:00", seconds=5),
    ManualTask(id="photo", kind="photo", at="12:00", make_up_allowed=True),
)


def sheet(**fields):
    return make_run_sheet(timezone="Europe/Helsinki", manual_tasks=TASKS, **fields)


def record(item, outcome="done", done_at=None, recorded_at=None, **fields):
    done = item.due_at if done_at is None and outcome == "done" else done_at
    return TaskRecord(
        id=f"r-{item.task_id}-{item.due_at}-{recorded_at}",
        experiment_id="experiment-1",
        stage_id="stage-1",
        task_id=item.task_id,
        kind=item.kind,
        due_at=item.due_at,
        outcome=outcome,
        done_at=done,
        operator="op",
        recorded_at=recorded_at if recorded_at is not None else (done or item.due_at),
        **fields,
    )


def test_occurrences_follow_the_sheets_time_zone_inside_the_window():
    items = mt.occurrences(sheet(), START, START + 2 * DAY)

    assert [
        (i.task_id, datetime.fromtimestamp(i.due_at, ZONE).strftime("%d %H:%M")) for i in items
    ] == [
        ("water", "14 09:00"),
        ("photo", "14 12:00"),
        ("water", "15 09:00"),
        ("photo", "15 12:00"),
    ]
    assert items[0].seconds == 5 and items[1].make_up_allowed


def test_a_window_that_starts_after_a_tasks_time_skips_that_day():
    later = datetime(2026, 11, 14, 10, 0, tzinfo=ZONE).timestamp()

    assert [i.task_id for i in mt.occurrences(sheet(), later, later + DAY)] == ["photo", "water"]


def test_status_of_an_occurrence():
    water, photo = mt.occurrences(sheet(), START, START + DAY)
    end = START + DAY

    assert mt.status(water, None, water.due_at - 1, end) == "upcoming"
    assert mt.status(water, None, water.due_at + 60, end) == "open"
    assert mt.status(water, None, water.due_at + mt.ON_TIME_SECONDS + 1, end) == "missed"
    assert mt.status(water, record(water), end, end) == "done"
    late = record(water, done_at=water.due_at + mt.ON_TIME_SECONDS + 1)
    assert mt.status(water, late, end, end) == "late"
    assert mt.status(water, record(water, "skipped"), end, end) == "skipped"
    # a task that may be made up stays open, and done in time, until the stage ends
    assert mt.status(photo, None, photo.due_at + 5 * 3600, end) == "open"
    assert mt.status(photo, record(photo, done_at=end - 1), end, end) == "done"


def test_a_record_entered_more_than_a_day_after_the_deadline_is_late():
    """A stated done time alone cannot make an entry made long afterwards count as on time."""
    water, photo = mt.occurrences(sheet(), START, START + DAY)
    end = START + DAY
    deadline = water.due_at + mt.ON_TIME_SECONDS
    in_time = record(water, recorded_at=deadline + mt.LATE_ENTRY_SECONDS)
    a_month_later = record(water, recorded_at=water.due_at + 30 * DAY)
    made_up = record(photo, done_at=end - 1, recorded_at=end + mt.ON_TIME_SECONDS + DAY + 1)

    assert mt.status(water, in_time, end, end) == "done"
    assert mt.status(water, a_month_later, end, end) == "late"
    assert mt.status(photo, made_up, end, end) == "late"


def test_the_latest_record_of_an_occurrence_counts():
    (water, _) = mt.occurrences(sheet(), START, START + DAY)
    skipped = record(water, "skipped", recorded_at=water.due_at + 10)
    corrected = record(water, recorded_at=water.due_at + 20)

    assert mt.latest([skipped, corrected])[mt.key("water", water.due_at)] == corrected


def test_the_record_appended_last_counts_even_when_its_clock_time_is_earlier():
    # the host clock stepped back between two entries: store order (seq) decides, not recorded_at
    (water, _) = mt.occurrences(sheet(), START, START + DAY)
    first = record(water, "skipped", recorded_at=water.due_at + 600)
    appended_last = record(water, recorded_at=water.due_at + 60)

    assert mt.latest([first, appended_last])[mt.key("water", water.due_at)] == appended_last
    now = water.due_at + 900
    assert mt.statuses([water], [first, appended_last], now, START + DAY)[0][2] == "done"


def test_missed_counts_everything_not_done_in_time_and_the_limit():
    items = mt.occurrences(sheet(), START, START + 10 * DAY)
    end = START + 10 * DAY
    records = [record(i) for i in items if i.task_id == "photo"]
    records += [record(i) for i in items if i.task_id == "water"][:9]  # one watering missing

    missed, total, by_kind = mt.missed(items, records, end, judged_at=end + mt.ON_TIME_SECONDS)

    assert (missed, total, by_kind) == (1, 20, {"irrigation": 1})
    assert not mt.deviates(missed, total)  # 5 % is within the limit
    assert mt.deviates(3, 20) and not mt.deviates(0, 0)


def _daily_photo_week():
    """A 7-day stage from 08:00 with a photo at 07:30: the last one is due 30 min before the end."""
    photo = (ManualTask(id="photo", kind="photo", at="07:30"),)
    items = mt.occurrences(
        make_run_sheet(timezone="Europe/Helsinki", manual_tasks=photo), START, START + 7 * DAY
    )
    return items, START + 7 * DAY


def test_a_task_still_in_its_window_when_frozen_at_the_stage_end_is_not_counted():
    items, end = _daily_photo_week()
    records = [record(i) for i in items[:-1]]  # the last photo is still within its two hours

    assert len(items) == 7
    assert mt.missed(items, records, end, judged_at=end)[:2] == (0, 6)
    # judged after its deadline without a record, it is missed
    assert mt.missed(items, records, end, judged_at=end + mt.ON_TIME_SECONDS)[:2] == (1, 7)


def test_a_snapshot_frozen_mid_stage_counts_only_the_tasks_already_due():
    items, end = _daily_photo_week()
    day_three = START + 2 * DAY + 4 * 3600  # two photos are past their deadline, one done
    records = [record(items[0])]

    missed, total, by_kind = mt.missed(items, records, end, judged_at=day_three)

    assert (missed, total, by_kind) == (1, 2, {"photo": 1})


def test_a_task_done_before_its_deadline_counts_even_when_frozen_in_its_window():
    items, end = _daily_photo_week()
    records = [record(i) for i in items]

    assert mt.missed(items, records, end, judged_at=end)[:2] == (0, 7)


def test_only_an_irrigation_has_a_pump_time_and_it_is_bounded():
    with pytest.raises(ValidationError):
        ManualTask(id="p", kind="photo", at="12:00", seconds=5)
    for seconds in (0, -1, 61):
        with pytest.raises(ValidationError):
            ManualTask(id="w", kind="irrigation", at="09:00", seconds=seconds)


def test_a_task_without_a_pump_time_dumps_as_before_so_old_digests_hold():
    plain = ManualTask(id="w", kind="irrigation", at="09:00")

    assert plain.model_dump(mode="json") == {
        "id": "w",
        "kind": "irrigation",
        "at": "09:00",
        "make_up_allowed": False,
    }
    assert ManualTask.model_validate(plain.model_dump()) == plain


def test_automatic_only_on_planned_irrigation():
    for kind in ("measurement", "photo"):
        with pytest.raises(ValidationError):
            ManualTask(id="m", kind=kind, at="10:00", automatic=True)
    with pytest.raises(ValidationError):
        ManualTask(id="w", kind="irrigation", at="09:00", automatic=True)  # no seconds
    assert ManualTask(id="w", kind="irrigation", at="09:00", seconds=5, automatic=True).automatic


# sheet()'s digest as the code before ManualTask.automatic computed it (ecc028d, the base of
# feat/outage-recovery-auto-irrigation): a sheet approved then keeps its digest and its approval
PRE_AUTOMATIC_DIGEST = "70be5df0375e6b9adb739888a3ef3bd3750ccdf9141585b09191b75fd133b0ec"


def test_sheet_digest_unchanged_without_automatic():
    task = ManualTask(id="w", kind="irrigation", at="09:00", seconds=5)

    assert task.automatic is False
    assert "automatic" not in task.model_dump(mode="json")
    assert "automatic" in task.model_copy(update={"automatic": True}).model_dump(mode="json")
    assert sheet().digest() == PRE_AUTOMATIC_DIGEST


def test_occurrence_carries_automatic():
    tasks = (
        ManualTask(id="water", kind="irrigation", at="09:00", seconds=5, automatic=True),
        ManualTask(id="by-hand", kind="irrigation", at="10:00", seconds=5),
    )
    found = mt.occurrences(
        make_run_sheet(timezone="Europe/Helsinki", manual_tasks=tasks), START, START + DAY
    )

    assert {item.task_id: item.automatic for item in found} == {"water": True, "by-hand": False}


def test_has_automatic_irrigation_reads_the_sheet():
    from growbridge.planning.writes import has_automatic_irrigation

    auto = ManualTask(id="w", kind="irrigation", at="09:00", seconds=5, automatic=True)

    assert has_automatic_irrigation(make_run_sheet(manual_tasks=(auto,)))
    assert not has_automatic_irrigation(sheet())


def test_a_task_record_needs_a_time_only_when_done():
    (water, _) = mt.occurrences(sheet(), START, START + DAY)
    with pytest.raises(ValidationError):
        record(water, "skipped", done_at=water.due_at)
    with pytest.raises(ValidationError):
        TaskRecord(**{**record(water).model_dump(), "done_at": None})


def test_a_partial_run_says_why_and_is_never_done_in_time():
    (water, _) = mt.occurrences(sheet(), START, START + DAY)
    cut = record(water, "partial", done_at=water.due_at, ran_seconds=2.0, ended_early="hand-over")

    assert mt.status(water, cut, START + DAY, START + DAY) == "partial"
    assert mt.missed([water], [cut], START + DAY, judged_at=START + DAY)[:2] == (1, 1)
    with pytest.raises(ValidationError):  # a partial record says why it ended early
        record(water, "partial", done_at=water.due_at, ran_seconds=2.0)
    with pytest.raises(ValidationError):  # and only a partial one does
        record(water, ended_early="hand-over")


def _not_run(item, recorded_at, **fields):
    fields.setdefault("not_run_reason", "link_down")
    return record(
        item,
        outcome="not_run",
        recorded_at=recorded_at,
        **fields,
    )


def test_not_run_needs_a_reason_and_no_done_at():
    (item, *_) = mt.occurrences(sheet(), START, START + DAY)
    good = _not_run(item, item.due_at + 60)
    assert good.outcome == "not_run" and good.not_run_reason == "link_down"
    for bad in (
        {"not_run_reason": None},
        {"not_run_reason": ""},
        {"done_at": item.due_at},
        {"ended_early": "x"},
    ):
        with pytest.raises(ValidationError):
            TaskRecord(
                **{**good.model_dump(), **bad},
            )
    with pytest.raises(ValidationError):  # a reason belongs to not_run only
        record(item, outcome="done", not_run_reason="link_down")
    with pytest.raises(ValidationError):
        record(item, outcome="skipped", not_run_reason="link_down")


def test_not_run_counts_as_missed():
    items = mt.occurrences(sheet(), START, START + DAY)
    water = next(i for i in items if i.task_id == "water")
    now = water.due_at + 600
    records = [_not_run(water, now)]
    (row,) = [r for r in mt.statuses([water], records, now, START + DAY)]
    assert row[2] == "not_run"
    assert mt.missed([water], records, START + DAY, now) == (1, 1, {"irrigation": 1})


def test_a_later_human_record_overrides_not_run():
    items = mt.occurrences(sheet(), START, START + DAY)
    water = next(i for i in items if i.task_id == "water")
    now = water.due_at + 900
    records = [
        _not_run(water, water.due_at + 60),
        record(water, outcome="done", done_at=water.due_at + 600, recorded_at=now - 60),
    ]
    assert mt.statuses([water], records, now, START + DAY)[0][2] == "done"
    assert mt.missed([water], records, START + DAY, now) == (0, 1, {})
