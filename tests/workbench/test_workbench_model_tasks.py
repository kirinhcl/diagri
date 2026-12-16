"""An operator settles a model task that needs attention through the workbench: ends it with a
reason, or retries it as a new task that the dispatcher will run. Operators only, with a recent
re-authentication."""

import pytest

from growbridge.archive.models import Budget, ResearchTask
from growbridge.workbench.auth import SESSION_SECONDS
from growbridge.workflow.states import TaskState

QUESTION = "draft a run sheet for the light series"
REASON = "keeping the partial results"
SETTLE = {"end": {"reason": REASON}, "retry": {}}


def detail(response) -> dict:
    return response.json()["detail"]


def funded_project(bench, client, calls: int = 50) -> str:
    project = bench.post(client, "/wb/projects", {"name": "lettuce light series"})
    project_id = project.json()["project_id"]
    budget = {"max_calls": calls, "max_cost": 100.0}
    assert bench.post(client, f"/wb/projects/{project_id}/budget", budget).status_code == 200
    return project_id


def planner_task(bench, project_id: str, task_id: str = "task-1") -> ResearchTask:
    return bench.tasks.create(
        ResearchTask(
            id=task_id,
            project_id=project_id,
            question=QUESTION,
            owner_role="planner",
            budget=Budget(max_calls=5, max_cost=1.0),
            trigger_event_id=f"ev-{task_id}",
            correlation_id="corr-1",
        )
    )


def waiting(bench, client, task_id: str = "task-1") -> ResearchTask:
    """A planner task of a funded project whose run ended needing attention."""
    task = planner_task(bench, funded_project(bench, client), task_id)
    return bench.tasks.transition(task.id, TaskState.NEEDS_ATTENTION, "run-1", "model stopped")


def settle(bench, client, action: str, task_id: str = "task-1", body: dict | None = None):
    payload = SETTLE[action] if body is None else body
    return bench.post(client, f"/wb/tasks/{task_id}/{action}", payload)


def last_event(bench, task_id: str) -> tuple:
    row = bench.db.one(
        "SELECT event_id, state, reason FROM task_events WHERE task_id = ? ORDER BY rowid DESC",
        (task_id,),
    )
    return tuple(row)


# --- end --------------------------------------------------------------------------------------


def test_an_operator_ends_a_task_that_needs_attention_with_a_reason(bench, operator):
    waiting(bench, operator)

    answer = settle(bench, operator, "end")

    assert answer.status_code == 200
    assert answer.json() == {"task_id": "task-1", "state": "ended"}
    assert bench.tasks.get("task-1").state is TaskState.ENDED
    event_id, state, reason = last_event(bench, "task-1")
    assert (state, reason) == ("ended", REASON)
    assert "alice" in event_id  # who ended it is on the record


@pytest.mark.parametrize("body", [{}, {"reason": "   "}, {"reason": "x" * 501}])
def test_ending_a_task_needs_a_reason(bench, operator, body):
    waiting(bench, operator)

    refused = settle(bench, operator, "end", body=body)

    assert refused.status_code == 422
    assert bench.tasks.get("task-1").state is TaskState.NEEDS_ATTENTION


# --- retry ------------------------------------------------------------------------------------


def test_an_operator_retries_a_task_as_a_new_task_that_will_run(bench, operator):
    waiting(bench, operator)

    answer = settle(bench, operator, "retry")

    assert answer.status_code == 200
    new = bench.tasks.open_tasks(["planner"])
    assert len(new) == 1 and new[0].id != "task-1"
    assert answer.json() == {
        "task_id": "task-1",
        "state": "ended",
        "retry_task_id": new[0].id,
        "retry_state": "in_progress",
    }
    assert (new[0].question, new[0].trigger_event_id) == (QUESTION, "ev-task-1:retry:task-1")
    event_id, state, reason = last_event(bench, "task-1")
    assert (state, reason) == ("ended", f"retried as {new[0].id}")
    assert "alice" in event_id


def test_a_repeated_retry_answers_with_the_same_new_task(bench, operator):
    waiting(bench, operator)

    first = settle(bench, operator, "retry")
    again = settle(bench, operator, "retry")

    assert again.status_code == 200 and again.json() == first.json()
    assert len(bench.tasks.open_tasks(["planner"])) == 1


def test_a_retry_is_refused_while_the_call_budget_allows_no_model_call(bench, operator):
    waiting(bench, operator)
    project_id = bench.tasks.get("task-1").project_id
    budget = {"max_calls": 0, "max_cost": 100.0}
    assert bench.post(operator, f"/wb/projects/{project_id}/budget", budget).status_code == 200

    refused = settle(bench, operator, "retry")

    assert refused.status_code == 403 and detail(refused)["code"] == "budget"
    assert detail(refused)["reason"] == "budget_calls_exhausted"
    assert bench.tasks.get("task-1").state is TaskState.NEEDS_ATTENTION
    assert bench.tasks.open_tasks(["planner"]) == ()


# --- both -------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", SETTLE)
def test_a_login_covers_settling_for_the_whole_session(bench, operator, action):
    waiting(bench, operator)
    bench.clock.advance(SESSION_SECONDS - 1)

    settled = settle(bench, operator, action)

    assert settled.status_code == 200, settled.text
    assert bench.tasks.get("task-1").state is TaskState.ENDED


@pytest.mark.parametrize("action", SETTLE)
def test_only_a_task_that_needs_attention_is_settled(bench, operator, action):
    planner_task(bench, funded_project(bench, operator))

    refused = settle(bench, operator, action)

    assert refused.status_code == 409
    assert detail(refused)["reason"] == "task_not_needing_attention"
    assert detail(refused)["params"] == {"task_id": "task-1", "state": "in_progress"}
    assert [task.id for task in bench.tasks.open_tasks(["planner"])] == ["task-1"]


@pytest.mark.parametrize("action", SETTLE)
def test_an_unknown_task_is_refused_as_a_missing_record(bench, operator, action):
    refused = settle(bench, operator, action, task_id="task-none")

    assert refused.status_code == 409
    assert detail(refused)["reason"] == "record_not_found"
    assert detail(refused)["params"] == {"record_kind": "task", "record_id": "task-none"}


@pytest.mark.parametrize("action", SETTLE)
def test_a_model_role_cannot_settle_a_task(bench, operator, action):
    waiting(bench, operator)
    path = f"/wb/tasks/task-1/{action}"

    refused = bench.post(bench.lan, path, SETTLE[action], headers=bench.model())

    assert refused.status_code == 403 and detail(refused)["code"] == "model_role"
    assert bench.tasks.get("task-1").state is TaskState.NEEDS_ATTENTION
