"""A report on data frozen while action records were missing in the archive says so, in both
languages, and is judged as before: whether a treatment ran is checked against the samples."""

import json

import pytest
from dispatch_env import Env
from test_snapshot_freeze_rechecks import _report, _rounds

from growbridge.archive import snapshot as snapshots
from growbridge.archive.db import Database
from growbridge.ports import ActionKey
from growbridge.research.notes import note
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.control import FakeControl


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "report.db")
    yield Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    db.close()


async def _published(env, rounds, event: str) -> dict:
    fields = _report(env, rounds)
    fields["task_id"] = env.task("researcher", event).id
    outcome = await env.invoke("researcher", "publish_research_report", **fields)
    assert not outcome.is_error, outcome.content
    return json.loads(outcome.content)


async def test_the_report_names_the_round_and_keeps_its_label(env):
    rounds = _rounds(env)
    whole = await _published(env, rounds, "ev-whole")
    window = (START, START + 10, 1, 2)
    lacking = await snapshots.freeze_in_thread(
        env.archive,
        "e2",
        env.clock,
        *window,
        admit=lambda directory: None,
        missing=lambda: (ActionKey("a-1", START), ActionKey("a-2", START)),
    )
    rounds[1] = {"snapshot_id": lacking.id, "round": 2}

    found = await _published(env, rounds, "ev-lacking")

    expected = note("actions_not_archived", round=2, count=2)
    assert "Round 2: 2 device action records" in expected.text("en")
    assert "第 2 轮" in expected.text("zh") and "2 条设备动作记录" in expected.text("zh")
    assert expected.texts() in found["server_notes"]
    assert [n for n in found["server_notes"] if n != expected.texts()] == whole["server_notes"]
    assert found["label"] == whole["label"]


async def test_the_report_says_when_the_records_could_not_all_be_compared(env):
    rounds = _rounds(env)
    partial = await snapshots.freeze_in_thread(
        env.archive,
        "e2",
        env.clock,
        *(START, START + 10, 1, 2),
        admit=lambda directory: None,
        missing=lambda: (ActionKey("a-1", START),),
        compared=lambda: False,
    )
    rounds[1] = {"snapshot_id": partial.id, "round": 2}

    found = await _published(env, rounds, "ev-partial")

    expected = note("actions_not_fully_compared", round=2)
    assert "Round 2" in expected.text("en") and "第 2 轮" in expected.text("zh")
    assert expected.texts() in found["server_notes"]
    assert note("actions_not_archived", round=2, count=1).texts() in found["server_notes"]
