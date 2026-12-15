"""A person settles a task that needs attention: ends it with a reason, or retries it.

A retry ends the task and opens a new one that asks the same question under a trigger no run has
claimed, so the dispatcher runs it (it never runs a claimed trigger again)."""

import pytest

from growbridge.ports import Denied
from growbridge.workflow.states import TaskState as S
from growbridge.workflow.tasks import RETRY_DEADLINE_SECONDS

END = "operator:alice:end:t1"
RETRY = "operator:alice:retry:t1"
NOT_COPIED = {"id", "trigger_event_id", "state", "deadline"}


def waiting(board, make_task, task_id="t1", **fields):
    task = board.create(make_task(task_id, **fields))
    return board.transition(task.id, S.NEEDS_ATTENTION, f"run:{task.id}", "model stopped")


def events(db, task_id):
    rows = db.query(
        "SELECT event_id, state, reason FROM task_events WHERE task_id = ? ORDER BY rowid",
        (task_id,),
    )
    return [tuple(row) for row in rows]


def refused(call) -> Denied:
    with pytest.raises(Denied) as exc:
        call()
    return exc.value


def _in_progress(board, make_task):
    board.create(make_task())


def _needs_review(board, make_task):
    board.create(make_task())
    board.transition("t1", S.NEEDS_REVIEW, "run:t1", "open questions")


def _reconcile(board, make_task):
    board.create(make_task())
    board.transition("t1", S.REMOTE_QUEUED, "job:t1:queued", "submitted")
    board.transition("t1", S.RECONCILE, "job:t1:unsure", "no answer to the submit")


def _done(board, make_task):
    board.create(make_task())
    board.transition("t1", S.DONE, "run:t1", "run finished")


def _ended(board, make_task):
    waiting(board, make_task)
    board.end("t1", "operator:bob:end:t1", "not needed any more")


NOT_WAITING = {
    "in_progress": _in_progress,
    "needs_review": _needs_review,
    "reconcile": _reconcile,
    "done": _done,
    "ended": _ended,
}


# --- end --------------------------------------------------------------------------------------


def test_a_person_ends_a_task_that_needs_attention_with_a_reason(board, make_task, db):
    waiting(board, make_task)

    ended = board.end("t1", END, "keeping the partial results")

    assert ended.state is S.ENDED and board.get("t1").state is S.ENDED
    assert events(db, "t1")[-1] == (END, "ended", "keeping the partial results")


def test_ending_again_with_the_same_event_returns_the_ended_task(board, make_task, db):
    waiting(board, make_task)
    board.end("t1", END, "keeping the partial results")
    before = events(db, "t1")

    again = board.end("t1", END, "keeping the partial results")

    assert again.state is S.ENDED and events(db, "t1") == before


def test_ending_without_a_reason_is_refused_and_changes_nothing(board, make_task, db):
    waiting(board, make_task)
    before = events(db, "t1")

    exc = refused(lambda: board.end("t1", END, "  "))

    assert (exc.code, exc.reason) == ("state", "task_end_needs_reason")
    assert board.get("t1").state is S.NEEDS_ATTENTION and events(db, "t1") == before


@pytest.mark.parametrize("state", NOT_WAITING)
def test_only_a_task_that_needs_attention_is_ended_here(board, make_task, db, state):
    NOT_WAITING[state](board, make_task)
    before = events(db, "t1")

    exc = refused(lambda: board.end("t1", END, "keeping the partial results"))

    assert (exc.code, exc.reason) == ("state", "task_not_needing_attention")
    assert exc.params == {"task_id": "t1", "state": state}
    assert board.get("t1").state.value == state and events(db, "t1") == before


# --- retry ------------------------------------------------------------------------------------


def test_a_retry_ends_the_task_and_opens_a_new_one_with_its_question(board, make_task, db):
    board.create(make_task("lead", owner_role="orchestrator"))
    fields = {
        "parent_task_id": "lead",
        "constraints": ("no pump",),
        "depends_on": ("t0",),
        "input_refs": ("round:r1",),
        "expected_artifacts": ("report",),
        "language": "en",
    }
    first = waiting(board, make_task, **fields)

    old, new = board.retry("t1", RETRY)

    assert old.state is S.ENDED and board.get("t1").state is S.ENDED
    assert new.state is S.IN_PROGRESS and new.id != "t1"
    assert new.model_dump(exclude=NOT_COPIED) == first.model_dump(exclude=NOT_COPIED)
    assert board.get(new.id) == new
    assert board.open_tasks(["research"]) == (new,)
    assert events(db, "t1")[-1] == (RETRY, "ended", f"retried as {new.id}")


def test_the_new_trigger_keeps_the_first_one_and_names_the_task_it_replaces(board, make_task):
    waiting(board, make_task)

    _old, new = board.retry("t1", RETRY)
    board.transition(new.id, S.NEEDS_ATTENTION, f"run:{new.id}", "model stopped again")
    _new, newer = board.retry(new.id, f"operator:alice:retry:{new.id}")

    assert new.trigger_event_id == "trig-t1:retry:t1"
    assert newer.trigger_event_id == f"trig-t1:retry:{new.id}"


def test_a_repeated_retry_returns_the_same_new_task(board, make_task):
    waiting(board, make_task)
    _old, new = board.retry("t1", RETRY)

    again = board.retry("t1", RETRY)
    by_another = board.retry("t1", "operator:root:retry:t1")

    assert again[1] == new and by_another[1] == new
    assert len(board.list("p1")) == 2


@pytest.mark.parametrize("state", NOT_WAITING)
def test_only_a_task_that_needs_attention_is_retried(board, make_task, db, state):
    NOT_WAITING[state](board, make_task)
    before = events(db, "t1")

    exc = refused(lambda: board.retry("t1", RETRY))

    assert (exc.code, exc.reason) == ("state", "task_not_needing_attention")
    assert exc.params == {"task_id": "t1", "state": state}
    assert [task.id for task in board.list("p1")] == ["t1"] and events(db, "t1") == before


def test_a_retried_task_that_had_a_deadline_gets_a_new_one(board, make_task, clock):
    board.create(make_task(deadline=clock.now() - 10))
    (expired,) = board.expire(clock.now())
    assert expired.state is S.NEEDS_ATTENTION

    _old, new = board.retry("t1", RETRY)

    assert new.deadline == clock.now() + RETRY_DEADLINE_SECONDS
    assert board.expire(clock.now()) == ()


def test_a_task_without_a_deadline_is_retried_without_one(board, make_task):
    waiting(board, make_task)

    _old, new = board.retry("t1", RETRY)

    assert new.deadline is None


@pytest.mark.parametrize("project_id", ["p1", "p2"])
def test_a_retry_whose_trigger_is_taken_changes_nothing(board, make_task, db, project_id):
    waiting(board, make_task)
    board.create(make_task("squat", project_id=project_id, trigger_event_id="trig-t1:retry:t1"))
    before = events(db, "t1")

    exc = refused(lambda: board.retry("t1", RETRY))

    assert (exc.code, exc.reason, exc.params) == ("state", "trigger_id_in_use", {})
    assert board.get("t1").state is S.NEEDS_ATTENTION and events(db, "t1") == before


def test_a_task_ended_by_hand_is_not_answered_with_a_task_that_took_its_trigger(board, make_task):
    waiting(board, make_task)
    board.end("t1", END, "not needed any more")
    squat = make_task("squat", question="another question", trigger_event_id="trig-t1:retry:t1")
    board.create(squat)

    exc = refused(lambda: board.retry("t1", RETRY))

    assert (exc.code, exc.reason) == ("state", "trigger_id_in_use")


def test_a_retry_whose_new_task_cannot_be_stored_leaves_the_task_waiting(
    board, make_task, db, monkeypatch
):
    waiting(board, make_task)
    before = events(db, "t1")

    def fails(task):
        raise RuntimeError("disk full")

    monkeypatch.setattr(board, "create", fails)
    with pytest.raises(RuntimeError):
        board.retry("t1", RETRY)

    assert board.get("t1").state is S.NEEDS_ATTENTION and events(db, "t1") == before
