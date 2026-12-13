"""The per-role wall-clock cap (``RoleModel.max_seconds``) and its trace record."""

import inspect
from dataclasses import replace

import pytest
from dispatch_helpers import call
from test_replay import fresh_env, make_for, record

from growbridge.agents.replay import replay_trace
from growbridge.archive.db import Database
from growbridge.config import RoleModel
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply


@pytest.fixture
def replay_db(tmp_path):
    database = Database(tmp_path / "replay.db")
    yield database
    database.close()


def slow_validate(env, seconds: float):
    """The role tools with ``validate_run_sheet`` made to take ``seconds`` on the env clock."""
    tools = env.tools()
    out = {}
    for role, listed in tools.items():
        wrapped = []
        for tool in listed:
            if tool.name == "validate_run_sheet":
                inner = tool.handler

                async def handler(args, inner=inner):
                    result = inner(args)
                    if inspect.isawaitable(result):
                        result = await result
                    env.clock.advance(seconds)
                    return result

                tool = replace(tool, handler=handler)
            wrapped.append(tool)
        out[role] = wrapped
    return out


def script(env) -> ScriptedClient:
    sheet = env.sheet_json()
    return ScriptedClient(
        [
            tool_reply(call("validate_run_sheet", run_sheet=sheet)),
            tool_reply(call("validate_run_sheet", "c2", run_sheet=sheet)),
            text_reply("never reached"),
        ]
    )


def capped(env) -> dict:
    return {role: RoleModel(max_seconds=60) for role in env.roles}


async def test_a_role_with_max_seconds_stops_when_the_clock_passes_it(env, tmp_path):
    env.task("planner")
    client = script(env)
    trace = await record(env, client, tmp_path, roles=capped(env), tools=slow_validate(env, 61))
    assert len(client.requests) == 1
    assert trace.end["stop_reason"] == "time_limit"
    assert trace.end["turns"] == 1


async def test_a_run_that_ends_normally_records_its_stop_reason(env, tmp_path):
    env.task("planner")
    client = ScriptedClient([text_reply("done")])
    trace = await record(env, client, tmp_path)
    assert trace.end["stop_reason"] == "end_turn"


async def test_a_run_cut_by_the_time_limit_replays_to_the_same_end(env, replay_db, tmp_path):
    env.task("planner")
    trace = await record(
        env, script(env), tmp_path, roles=capped(env), tools=slow_validate(env, 61)
    )
    fresh, clock = fresh_env(replay_db, tmp_path, trace)
    fresh.task("planner")

    report = await replay_trace(trace, make_for(fresh), clock)

    assert report.stopped is None
    assert report.replayed_end is not None
    assert report.replayed_end.params == {"stop_reason": "time_limit"}
    assert report.exit_code == 0
