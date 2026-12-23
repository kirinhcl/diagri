"""A report delivers only a round its own snapshots belong to: a delivered round is closed with
that report as its result, so a report over other rounds must never close it."""

import json

import pytest
from dispatch_env import Env

from growbridge.agents import handlers_report
from growbridge.archive import snapshot as snapshots
from growbridge.archive.db import Database
from growbridge.archive.models import ManualMeasurement, SampleRecord
from growbridge.ports import Denied
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow.states import RoundState, TaskState

REPORT = {"treatment_id": "high", "limitations": ["one cultivar"], "next_round": "repeat"}


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "own-round.db")
    yield Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    db.close()


def _cited(env, number: int) -> dict:
    """The frozen snapshot of an experiment that ran in round ``number``, as a report cites it."""
    name = f"e{number}"
    env.stage_for(name, number)
    for second in range(11):
        env.archive.append_sample(
            SampleRecord(
                id=f"s-{name}-{second}",
                experiment_id=name,
                stage_id=f"stage-of-{name}",
                device_id="SIMULATED",
                captured_at=START + second,
                received_at=START + second,
                clock_synced=True,
                data={"sensor": {"temp": 21.0}},
            )
        )
    env.archive.add_measurement(
        ManualMeasurement(
            id=f"m-{name}",
            experiment_id=name,
            batch="batch-1",
            plant_id="p1",
            layout_version="v1",
            position="A1",
            metric="leaf_area",
            value=5.0,
            unit="cm2",
            method="scan",
            measured_at=START,
            operator="op-1",
        )
    )
    snap = snapshots.freeze(env.archive, name, env.clock, START, START + 10, 1, 2)
    return {"snapshot_id": snap.id, "round": number}


def _in_analysis(env, round_id: str) -> str:
    env.workflow.store.update_round(round_id, state=RoundState.ANALYSIS)
    return round_id


def _fields(env, cited: list[dict], round_id: str) -> dict:
    task_id = env.task("researcher").id
    own = {"task_id": task_id, "protocol_id": env.protocol.id, "round_id": round_id}
    return {**REPORT, **own, "snapshots": cited}


def _assert_nothing_written(env, fields: dict) -> None:
    assert env.archive.artifacts(fields["task_id"]) == ()
    assert not (env.work_root / "reports").exists()
    assert env.workflow.round_state(fields["round_id"]) is RoundState.ANALYSIS
    assert env.tasks.get(fields["task_id"]).state is TaskState.IN_PROGRESS


async def _refused(env, cited: list[dict], round_id: str) -> Denied:
    fields = _fields(env, cited, round_id)
    exc = await env.refusal("researcher", "publish_research_report", **fields)
    _assert_nothing_written(env, fields)
    return exc


async def test_a_report_over_round_1_cannot_deliver_round_2(env):
    cited = [_cited(env, 1)]
    second = _in_analysis(env, env.round_at(2))

    exc = await _refused(env, cited, second)

    assert (exc.code, exc.reason) == ("param", "snapshot_round_mismatch")
    assert exc.params == {"experiment_id": "e1", "stated_round": 2, "round": 1}


async def test_a_report_over_two_rounds_cannot_deliver_a_third(env):
    cited = [_cited(env, 1), _cited(env, 2)]
    third = _in_analysis(env, env.round_at(3))

    exc = await _refused(env, cited, third)

    assert exc.reason == "snapshot_round_mismatch"
    assert exc.params == {"experiment_id": "e1", "stated_round": 3, "round": 1}


@pytest.mark.parametrize("delivered", [1, 2])
async def test_a_report_over_two_rounds_delivers_either(env, delivered):
    cited = [_cited(env, 1), _cited(env, 2)]
    round_id = _in_analysis(env, env.round_at(delivered))

    outcome = await env.invoke(
        "researcher", "publish_research_report", **_fields(env, cited, round_id)
    )

    assert not outcome.is_error, outcome.content
    assert json.loads(outcome.content)["round_state"] == "delivered"
    assert env.workflow.round_state(round_id) is RoundState.DELIVERED


async def test_the_same_number_in_another_protocol_is_another_round(env):
    """Each protocol counts its rounds from 1, so the number alone does not name a round."""
    cited = [_cited(env, 1)]
    other = make_protocol(project_id=env.project_id, id="protocol-other")
    env.workflow.save_protocol(other, env.operator)
    first_of_other = env.workflow.create_round(env.project_id, other.id, env.operator)

    exc = await _refused(env, cited, _in_analysis(env, first_of_other))

    assert (exc.code, exc.reason) == ("param", "snapshots_other_protocol")
    assert exc.params == {"protocol_id": "protocol-other"}


async def test_snapshots_that_cannot_be_placed_deliver_no_round(env):
    """An experiment stored with stages in rounds 1 and 2 covers neither of them."""
    cited = [_cited(env, 1)]
    env.stage_for("e2", 2)
    env.workflow.db.execute("UPDATE wf_stages SET experiment_id = 'e1' WHERE experiment_id = 'e2'")

    exc = await _refused(env, cited, _in_analysis(env, env.round_id))

    assert exc.reason == "experiment_in_several_rounds"


async def test_the_round_is_checked_again_after_the_samples_are_read(env, monkeypatch):
    """Other coroutines run while the samples are read, so the first answer may be out of date."""
    fields = _fields(env, [_cited(env, 1)], _in_analysis(env, env.round_id))
    real, calls = handlers_report.require_covered_round, []

    def changed_meanwhile(*args) -> None:
        calls.append(args)
        real(*args)
        if len(calls) == 2:
            raise Denied("param", "changed meanwhile")

    monkeypatch.setattr(handlers_report, "require_covered_round", changed_meanwhile)

    exc = await env.refusal("researcher", "publish_research_report", **fields)

    assert str(exc) == "changed meanwhile"
    _assert_nothing_written(env, fields)
