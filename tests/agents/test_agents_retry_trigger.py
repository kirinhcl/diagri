"""A model cannot name a task trigger in the shape a person's retry uses (``<first>:retry:<id>``):
if it could, it would take that trigger first and the person's retry would then be refused."""

from __future__ import annotations

import pytest

from growbridge.agents.handlers_common import Deps, bind_task
from growbridge.agents.handlers_orchestrator import build_orchestrator_tools
from growbridge.archive.db import Database
from growbridge.archive.models import Budget, ResearchTask
from growbridge.ports import Denied
from growbridge.sim.clock import FakeClock
from growbridge.workflow.states import TaskState
from growbridge.workflow.tasks import RETRY_MARK, TaskBoard, retry_trigger

PROJECT = "project-x"
BUDGET = Budget(max_calls=10, max_cost=5.0)
CREATE = {"project_id": PROJECT, "owner_role": "planner", "question": "design it"}
DELEGATE = {"project_id": PROJECT, "to_role": "planner", "goal": "design it", "budget": BUDGET}


@pytest.fixture
def board(tmp_path):
    database = Database(tmp_path / "tasks.db")
    yield TaskBoard(database, FakeClock())
    database.close()


@pytest.fixture
def tools(board, tmp_path):
    deps = Deps(
        workflow=None,
        control=None,
        archive=None,
        tasks=board,
        clock=board.clock,
        work_root=tmp_path / "work",
    )
    return {tool.name: tool for tool in build_orchestrator_tools(deps)}


def _task(task_id: str, trigger: str, owner: str = "orchestrator") -> ResearchTask:
    return ResearchTask(
        id=task_id,
        project_id=PROJECT,
        question="does more light speed up canopy growth?",
        owner_role=owner,
        budget=BUDGET,
        trigger_event_id=trigger,
        correlation_id="corr-1",
    )


def _call(tools, name: str, **fields):
    tool = tools[name]
    return tool.handler(tool.input_model(**fields))


@pytest.mark.parametrize(
    ("name", "fields"), [("create_research_task", CREATE), ("delegate_task", DELEGATE)]
)
def test_a_model_trigger_in_the_retry_shape_is_refused_and_creates_nothing(
    board, tools, name, fields
):
    running = board.create(_task("task-run", "goal:p:dev:g-1"))
    victim = board.create(_task("task-victim", "goal:p:dev:g-2", owner="planner"))

    with bind_task(running.id), pytest.raises(Denied) as refused:
        _call(tools, name, **fields, trigger_event_id=retry_trigger(victim), correlation_id="c")

    assert (refused.value.code, refused.value.reason) == ("state", "trigger_id_in_use")
    assert RETRY_MARK in str(refused.value)
    assert {t.id for t in board.list(PROJECT)} == {running.id, victim.id}


def test_the_persons_retry_still_gets_its_trigger_after_the_refusal(board, tools):
    running = board.create(_task("task-run", "goal:p:dev:g-1"))
    victim = board.create(_task("task-victim", "goal:p:dev:g-2", owner="planner"))
    board.transition(victim.id, TaskState.NEEDS_ATTENTION, f"run:{victim.id}", "model stopped")
    with bind_task(running.id), pytest.raises(Denied):
        _call(
            tools,
            "delegate_task",
            **DELEGATE,
            trigger_event_id=retry_trigger(victim),
            correlation_id="c",
        )

    ended, new = board.retry(victim.id, f"operator:alice:retry:{victim.id}")

    assert ended.state is TaskState.ENDED
    assert new.trigger_event_id == retry_trigger(victim)


def test_the_tool_descriptions_tell_the_model_the_retry_form_is_not_its_to_use(tools):
    for name in ("create_research_task", "delegate_task"):
        assert f"contain {RETRY_MARK!r}: those forms are reserved" in tools[name].description


def test_an_ordinary_model_trigger_still_creates_the_task(board, tools):
    running = board.create(_task("task-run", "goal:p:dev:g-1"))

    with bind_task(running.id):
        out = _call(
            tools, "delegate_task", **DELEGATE, trigger_event_id="ev-new", correlation_id="c"
        )

    assert out["reused"] is False
    assert board.get(out["task_id"]).trigger_event_id == "ev-new"
