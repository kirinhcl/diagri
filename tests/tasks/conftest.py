import pytest
from tasks_support import build_task

from growbridge.archive.db import Database
from growbridge.sim.clock import FakeClock
from growbridge.workflow.tasks import TaskBoard


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "tasks.db")
    yield database
    database.close()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def board(db, clock):
    return TaskBoard(db, clock)


@pytest.fixture
def make_task():
    return build_task
