from tasks_support import build_task

from growbridge.workflow.states import TaskState
from growbridge.workflow.tasks import ENDED_STATES, Waiting


def test_a_task_waits_until_its_dependency_has_ended(board):
    board.create(build_task("lit", owner_role="literature"))
    board.create(build_task("plan", owner_role="planner", depends_on=("lit",)))

    assert [t.id for t in board.ready_tasks({"literature", "planner"})] == ["lit"]

    board.transition("lit", TaskState.NEEDS_ATTENTION, "ev-attn", "no sources")

    assert [t.id for t in board.ready_tasks({"planner"})] == ["plan"]


def test_a_task_without_dependencies_is_ready_like_open_tasks(board):
    board.create(build_task("t1", owner_role="planner"))
    board.create(build_task("t2", owner_role="researcher"))

    assert board.ready_tasks({"planner", "researcher"}) == board.open_tasks(
        {"planner", "researcher"}
    )


def test_every_dependency_must_have_ended(board):
    board.create(build_task("a", owner_role="literature"))
    board.create(build_task("b", owner_role="literature"))
    board.create(build_task("plan", owner_role="planner", depends_on=("a", "b")))
    board.transition("a", TaskState.DONE, "ev-a", "done")

    assert board.ready_tasks({"planner"}) == ()

    board.transition("b", TaskState.DONE, "ev-b", "done")

    assert [t.id for t in board.ready_tasks({"planner"})] == ["plan"]


def test_a_task_waits_on_an_unknown_dependency(board):
    board.create(build_task("plan", owner_role="planner", depends_on=("ghost",)))

    assert board.ready_tasks({"planner"}) == ()


def test_the_ended_states_are_the_four_that_release_a_dependent():
    assert ENDED_STATES == {
        TaskState.NEEDS_ATTENTION,
        TaskState.NEEDS_REVIEW,
        TaskState.DONE,
        TaskState.ENDED,
    }


def test_waiting_for_lists_unended_dependencies_in_order(board):
    board.create(build_task("a", owner_role="literature", deadline=1000.0))
    board.create(build_task("b", owner_role="literature"))
    board.create(build_task("c", owner_role="literature"))
    plan = board.create(build_task("plan", owner_role="planner", depends_on=("c", "a", "b")))
    board.transition("b", TaskState.DONE, "ev-b", "done")
    board.transition("c", TaskState.REMOTE_QUEUED, "ev-c1", "queued")
    board.transition("c", TaskState.COMPUTING, "ev-c2", "computing")

    assert board.waiting_for([plan])[plan.id] == (
        Waiting("c", "literature", "computing", None),
        Waiting("a", "literature", "in_progress", 1000.0),
    )


def test_waiting_for_names_a_missing_dependency_by_id_only(board):
    plan = board.create(build_task("plan", owner_role="planner", depends_on=("gone",)))

    assert board.waiting_for([plan])[plan.id] == (Waiting("gone", None, None, None),)


def test_a_task_that_is_not_in_progress_waits_for_nothing(board):
    board.create(build_task("a", owner_role="literature"))
    board.create(build_task("plan", owner_role="planner", depends_on=("a",)))
    board.transition("plan", TaskState.NEEDS_ATTENTION, "ev-attn", "stopped")

    plan = board.get("plan")
    assert board.waiting_for([plan]) == {"plan": ()}


def test_ready_tasks_and_waiting_for_agree(board):
    board.create(build_task("a", owner_role="literature"))
    board.create(build_task("b", owner_role="literature"))
    board.create(build_task("p1", owner_role="planner", depends_on=("a",)))
    board.create(build_task("p2", owner_role="planner", depends_on=("b",)))
    board.create(build_task("p3", owner_role="planner"))
    board.transition("b", TaskState.DONE, "ev-b", "done")
    roles = {"literature", "planner"}

    open_ = board.open_tasks(roles)
    waiting = board.waiting_for(open_)

    assert board.ready_tasks(roles) == tuple(t for t in open_ if not waiting[t.id])
    assert [t.id for t in board.ready_tasks(roles)] == ["a", "p2", "p3"]


def test_a_deadline_is_started_once_and_kept(board):
    board.create(build_task("lit", owner_role="literature"))

    started = board.start_deadline("lit", 5000.0)
    again = board.start_deadline("lit", 9000.0)

    assert started.deadline == 5000.0 and again.deadline == 5000.0
    assert board.get("lit").deadline == 5000.0
    assert board.expire(5001.0)[0].id == "lit"


def test_a_task_with_its_own_deadline_keeps_it(board):
    board.create(build_task("retry", owner_role="literature", deadline=86400.0))

    assert board.start_deadline("retry", 5000.0).deadline == 86400.0
