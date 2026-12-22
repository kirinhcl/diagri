"""A report reads its frozen measurements, samples, manual tasks and task records whole when
their texts hold unicode line separators."""

import json

import pytest
from test_dispatch_researcher import VALUES, _measurement, _payload, _publish, _report

from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import SampleRecord, TaskRecord
from growbridge.planning.manual_tasks import ON_TIME_SECONDS, Occurrence
from growbridge.sim.clock import START

LINE_BREAKING = ["\u2028", "\u2029", "\u0085"]
ALLOCATED_LIGHT = {1: 70, 2: 40, 3: 40, 4: 70}  # make_protocol: high, control, control, high
FILES = ("measurements.jsonl", "samples.jsonl", "manual_tasks.jsonl", "task_records.jsonl")


def _frozen_round(env, number: int, char: str) -> dict:
    """A frozen round in which every file the report reads holds ``char``."""
    name, text = f"e{number}", f"before{char}after"
    env.stage_for(name, number)
    for second in range(11):
        env.archive.append_sample(
            SampleRecord(
                id=f"s-{name}-{second}",
                experiment_id=name,
                stage_id="stage-1",
                device_id="SIMULATED",
                captured_at=START + second,
                received_at=START + second,
                clock_synced=True,
                data={"light": {"level": ALLOCATED_LIGHT[number], "on": 1}, "label": text},
            )
        )
    env.archive.add_measurement(_measurement(name, VALUES[number - 1], f"m{number}", method=text))
    item = Occurrence(task_id=text, kind="irrigation", due_at=START + 1)
    env.archive.add_task_record(
        TaskRecord(
            id=f"rec-{name}",
            experiment_id=name,
            stage_id="stage-1",
            task_id=text,
            kind="irrigation",
            due_at=item.due_at,
            outcome="done",
            done_at=item.due_at,
            operator="op-1",
            recorded_at=item.due_at,
            note=text,
        )
    )
    env.clock.wall = START + 10 + ON_TIME_SECONDS + 1
    shot = snapshots.freeze(env.archive, name, env.clock, START, START + 10, 1, 2, schedule=[item])
    for file in FILES:
        path = env.archive.root / "snapshots" / shot.id / file
        assert char in path.read_text(encoding="utf-8"), file
    return {"snapshot_id": shot.id, "round": number}


@pytest.mark.parametrize("char", LINE_BREAKING, ids=ascii)
async def test_a_report_reads_records_holding_a_unicode_line_separator(env, char):
    task = env.task("researcher")
    rounds = [_frozen_round(env, number, char) for number in (1, 2, 3, 4)]

    outcome = await _publish(env, task.id, rounds)

    body = _payload(outcome)
    assert {(d["missed"], d["total"]) for d in body["manual_task_check"]} == {(0, 1)}
    report = _report(env, outcome)
    assert report["estimate"]["effect"] == pytest.approx(1.15)  # high minus control
    assert "treatment_unverified" not in json.dumps(report["notes"])  # the samples were read
