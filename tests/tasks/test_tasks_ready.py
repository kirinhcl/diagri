from conftest import build_task

from growbridge.workflow.states import TaskState
from growbridge.workflow.tasks import ENDED_STATES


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
