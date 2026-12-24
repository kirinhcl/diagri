"""A model run while another program holds a database it writes to: nothing starts that could not be
recorded, and what was paid for or has happened is stored once, in order, after the lock."""

import asyncio
import sqlite3
from dataclasses import replace

import pytest
from dispatch_env import Env
from dispatch_helpers import call
from literature_support import FakeWeb, literature_deps

from growbridge.agents.budget import CallBudget, PatientBudget
from growbridge.agents.conversation import ConversationLog
from growbridge.agents.dispatch import Dispatcher
from growbridge.archive.db import Database
from growbridge.archive.models import Budget
from growbridge.config import RoleModel
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.workflow.states import TaskState

TEST_SECONDS = 30.0
STATE_TOOL = "get_project_state"
SECRET = "the lettuce liked the light"


class Client(ScriptedClient):
    """``during[n]`` runs while the model works on its answer number n (from 1)."""

    def __init__(self, replies, during=None):
        super().__init__(replies)
        self.during = during or {}

    async def create(self, **request):
        reply = await super().create(**request)
        if (action := self.during.get(len(self.requests))) is not None:
            action()
        return reply


class Rig:
    """Workflow, agents and compute in files of their own, as the runtime has them."""

    def __init__(self, tmp_path):
        self.clock = FakeClock()
        names = ("workflow", "agents", "compute")
        self.dbs = {name: Database(tmp_path / f"{name}.sqlite3") for name in names}
        self.agents, self.workflow = self.dbs["agents"], self.dbs["workflow"]
        control = FakeControl(self.clock)
        self.env = Env(self.workflow, self.clock, control, tmp_path / "work", tmp_path / "archive")
        self.budget = CallBudget(self.agents, self.clock)
        self.budget.set(self.env.project_id, Budget(max_calls=20, max_cost=50.0))
        self.log = ConversationLog(self.agents, self.clock)
        self.ran = []  # the tools that ran, by name
        self.held = {}
        for db in self.dbs.values():
            db.never_wait(self.clock.monotonic)

    def lock(self, name: str) -> None:
        self.held[name] = sqlite3.connect(self.dbs[name].path, isolation_level=None)
        self.held[name].execute("BEGIN IMMEDIATE")

    def free(self) -> None:
        for connection in self.held.values():
            connection.close()  # rolls back
        self.held.clear()

    def close(self) -> None:
        self.free()
        for db in self.dbs.values():
            db.close()

    def noted(self, tools, during=None):
        """``tools`` with every call that reaches a handler noted; ``during`` runs in it."""

        def noting(tool):
            def handler(args):
                self.ran.append(tool.name)
                if during is not None:
                    during()
                return tool.handler(args)

            return replace(tool, handler=handler)

        return {role: [noting(tool) for tool in listed] for role, listed in tools.items()}

    def dispatcher(self, client, *, tools=None, prepare=None, roles=None) -> Dispatcher:
        env = self.env
        return Dispatcher(
            client,
            roles or env.roles,
            self.noted(env.tools()) if tools is None else tools,
            env.tasks,
            PatientBudget(self.budget),
            self.clock,
            self.agents,
            conversation=self.log,
            archive=env.archive,
            prepare=prepare,
            tool_databases=(self.dbs["compute"],),
        )

    def entries(self) -> list[tuple[str, str]]:
        return [(e.kind, e.text) for e in self.log.entries(self.env.project_id)]

    def used(self) -> tuple[int, float]:
        usage = self.budget.usage(self.env.project_id)
        return usage.used_calls, usage.used_cost

    def claims(self) -> list[str]:
        rows = self.agents.query("SELECT trigger_event_id FROM dispatch_claims")
        return [row[0] for row in rows]

    def follow_ups(self) -> list:
        tasks = self.env.tasks.list(self.env.project_id)
        return [t for t in tasks if t.trigger_event_id.startswith("followup:")]


@pytest.fixture
def rig(tmp_path):
    made = Rig(tmp_path)
    yield made
    made.close()


async def asleep(rig, name: str) -> None:
    """Until the run has met the lock on ``name``, and a while longer: it stays there."""
    async with asyncio.timeout(TEST_SECONDS):
        while rig.dbs[name].locked_since is None:
            await asyncio.sleep(0)
        await asyncio.sleep(0.6)  # more than two tries
    for db in rig.dbs.values():
        assert db.depth == 0


async def done(running):
    async with asyncio.timeout(TEST_SECONDS):
        return await running


def asks_state(rig):
    question = tool_reply(call(STATE_TOOL, project_id=rig.env.project_id))
    return question.model_copy(update={"text": SECRET})


async def cost_without_a_lock(folder) -> float:
    other = Rig(folder)
    try:
        other.env.task("orchestrator")
        client = Client([asks_state(other), text_reply("done")])
        await other.dispatcher(client).run_task("task-ev-1")
        assert other.entries() == ONE_TOOL_RUN
        return other.used()[1]
    finally:
        other.close()


ONE_TOOL_RUN = [("reply", SECRET), ("tool", STATE_TOOL), ("reply", "done"), ("status", "done")]


@pytest.mark.parametrize(
    "name, answer",
    [("agents", 1), ("agents", 2), ("workflow", 1), ("workflow", 2), ("compute", 1)],
)
async def test_a_lock_after_an_answer_loses_and_repeats_nothing(rig, name, answer, tmp_path):
    (tmp_path / "free").mkdir()
    cost = await cost_without_a_lock(tmp_path / "free")
    rig.env.task("orchestrator")
    client = Client([asks_state(rig), text_reply("done")], {answer: lambda: rig.lock(name)})
    running = asyncio.create_task(rig.dispatcher(client).run_task("task-ev-1"))
    await asleep(rig, name)
    assert not running.done() and rig.ran == [STATE_TOOL] * (answer - 1)
    rig.free()

    run = await done(running)

    assert run.stop_reason == "end_turn" and len(client.requests) == 2
    assert rig.used() == (2, pytest.approx(cost)) and cost > 0
    assert rig.entries() == ONE_TOOL_RUN and rig.ran == [STATE_TOOL]
    assert rig.env.tasks.get("task-ev-1").state is TaskState.DONE


async def test_a_delegated_task_ends_once_with_one_follow_up(rig):
    parent = rig.env.task("orchestrator", "ev-goal")
    planning = rig.env.task("planner", "ev-plan", parent_task_id=parent.id)
    client = Client([text_reply("which crop?")], {1: lambda: rig.lock("workflow")})
    running = asyncio.create_task(rig.dispatcher(client).run_task(planning.id))
    await asleep(rig, "workflow")
    assert rig.follow_ups() == []
    rig.free()

    await done(running)

    events = rig.workflow.query("SELECT state FROM task_events WHERE task_id = ?", (planning.id,))
    assert [row[0] for row in events] == [TaskState.NEEDS_ATTENTION.value]
    assert len(rig.follow_ups()) == 1
    assert rig.entries()[-2:] == [("status", "needs_attention"), ("status", "follow_up")]


# --- before anything was paid for ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["agents", "workflow"])
async def test_a_run_does_not_start_during_a_lock(rig, name):
    """The lock comes while the run reads: neither a claim nor a deadline is left behind."""
    task = rig.env.task("literature")
    taken = []

    async def prepare(_task):
        if not taken:
            taken.append(rig.lock(name))
        return lambda _claimed: {}

    client = Client([text_reply("nothing found")])
    roles = {**rig.env.roles, "literature": RoleModel(max_seconds=600)}
    dispatcher = rig.dispatcher(client, prepare=prepare, roles=roles)

    assert await dispatcher.run_task(task.id) is None

    assert client.requests == [] and rig.claims() == [] and rig.used() == (0, 0.0)
    assert rig.env.tasks.get(task.id) == task and task.deadline is None
    rig.free()
    assert await dispatcher.run_task(task.id) is not None
    assert len(client.requests) == 1 and rig.claims() == [task.trigger_event_id]
    assert rig.env.tasks.get(task.id).deadline is not None


async def test_a_lock_right_after_the_claim_waits_for_the_first_call(rig):
    task = rig.env.task("orchestrator")
    client = Client([text_reply("done")])
    dispatcher = rig.dispatcher(client)
    message_for = dispatcher.message_for

    def locked_then(*args):
        rig.lock("agents")
        return message_for(*args)

    dispatcher.message_for = locked_then
    running = asyncio.create_task(dispatcher.run_task(task.id))
    await asleep(rig, "agents")
    assert client.requests == []
    rig.free()

    await done(running)

    assert len(client.requests) == 1 and rig.used()[0] == 1
    assert rig.env.tasks.get(task.id).state is TaskState.DONE


# --- tools ---------------------------------------------------------------------------------------


async def test_a_tool_that_meets_the_lock_is_not_run_again(rig):
    rig.env.task("orchestrator")

    def writes():
        rig.lock("agents")
        rig.budget.charge(rig.env.project_id, 1.0)

    client = Client([asks_state(rig), text_reply("done")])
    tools = rig.noted(rig.env.tools(), writes)
    running = asyncio.create_task(rig.dispatcher(client, tools=tools).run_task("task-ev-1"))
    await asleep(rig, "agents")
    rig.free()

    run = await done(running)

    assert rig.ran == [STATE_TOOL] and [t.is_error for t in run.tool_calls] == [True]
    [result] = client.requests[1]["messages"][-1]["content"]
    assert result["is_error"] and "OperationalError" in result["content"]
    assert rig.entries() == ONE_TOOL_RUN


async def test_the_time_limit_is_judged_after_the_wait(rig):
    task = rig.env.task("literature")
    client = Client(
        [tool_reply(call("query_evidence")), text_reply("done")], {1: lambda: rig.lock("compute")}
    )
    roles = {**rig.env.roles, "literature": RoleModel(max_seconds=60)}
    running = asyncio.create_task(rig.dispatcher(client, roles=roles).run_task(task.id))
    await asleep(rig, "compute")
    rig.clock.advance(61)
    rig.free()

    run = await done(running)

    assert rig.ran == [] and run.stop_reason == "time_limit"
    [(_, refused)] = [(e.kind, e.detail) for e in rig.log.entries(task.project_id)][:1]
    assert "time_limit" in refused["result"]


async def test_the_fee_of_a_web_search_is_charged_once(rig, tmp_path):
    class Web(FakeWeb):
        async def search(self, query):
            rig.lock("agents")
            return await super().search(query)

    web = Web(cost=0.02)
    deps = literature_deps(rig.env, tmp_path, web=web, budget=PatientBudget(rig.budget))
    task = rig.env.task("literature")
    client = Client([tool_reply(call("search_web", query="lettuce")), text_reply("done")])
    dispatcher = rig.dispatcher(client, tools=rig.noted(rig.env.tools(deps)))
    running = asyncio.create_task(dispatcher.run_task(task.id))
    await asleep(rig, "agents")
    first_answer = rig.used()[1]
    rig.free()

    run = await done(running)

    assert web.queries == ["lettuce"] and [t.is_error for t in run.tool_calls] == [False]
    assert rig.used() == (2, pytest.approx(2 * first_answer + 0.02))


# --- a stop during the lock ----------------------------------------------------------------------


@pytest.mark.parametrize("freed", [True, False])
async def test_a_stop_stores_the_paid_answer_or_names_it(rig, caplog, freed):
    rig.env.task("orchestrator")
    client = Client([asks_state(rig)], {1: lambda: rig.lock("agents")})
    running = asyncio.create_task(rig.dispatcher(client).run_task("task-ev-1"))
    await asleep(rig, "agents")
    if freed:
        rig.free()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await done(running)

    rig.free()
    lost = [r.getMessage() for r in caplog.records if "is lost" in r.getMessage()]
    assert rig.ran == [] and SECRET not in caplog.text
    if freed:
        assert rig.used()[1] > 0 and rig.entries() == [("reply", SECRET)] and lost == []
    else:
        assert rig.used()[1] == 0 and rig.entries() == []
        assert len(lost) == 2 and rig.env.project_id in lost[0] and "task-ev-1" in lost[1]


async def test_a_stop_during_a_tool_keeps_the_answer_and_the_tools_that_ended(rig):
    rig.env.task("orchestrator")
    started = asyncio.Event()

    async def never(_args):
        started.set()
        await asyncio.Event().wait()

    tools = rig.noted(rig.env.tools())
    tools["orchestrator"] = [
        replace(tool, handler=never) if tool.name == "get_task_status" else tool
        for tool in tools["orchestrator"]
    ]
    both = tool_reply(
        call(STATE_TOOL, project_id=rig.env.project_id),
        call("get_task_status", "c2", task_id="task-ev-1"),
    )
    running = asyncio.create_task(rig.dispatcher(Client([both]), tools=tools).run_task("task-ev-1"))
    async with asyncio.timeout(TEST_SECONDS):
        await started.wait()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await done(running)

    assert rig.entries() == [("tool", STATE_TOOL)]


@pytest.mark.parametrize("freed", [True, False])
async def test_a_stop_stores_the_end_of_the_task_whole_or_names_it(rig, caplog, freed):
    parent = rig.env.task("orchestrator", "ev-goal")
    planning = rig.env.task("planner", "ev-plan", parent_task_id=parent.id)
    client = Client([text_reply(SECRET)], {1: lambda: rig.lock("workflow")})
    running = asyncio.create_task(rig.dispatcher(client).run_task(planning.id))
    await asleep(rig, "workflow")
    if freed:
        rig.free()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await done(running)

    rig.free()
    assert SECRET not in caplog.text
    statuses = [text for kind, text in rig.entries() if kind == "status"]
    state = rig.env.tasks.get(planning.id).state
    if freed:
        assert state is TaskState.NEEDS_ATTENTION and len(rig.follow_ups()) == 1
        assert statuses == ["needs_attention", "follow_up"]
    else:
        assert state is TaskState.IN_PROGRESS and rig.follow_ups() == [] and statuses == []
        assert f"the end of task {planning.id}" in caplog.text
