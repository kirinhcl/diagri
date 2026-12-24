import asyncio
import sqlite3
import time

import pytest

from growbridge.agents.budget import CallBudget
from growbridge.agents.llm import ModelReply, ToolCall
from growbridge.archive.models import Budget
from growbridge.config import RoleModel
from growbridge.guide.advisor import GuideAdvisor
from growbridge.guide.draft_tool import DRAFT_TOOL
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

TEST_SECONDS = 30.0


@pytest.fixture
def budget(db, clock):
    return CallBudget(db, clock)


def _draft_reply():
    return tool_reply(ToolCall(id="t1", name="draft", input={"hypothesis": "H."}))


class SlowClient:
    async def create(self, **_kwargs) -> ModelReply:
        await asyncio.sleep(5)
        raise AssertionError("unreachable")


class FailingClient:
    async def create(self, **_kwargs) -> ModelReply:
        raise ConnectionError("secret request content")


async def test_a_call_reserves_and_charges(budget):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    client = ScriptedClient([_draft_reply()])

    asked = await GuideAdvisor(client, budget).ask("p1", "{}", DRAFT_TOOL)

    assert asked.ok and asked.tool_input == {"hypothesis": "H."}
    assert asked.stop_reason == "tool_use" and asked.input_tokens == 10 and asked.cost > 0
    assert client.requests[0]["effort"] == "low" and client.requests[0]["max_tokens"] == 8192
    assert client.requests[0]["tools"] == [DRAFT_TOOL]
    usage = budget.usage("p1")
    assert usage.used_calls == 1 and usage.used_cost == pytest.approx(asked.cost)


async def test_a_cost_that_meets_a_lock_is_charged_once_after_it(budget, db):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    db.never_wait()
    blocker = sqlite3.connect(db.path, isolation_level=None)

    class LocksMeanwhile(ScriptedClient):
        async def create(self, **request) -> ModelReply:
            blocker.execute("BEGIN IMMEDIATE")
            return await super().create(**request)

    advisor = GuideAdvisor(LocksMeanwhile([_draft_reply()]), budget)
    asking = asyncio.create_task(advisor.ask("p1", "{}", DRAFT_TOOL))
    try:
        async with asyncio.timeout(TEST_SECONDS):
            while db.locked_since is None:
                await asyncio.sleep(0)
            assert not asking.done() and budget.usage("p1").used_cost == 0
            blocker.close()  # rolls back
            asked = await asking
    finally:
        blocker.close()

    usage = budget.usage("p1")
    assert asked.ok and usage.used_calls == 1
    assert usage.used_cost == pytest.approx(asked.cost) and asked.cost > 0


async def test_a_lock_before_the_call_fails_at_once_and_costs_nothing(budget, db):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    db.never_wait()
    client = ScriptedClient([_draft_reply()])
    blocker = sqlite3.connect(db.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await GuideAdvisor(client, budget).ask("p1", "{}", DRAFT_TOOL)
    finally:
        blocker.close()

    assert client.requests == [] and budget.usage("p1").used_calls == 0


async def test_no_budget_means_no_call(budget):
    client = ScriptedClient([_draft_reply()])
    asked = await GuideAdvisor(client, budget).ask("p1", "{}", DRAFT_TOOL)
    assert not asked.ok and asked.reason == "budget_not_set"
    assert client.requests == []


async def test_exhausted_budget_means_no_call(budget):
    budget.set("p1", Budget(max_calls=1, max_cost=1.0))
    budget.reserve("p1")
    client = ScriptedClient([_draft_reply()])
    asked = await GuideAdvisor(client, budget).ask("p1", "{}", DRAFT_TOOL)
    assert not asked.ok and asked.reason == "budget_calls_exhausted"
    assert client.requests == []


async def test_slow_model_times_out_without_blocking(budget):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    started = time.monotonic()
    asked = await GuideAdvisor(SlowClient(), budget, timeout=0.05).ask("p1", "{}", DRAFT_TOOL)
    assert time.monotonic() - started < 1
    assert not asked.ok and asked.reason == "guide_model_timeout"


async def test_client_error_is_a_reason(budget, caplog):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    asked = await GuideAdvisor(FailingClient(), budget).ask("p1", "{}", DRAFT_TOOL)
    assert not asked.ok and asked.reason == "guide_model_error"
    assert "ConnectionError" in caplog.text and "secret request content" not in caplog.text


async def test_reply_without_the_tool_call_is_invalid_and_charged(budget):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    asked = await GuideAdvisor(ScriptedClient([text_reply("hi")]), budget).ask(
        "p1", "{}", DRAFT_TOOL
    )
    assert not asked.ok and asked.reason == "guide_model_invalid"
    assert asked.stop_reason == "end_turn"
    assert budget.usage("p1").used_calls == 1 and asked.cost > 0


async def test_a_reply_cut_at_the_token_limit_is_invalid_and_keeps_its_input(budget):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    cut = _draft_reply().model_copy(update={"stop_reason": "max_tokens"})
    asked = await GuideAdvisor(ScriptedClient([cut]), budget).ask("p1", "{}", DRAFT_TOOL)
    assert not asked.ok and asked.reason == "guide_model_invalid"
    assert asked.stop_reason == "max_tokens" and asked.tool_input == {"hypothesis": "H."}
    assert budget.usage("p1").used_calls == 1 and asked.cost > 0


async def test_configured_role_is_used(budget):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    client = ScriptedClient([_draft_reply()])
    await GuideAdvisor(client, budget, RoleModel(effort="medium")).ask("p1", "{}", DRAFT_TOOL)
    assert client.requests[0]["effort"] == "medium"
