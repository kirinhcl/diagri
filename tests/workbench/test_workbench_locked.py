"""What a person's request answers while another program holds the database it writes to: 503 with
the reason ``database_locked`` and nothing changed, except that a pump-off still goes out."""

import logging
import sqlite3

import pytest
from test_workbench_stages import act, running
from workbench_support import SECRET, Bench

from growbridge.archive.models import Budget

PUMP_OFF = {"request_id": "pump-off-0001"}


def hold(db):
    """Take the write lock as another program would; closing the connection lets go."""
    db.never_wait()
    connection = sqlite3.connect(db.path, isolation_level=None)
    connection.execute("BEGIN IMMEDIATE")
    return connection


@pytest.fixture
def lock(bench):
    """``lock()`` takes the write lock of the bench's one database; returns the release."""
    held = []

    def take():
        held.append(hold(bench.db))
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


def refused_for_the_lock(reply) -> None:
    assert reply.status_code == 503, reply.text
    found = reply.json()["detail"]
    said = (found["code"], found["reason"], found["params"])
    assert said == ("unavailable", "database_locked", {})
    assert "database is locked" not in reply.text  # SQLite's own words


@pytest.mark.parametrize("action", ["pause", "stop", "takeover"])
def test_a_stage_action_is_refused_and_can_be_pressed_again(bench, operator, lock, action):
    running(bench, operator)
    row, rights = bench.workflow.store.stage("stage-1"), list(bench.control.grants)
    release = lock()

    refused_for_the_lock(act(bench, operator, action))

    assert bench.workflow.store.stage("stage-1") == row
    assert bench.control.grants == rights and bench.control.handovers == []
    release()
    assert act(bench, operator, action).status_code == 200


def test_other_writes_are_refused_the_same_way(bench, operator, lock):
    project_id = bench.workflow.create_project("light series", bench.designer)
    bench.budget.set(project_id, Budget(max_calls=5, max_cost=5.0))
    alert = bench.alerts.raise_alert("demo", "key", "warning", "look")
    release = lock()

    for path, body in (
        ("/wb/projects", {"name": "another"}),
        ("/wb/goals", {"project_id": project_id, "goal": "plan the next round"}),
        (f"/wb/projects/{project_id}/budget", {"max_calls": 5, "max_cost": 1.0}),
        (f"/wb/alerts/{alert.event_id}/read", {"note": "seen"}),
        ("/wb/login", {"name": "alice", "secret": SECRET}),
    ):
        refused_for_the_lock(bench.post(operator, path, body))

    assert operator.get("/wb/alerts").status_code == 200  # reading goes on
    release()
    assert bench.post(operator, f"/wb/alerts/{alert.event_id}/read").status_code == 200


def test_the_log_names_the_route_and_nothing_the_person_sent(bench, operator, lock, caplog):
    alert = bench.alerts.raise_alert("demo", "key", "warning", "look")
    lock()

    with caplog.at_level(logging.WARNING, logger="growbridge.workbench.api"):
        bench.post(operator, f"/wb/alerts/{alert.event_id}/read", {"note": "my own words"})

    [text] = [r.getMessage() for r in caplog.records if r.name == "growbridge.workbench.api"]
    assert "POST /wb/alerts/{event_id}/read" in text
    assert alert.event_id not in text and "my own words" not in text


def test_another_database_error_stays_a_server_error(bench, operator, monkeypatch):
    def full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(bench.workflow, "create_project", full)

    with pytest.raises(sqlite3.OperationalError, match="full"):
        bench.post(operator, "/wb/projects", {"name": "another"})


async def test_in_a_hand_session_only_the_pump_off_goes_out(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    alice = bench.user("alice")
    bench.lock("alice", "gh-01")
    session = await bench.hand.take("gh-01", bench.actor("alice"))
    held = hold(bench.db)
    try:
        sent = bench.post(alice, "/wb/pump/off", PUMP_OFF)
        light = {"request_id": "light-0001", "level": 40}
        refused = bench.post(alice, "/wb/greenhouses/gh-01/devices/level/light", light)
    finally:
        held.close()

    assert sent.status_code == 200, sent.text
    assert sent.json()["trigger"] == f"hand:{session.session_id}"
    refused_for_the_lock(refused)
    assert bench.control.submitted == []
    bench.db.close()
