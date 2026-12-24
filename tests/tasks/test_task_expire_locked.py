"""The deadline check of every tick while another program holds the task board's database."""

import sqlite3

import pytest

from growbridge.archive.db import is_busy
from growbridge.workflow.states import TaskState


@pytest.fixture
def lock(db):
    """``lock()`` takes the write lock as another program would; returns the release."""
    db.never_wait()
    held = []

    def take():
        held.append(sqlite3.connect(db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


def test_with_no_task_due_the_check_only_reads(board, make_task, clock, db, lock):
    board.create(make_task("open"))
    board.create(make_task("later", deadline=clock.now() + 60))
    lock()

    assert board.expire(clock.now()) == ()
    assert db.locked_since is None  # it did not even meet the lock


def test_a_due_task_expires_once_after_the_lock(board, make_task, clock, lock):
    board.create(make_task("due", deadline=clock.now() - 1))
    release = lock()

    with pytest.raises(sqlite3.OperationalError) as caught:
        board.expire(clock.now())

    assert is_busy(caught.value) and board.get("due").state is TaskState.IN_PROGRESS
    release()
    assert [task.id for task in board.expire(clock.now())] == ["due"]
    assert board.expire(clock.now()) == ()
