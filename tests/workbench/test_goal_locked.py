"""A goal submitted while another program holds the conversation's database makes no task, so the
same request works afterwards and the conversation has the operator's words."""

import sqlite3

import pytest
from test_workbench_rounds import GOAL, funded

from growbridge.agents.conversation import ConversationLog
from growbridge.archive.db import Database


@pytest.fixture
def agents(bench, tmp_path):
    """The conversation in a file of its own, as the runtime has it."""
    database = Database(tmp_path / "agents.sqlite3")
    ConversationLog(database, bench.clock)
    database.never_wait()
    bench.conversation.db = database
    yield database
    database.close()


def test_a_goal_during_a_lock_can_be_submitted_again(bench, operator, agents):
    project_id, _ = funded(bench, operator)
    body = {"project_id": project_id, "goal": GOAL, "request_id": "goal-request-0001"}
    other = sqlite3.connect(agents.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        refused = bench.post(operator, "/wb/goals", body)
    finally:
        other.close()  # rolls back
    assert refused.status_code == 503
    assert refused.json()["detail"]["reason"] == "database_locked"
    assert bench.tasks.list(project_id) == ()

    response = bench.post(operator, "/wb/goals", body)

    assert response.status_code == 200 and not response.json()["reused"]
    [entry] = bench.conversation.entries(project_id)
    assert (entry.kind, entry.text) == ("message", GOAL)
    assert entry.task_id == response.json()["task_id"]


def test_a_goal_whose_words_cannot_be_stored_makes_no_task(bench, operator, agents, monkeypatch):
    project_id, _ = funded(bench, operator)

    def full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(bench.conversation, "add", full)

    with pytest.raises(sqlite3.OperationalError, match="full"):
        bench.post(operator, "/wb/goals", {"project_id": project_id, "goal": GOAL})

    assert bench.tasks.list(project_id) == ()
