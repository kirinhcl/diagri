"""A run's long reads (``prepare``) come before its task is claimed: whatever changes meanwhile is
judged after them, and nothing is claimed for a run that never starts."""

import asyncio

import pytest

from growbridge.agents.conversation import ConversationLog
from growbridge.agents.dispatch import Dispatcher
from growbridge.archive.db import Database
from growbridge.config import RoleModel
from growbridge.sim.llm import ScriptedClient, text_reply
from growbridge.workflow.states import TaskState

TEST_SECONDS = 5.0


class Preparing:
    """A ``prepare`` hook that waits until the test lets it go on."""

    def __init__(self):
        self.asked: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.decisions: list[str] = []

    async def __call__(self, task):
        self.asked.append(task.id)
        self.entered.set()
        await self.release.wait()
        return lambda _task: {"decisions": list(self.decisions)}


@pytest.fixture
def client():
    return ScriptedClient([text_reply("first"), text_reply("second")])


@pytest.fixture
def conversation(tmp_path, clock):
    database = Database(tmp_path / "conversation.db")
    yield ConversationLog(database, clock)
    database.close()


@pytest.fixture
def dispatcher(env, client, conversation):
    return Dispatcher(
        client,
        {"orchestrator": RoleModel(), "planner": RoleModel()},
        env.tools(),
        env.tasks,
        env.budget,
        env.clock,
        env.db,
        context=lambda _task: pytest.fail("the prepared context was not used"),
        conversation=conversation,
        prepare=Preparing(),
    )


def _claims(env) -> list[tuple[str, str]]:
    rows = env.db.query("SELECT trigger_event_id, task_id FROM dispatch_claims")
    return [(row["trigger_event_id"], row["task_id"]) for row in rows]


async def _preparing(dispatcher, task_id: str) -> asyncio.Task:
    running = asyncio.create_task(dispatcher.run_task(task_id))
    await asyncio.wait_for(dispatcher.prepare.entered.wait(), TEST_SECONDS)
    return running


async def _finish(dispatcher, running):
    dispatcher.prepare.release.set()
    return await asyncio.wait_for(running, TEST_SECONDS)


async def test_a_task_closed_meanwhile_is_not_run(env, dispatcher, client):
    task = env.task("planner")
    running = await _preparing(dispatcher, task.id)
    env.tasks.transition(task.id, TaskState.NEEDS_ATTENTION, "ev-closed", "closed by a person")

    assert await _finish(dispatcher, running) is None
    assert client.requests == [] and _claims(env) == []


async def test_a_task_past_its_deadline_meanwhile_is_not_run(env, dispatcher, client):
    task = env.task("planner", deadline=env.clock.now() + 1)
    running = await _preparing(dispatcher, task.id)
    env.clock.advance(2)
    env.tasks.expire(env.clock.now())  # the tick does this

    assert await _finish(dispatcher, running) is None
    assert client.requests == [] and _claims(env) == []


async def test_a_trigger_claimed_meanwhile_is_not_run_again(env, dispatcher, client):
    task = env.task("planner")
    running = await _preparing(dispatcher, task.id)
    other = env.dispatcher(ScriptedClient([text_reply("the other run")]))
    await other.run_task(task.id)
    claims = _claims(env)

    assert await _finish(dispatcher, running) is None
    assert client.requests == [] and _claims(env) == claims


async def test_a_task_that_cannot_be_claimed_prepares_nothing(env, dispatcher, client):
    task = env.task("planner")
    dispatcher.prepare.release.set()
    assert await dispatcher.run_task(task.id) is not None
    waiting = env.task("planner", "ev-2")
    env.tasks.transition(waiting.id, TaskState.NEEDS_ATTENTION, "ev-closed", "closed")

    for task_id in (waiting.id, "task-nowhere"):
        assert await dispatcher.run_task(task_id) is None

    assert dispatcher.prepare.asked == [task.id] and len(client.requests) == 1


async def test_a_claimed_task_moved_back_to_in_progress_prepares_nothing(env, dispatcher):
    task = env.task("planner")
    dispatcher.prepare.release.set()
    await dispatcher.run_task(task.id)
    env.tasks.transition(task.id, TaskState.IN_PROGRESS, "ev-back", "try again")

    assert await dispatcher.run_task(task.id) is None
    assert dispatcher.prepare.asked == [task.id]


async def test_a_cancelled_preparation_claims_nothing_and_the_next_run_goes_on(
    env, dispatcher, client
):
    task = env.task("planner")
    running = await _preparing(dispatcher, task.id)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert _claims(env) == [] and client.requests == []

    dispatcher.prepare.release.set()
    assert await dispatcher.run_task(task.id) is not None
    assert len(client.requests) == 1


async def test_what_is_recorded_meanwhile_is_in_the_message(env, dispatcher, client, conversation):
    task = env.task("orchestrator")
    running = await _preparing(dispatcher, task.id)
    conversation.add(env.project_id, "operator", "message", "the fan is loud")
    dispatcher.prepare.decisions.append("stop the round")

    assert await _finish(dispatcher, running) is not None
    message = client.requests[0]["messages"][0]["content"]
    assert "the fan is loud" in message and "stop the round" in message
