"""A model cannot name a task trigger the system makes itself (``followup:``, ``audit:``,
``goal:``): if it could, it would take that trigger first and the system's own task (the
follow-up of a delegated task, a stage audit, a person's goal) would then be silently lost."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from growbridge.agents.budget import CallBudget
from growbridge.agents.dispatch import Dispatcher
from growbridge.agents.handlers_common import Deps, bind_task
from growbridge.agents.handlers_orchestrator import (
    RESERVED_TRIGGER_PREFIXES,
    build_orchestrator_tools,
)
from growbridge.archive.db import Database
from growbridge.archive.models import Budget, ResearchTask
from growbridge.ports import Denied, StageRuntime
from growbridge.runtime_agents import AUDIT_DAY_SECONDS, schedule_audits
from growbridge.sim.clock import FakeClock
from growbridge.sim.fixtures import make_run_sheet
from growbridge.workflow.states import StageState, TaskState
from growbridge.workflow.tasks import TaskBoard

PROJECT = "project-x"
STAGE = "st1"
BUDGET = Budget(max_calls=10, max_cost=5.0)
CREATE = {"project_id": PROJECT, "owner_role": "planner", "question": "design it"}
DELEGATE = {"project_id": PROJECT, "to_role": "planner", "goal": "design it", "budget": BUDGET}
TOOLS = [("create_research_task", CREATE), ("delegate_task", DELEGATE)]


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "tasks.db")
    yield database
    database.close()


@pytest.fixture
def board(db):
    return TaskBoard(db, FakeClock())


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


def _lead(board: TaskBoard) -> ResearchTask:
    return board.create(
        ResearchTask(
            id="task-lead",
            project_id=PROJECT,
            question="does more light speed up canopy growth?",
            owner_role="orchestrator",
            budget=BUDGET,
            trigger_event_id="goal:project-x:dev:g-1",
            correlation_id="corr-1",
        )
    )


def _call(tools, name: str, **fields):
    tool = tools[name]
    return tool.handler(tool.input_model(**fields))


def _refused(tools, name: str, fields: dict, trigger: str) -> Denied:
    with pytest.raises(Denied) as refused:
        _call(tools, name, **fields, trigger_event_id=trigger, correlation_id="c")
    return refused.value


@pytest.mark.parametrize(("name", "fields"), TOOLS)
@pytest.mark.parametrize(
    "trigger",
    ["followup:task-1", "audit:st1:day1", "audit:st1:end", "goal:project-x:dev:g-2", "a:retry:b"],
)
def test_a_model_trigger_in_a_system_form_is_refused_and_creates_nothing(
    board, tools, name, fields, trigger
):
    lead = _lead(board)

    with bind_task(lead.id):
        refused = _refused(tools, name, fields, trigger)

    assert (refused.code, refused.reason) == ("state", "trigger_id_in_use")
    assert "reserved for the system" in str(refused)
    assert [t.id for t in board.list(PROJECT)] == [lead.id]


async def test_the_follow_up_of_a_delegated_task_is_still_made_after_a_model_tried_its_trigger(
    db, board, tools
):
    lead = _lead(board)
    with bind_task(lead.id):
        out = _call(tools, "delegate_task", **DELEGATE, trigger_event_id="ev-d", correlation_id="c")
        delegated = out["task_id"]
        for name, fields in TOOLS:
            refused = _refused(tools, name, fields, f"followup:{delegated}")
            assert refused.reason == "trigger_id_in_use"

    # the real dispatcher runs the delegated task; with no model for its role it needs
    # attention, and the follow-up carrying that outcome goes back to the orchestrator
    budget = CallBudget(db, board.clock)
    await Dispatcher(None, {}, {}, board, budget, board.clock, db).run_task(delegated)

    assert board.get(delegated).state is TaskState.NEEDS_ATTENTION
    (follow,) = [t for t in board.list(PROJECT) if t.trigger_event_id == f"followup:{delegated}"]
    assert follow.owner_role == "orchestrator"
    assert delegated in follow.question


class _Stages:
    def __init__(self, started_at: float) -> None:
        self.started_at = started_at

    def active_stage(self, include_released: bool = False) -> StageRuntime:
        return StageRuntime(
            stage_id=STAGE,
            experiment_id="e1",
            project_id=PROJECT,
            state=StageState.RUNNING,
            run_sheet=make_run_sheet(duration_seconds=5 * 86400),
            started_at=self.started_at,
            ended_at=None,
        )


def test_a_stage_audit_is_still_scheduled_after_a_model_tried_its_trigger(db, board, tools):
    budget = CallBudget(db, board.clock)
    budget.set(PROJECT, Budget(max_calls=50, max_cost=100.0))
    runtime = SimpleNamespace(
        settings=SimpleNamespace(report_timezone="UTC"),
        workflow=_Stages(board.clock.now()),
        tasks=board,
        budget=budget,
        clock=board.clock,
    )
    lead = _lead(board)
    with bind_task(lead.id):
        for name, fields in TOOLS:
            refused = _refused(tools, name, fields, f"audit:{STAGE}:day1")
            assert refused.reason == "trigger_id_in_use"

    board.clock.wall += AUDIT_DAY_SECONDS + 5

    assert schedule_audits(runtime) == 1
    (audit,) = [t for t in board.list(PROJECT) if t.trigger_event_id == f"audit:{STAGE}:day1"]
    assert audit.owner_role == "auditor"


def test_the_tool_descriptions_name_the_reserved_forms(tools):
    for name, _fields in TOOLS:
        for prefix in RESERVED_TRIGGER_PREFIXES:
            assert repr(prefix) in tools[name].description


@pytest.mark.parametrize("trigger", ["ev-new", "my-followup:1", "goals-1", "audit-check"])
def test_a_trigger_outside_the_reserved_forms_still_creates_the_task(board, tools, trigger):
    lead = _lead(board)

    with bind_task(lead.id):
        out = _call(
            tools, "delegate_task", **DELEGATE, trigger_event_id=trigger, correlation_id="c"
        )

    assert out["reused"] is False
    assert board.get(out["task_id"]).trigger_event_id == trigger
