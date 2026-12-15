"""A ``task_deadline`` alert closes once its task no longer waits on a person (``runtime_alerts``).

The tick moves a task still open at its deadline to needs-attention and raises the warning; the
same tick step closes it once the task has moved on. Tasks, alerts and the dispatcher's claims sit
in databases of their own, as on a host.
"""

import sqlite3
from itertools import count
from types import SimpleNamespace

import pytest
from dispatch_helpers import make_task

from growbridge.agents.budget import CallBudget
from growbridge.agents.dispatch import Dispatcher
from growbridge.archive.db import Database
from growbridge.archive.models import Budget
from growbridge.config import RoleModel
from growbridge.observer.alerts import AlertBook
from growbridge.runtime_alerts import expire_tasks
from growbridge.sim.clock import FakeClock
from growbridge.workflow.states import TaskState
from growbridge.workflow.tasks import TaskBoard

PROJECT = "p1"
AUDIT = "auditor"  # the only role whose tasks have a deadline (an audit's, a day)
_EVENTS = count(1)


@pytest.fixture
def dbs(tmp_path):
    opened = {
        name: Database(tmp_path / f"{name}.db") for name in ("workflow", "observer", "agents")
    }
    yield opened
    for database in opened.values():
        database.close()


def rig(dbs, clock=None):
    """The parts of the runtime the tick's task step uses, on the given databases."""
    clock = clock or FakeClock()
    book = AlertBook(dbs["observer"], clock)

    def resolve_alert(kind, key, scope=None):
        # Runtime.resolve_alert's contract: never raises, False when not stored
        try:
            book.resolve(kind, key, scope)
        except Exception:
            return False
        return True

    return SimpleNamespace(
        tasks=TaskBoard(dbs["workflow"], clock),
        book=book,
        clock=clock,
        agents_db=dbs["agents"],
        alert=lambda kind, key, message, severity="critical", scope=None, **fields: (
            book.raise_alert(kind, key, severity, message, scope, **fields)
        ),
        resolve_alert=resolve_alert,
    )


def open_alerts(runtime):
    return {(alert.kind, alert.key) for alert in runtime.book.open()}


def overdue(runtime, event="audit:st1:day-1", owner=AUDIT):
    """A task still open at its deadline: the tick hands it to a person with a warning."""
    deadline = runtime.clock.now() + 3600
    task = runtime.tasks.create(make_task(owner, event, project_id=PROJECT, deadline=deadline))
    runtime.clock.wall = deadline + 1
    expire_tasks(runtime)
    assert ("task_deadline", task.id) in open_alerts(runtime)
    return runtime.tasks.get(task.id)


def person_moves(runtime, task, state, reason="looked at the audit"):
    runtime.clock.wall += 60  # a person acts some time after the deadline
    runtime.tasks.transition(task.id, state, f"person-{next(_EVENTS)}", reason)


class StopsDuringTheCall:
    """The process stops during the model call: not an Exception, so it escapes the run after
    the dispatcher claimed the trigger, and the task stays in progress (a crash, a restart)."""

    async def create(self, **_request):
        raise KeyboardInterrupt


async def claimed_then_stopped(runtime, task, config=None):
    """The dispatcher claimed the task's trigger and the process stopped during the run."""
    budget = CallBudget(runtime.agents_db, runtime.clock)
    budget.set(PROJECT, Budget(max_calls=10, max_cost=5.0))
    role = task.owner_role
    dispatcher = Dispatcher(
        StopsDuringTheCall(),
        {role: config or RoleModel()},
        {role: []},
        runtime.tasks,
        budget,
        runtime.clock,
        runtime.agents_db,
    )
    with pytest.raises(KeyboardInterrupt):
        await dispatcher.run_task(task.id)
    assert runtime.tasks.get(task.id).state is TaskState.IN_PROGRESS


def test_a_deadline_alert_stays_open_while_its_task_waits_in_needs_attention(dbs):
    runtime = rig(dbs)
    task = overdue(runtime)

    runtime.clock.wall += 60
    expire_tasks(runtime)

    assert open_alerts(runtime) == {("task_deadline", task.id)}


def test_a_deadline_alert_closes_once_a_person_ends_the_task(dbs):
    runtime = rig(dbs)
    task = overdue(runtime)

    person_moves(runtime, task, TaskState.ENDED, "the next day's audit covers it")
    expire_tasks(runtime)

    assert open_alerts(runtime) == set()


def test_a_deadline_alert_closes_once_a_person_retries_the_task(dbs):
    """``POST /wb/tasks/{id}/retry``: the overdue task ends and a copy that can run takes over."""
    runtime = rig(dbs)
    task = overdue(runtime)

    runtime.clock.wall += 60
    _ended, retry = runtime.tasks.retry(task.id, f"person-{next(_EVENTS)}")
    expire_tasks(runtime)

    assert open_alerts(runtime) == set()
    assert runtime.tasks.get(retry.id).state is TaskState.IN_PROGRESS


def test_a_retry_that_passes_its_own_deadline_raises_an_alert_of_its_own(dbs):
    runtime = rig(dbs)
    task = overdue(runtime)
    _ended, retry = runtime.tasks.retry(task.id, f"person-{next(_EVENTS)}")

    runtime.clock.wall = retry.deadline + 1
    expire_tasks(runtime)

    assert open_alerts(runtime) == {("task_deadline", retry.id)}
    assert runtime.tasks.get(retry.id).state is TaskState.NEEDS_ATTENTION


def test_a_deadline_alert_closes_once_a_person_moves_the_task_back_to_run(dbs):
    """Never claimed (model roles were off), so the dispatcher runs it once it is back in
    progress. No dispatcher ever ran on this host: the claims are read without one."""
    runtime = rig(dbs)
    task = overdue(runtime)

    person_moves(runtime, task, TaskState.IN_PROGRESS)
    expire_tasks(runtime)
    runtime.clock.wall += 60
    expire_tasks(runtime)  # still past its deadline, but a task passes it only once

    assert runtime.tasks.get(task.id).state is TaskState.IN_PROGRESS
    assert open_alerts(runtime) == set()


@pytest.mark.parametrize("state", [TaskState.DONE, TaskState.NEEDS_REVIEW, TaskState.REMOTE_QUEUED])
def test_a_deadline_alert_closes_once_the_task_moved_back_has_moved_on(dbs, state):
    """Its run finished, or handed it to review or to a remote job, before the tick looked."""
    runtime = rig(dbs)
    task = overdue(runtime)
    person_moves(runtime, task, TaskState.IN_PROGRESS)
    runtime.tasks.transition(task.id, state, f"run-{next(_EVENTS)}", "the run ended")

    expire_tasks(runtime)

    assert open_alerts(runtime) == set()


async def test_a_deadline_alert_stays_open_when_the_task_is_moved_back_but_cannot_run_again(dbs):
    """The dispatcher runs a task once per trigger, and a task passes its deadline only once:
    moved back, this one would sit in progress with nothing left to say so."""
    runtime = rig(dbs)
    deadline = runtime.clock.now() + 3600
    task = runtime.tasks.create(
        make_task(AUDIT, "audit:st1:day-1", project_id=PROJECT, deadline=deadline)
    )
    await claimed_then_stopped(runtime, task)
    runtime.clock.wall = deadline + 1
    expire_tasks(runtime)

    person_moves(runtime, task, TaskState.IN_PROGRESS)
    expire_tasks(runtime)

    assert open_alerts(runtime) == {("task_deadline", task.id)}


def test_a_deadline_alert_left_open_across_a_restart_closes_on_the_first_tick(dbs):
    before = rig(dbs)
    task = overdue(before)
    person_moves(before, task, TaskState.ENDED, "the next day's audit covers it")

    after = rig(dbs, FakeClock(before.clock.now() + 60))  # a new process on the same data
    expire_tasks(after)

    assert open_alerts(after) == set()


def test_an_alert_whose_task_cannot_be_read_stays_open_and_the_others_are_still_checked(dbs):
    runtime = rig(dbs)
    params = {"task_id": "task-gone", "project_id": PROJECT, "role": AUDIT}
    scope = ("project", PROJECT)
    runtime.alert(  # the oldest open alert, so it is checked first
        "task_deadline",
        "task-gone",
        "overdue",
        "warning",
        scope,
        code="task_deadline",
        params=params,
    )
    ended = overdue(runtime)
    person_moves(runtime, ended, TaskState.ENDED, "the next day's audit covers it")
    deadline = runtime.clock.now() + 60
    late = runtime.tasks.create(
        make_task(AUDIT, "audit:st1:day-2", project_id=PROJECT, deadline=deadline)
    )
    runtime.clock.wall = deadline + 1

    expire_tasks(runtime)

    assert runtime.tasks.get(late.id).state is TaskState.NEEDS_ATTENTION
    assert open_alerts(runtime) == {("task_deadline", "task-gone"), ("task_deadline", late.id)}


def test_tasks_still_expire_when_the_open_alerts_cannot_be_read(dbs, monkeypatch):
    runtime = rig(dbs)
    deadline = runtime.clock.now() + 60
    task = runtime.tasks.create(
        make_task(AUDIT, "audit:st1:day-1", project_id=PROJECT, deadline=deadline)
    )
    runtime.clock.wall = deadline + 1

    def unreadable():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runtime.book, "open", unreadable)
    expire_tasks(runtime)
    monkeypatch.undo()

    assert runtime.tasks.get(task.id).state is TaskState.NEEDS_ATTENTION
    assert open_alerts(runtime) == {("task_deadline", task.id)}


def test_only_the_deadline_alert_of_an_ended_task_closes_in_the_tick(dbs):
    """The agent_task alert of the same task is the model loop's to close."""
    runtime = rig(dbs)
    task = overdue(runtime, owner="planner", event="ev-plan")
    params = {"task_id": task.id, "project_id": PROJECT, "role": "planner"}
    scope = ("project", PROJECT)
    runtime.alert(
        "agent_task", task.id, "failed", "critical", scope, code="agent_task_failed", params=params
    )

    person_moves(runtime, task, TaskState.ENDED, "keeping the partial results")
    expire_tasks(runtime)

    assert open_alerts(runtime) == {("agent_task", task.id)}


async def test_a_stuck_literature_task_is_handed_to_a_person_and_frees_its_dependent(dbs):
    runtime = rig(dbs)
    lit = runtime.tasks.create(make_task("literature", "ev-lit", project_id=PROJECT))
    plan = runtime.tasks.create(
        make_task("planner", "ev-plan", project_id=PROJECT, depends_on=(lit.id,))
    )
    claimed_at = runtime.clock.now()
    await claimed_then_stopped(runtime, lit, RoleModel(max_seconds=600))
    deadline = runtime.tasks.get(lit.id).deadline
    assert deadline == claimed_at + 600 + 3000
    assert runtime.tasks.ready_tasks({"planner"}) == ()

    runtime.clock.wall = deadline + 1
    expire_tasks(runtime)

    assert runtime.tasks.get(lit.id).state is TaskState.NEEDS_ATTENTION
    assert ("task_deadline", lit.id) in open_alerts(runtime)
    assert [t.id for t in runtime.tasks.ready_tasks({"planner"})] == [plan.id]
