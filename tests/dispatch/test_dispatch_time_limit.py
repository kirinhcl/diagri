"""The per-role wall-clock cap (``RoleModel.max_seconds``) and its trace record."""

import inspect
from dataclasses import replace

import pytest
from dispatch_helpers import call
from literature_support import FakeFetcher, FakePapers, literature_deps
from test_replay import TASK_ID, ExplodingPapers, dispatcher, fresh_env, make_for, record

from growbridge.agents.replay import GATE_OPENED, replay_trace
from growbridge.agents.run_end import REPORT_TOOL
from growbridge.agents.time_limit import deliverable_exemptions
from growbridge.agents.tools import build_toolset
from growbridge.archive.db import Database
from growbridge.config import RoleModel
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.workflow.states import TaskState

REFUSED = "Error: denied (time_limit): "


@pytest.fixture
def replay_db(tmp_path):
    database = Database(tmp_path / "replay.db")
    yield database
    database.close()


def slow_validate(env, seconds: float, ran: list | None = None, tools=None, name=None):
    """The role tools with ``validate_run_sheet`` (or ``name``) made to take ``seconds`` on the
    env clock; each run of its handler is appended to ``ran``."""
    tools = env.tools() if tools is None else tools
    name = name or "validate_run_sheet"
    out = {}
    for role, listed in tools.items():
        wrapped = []
        for tool in listed:
            if tool.name == name:
                inner = tool.handler

                async def handler(args, inner=inner):
                    if ran is not None:
                        ran.append(1)
                    result = inner(args)
                    if inspect.isawaitable(result):
                        result = await result
                    if seconds:  # a replay's clock is set from the record, never advanced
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


def three_validations(env) -> ScriptedClient:
    sheet = env.sheet_json()
    calls = [call("validate_run_sheet", f"c{n}", run_sheet=sheet) for n in (1, 2, 3)]
    return ScriptedClient([tool_reply(*calls), text_reply("never reached")])


async def test_the_rest_of_a_turn_is_refused_once_the_time_limit_has_passed(env, tmp_path):
    env.task("planner")
    ran: list = []
    client = three_validations(env)

    trace = await record(
        env, client, tmp_path, roles=capped(env), tools=slow_validate(env, 61, ran)
    )

    assert [line["is_error"] for line in trace.tools] == [False, True, True]
    assert all(line["content"].startswith(REFUSED) for line in trace.tools[1:])
    assert len(ran) == 1
    assert trace.end["stop_reason"] == "time_limit"
    assert len(client.requests) == 1


class LateClient:
    """Each reply arrives ``seconds`` after it was asked for, on the env clock."""

    def __init__(self, env, inner: ScriptedClient, seconds: float):
        self.env, self.inner, self.seconds = env, inner, seconds

    async def create(self, **request):
        self.env.clock.advance(self.seconds)
        return await self.inner.create(**request)


async def test_a_reply_that_arrives_after_the_time_limit_has_every_call_refused(env, tmp_path):
    env.task("planner")
    ran: list = []
    sheet = env.sheet_json()
    calls = [call("validate_run_sheet", f"c{n}", run_sheet=sheet) for n in (1, 2)]
    client = LateClient(env, ScriptedClient([tool_reply(*calls), text_reply("no")]), 61)

    trace = await record(env, client, tmp_path, roles=capped(env), tools=slow_validate(env, 0, ran))

    assert [line["is_error"] for line in trace.tools] == [True, True]
    assert all(line["content"].startswith(REFUSED) for line in trace.tools)
    assert ran == []


async def test_a_refused_web_call_leaves_the_write_tools_offered(env, tmp_path):
    env.task("literature")
    fetcher = FakeFetcher()
    deps = literature_deps(env, tmp_path, fetcher=fetcher)
    tools = slow_validate(env, 61, tools=env.tools(deps), name="query_evidence")
    client = ScriptedClient(
        [
            tool_reply(
                call("query_evidence", "c1"),
                call("fetch_source", "c2", url="https://example.org/paper"),
            ),
            text_reply("never reached"),
        ]
    )
    roles = {role: RoleModel(max_seconds=60) for role in env.roles}

    run = await dispatcher(env, client, roles=roles, tools=tools).run_task("task-ev-1")

    assert run is not None and run.stop_reason == "time_limit"
    assert [(r.name, r.is_error) for r in run.tool_calls] == [
        ("query_evidence", False),
        ("fetch_source", True),
    ]
    assert fetcher.urls == []
    assert run.web_restricted is False


async def test_a_role_without_max_seconds_runs_every_call(env, tmp_path):
    env.task("planner")
    ran: list = []

    trace = await record(env, three_validations(env), tmp_path, tools=slow_validate(env, 61, ran))

    assert [line["is_error"] for line in trace.tools] == [False, False, False]
    assert len(ran) == 3


async def test_a_turn_cut_by_the_time_limit_replays_clean(env, replay_db, tmp_path):
    env.task("planner")
    trace = await record(
        env, three_validations(env), tmp_path, roles=capped(env), tools=slow_validate(env, 61)
    )
    fresh, clock = fresh_env(replay_db, tmp_path, trace)
    fresh.task("planner")
    ran: list = []

    report = await replay_trace(trace, make_for(fresh, tools=slow_validate(fresh, 0, ran)), clock)

    assert report.stopped is None
    assert all(step.same for step in report.steps) and len(report.steps) == 3
    assert report.warnings == ()
    assert len(ran) == 1
    assert report.replayed_end is not None
    assert report.replayed_end.params == {"stop_reason": "time_limit"}


async def test_a_refused_external_call_replays_without_its_handler(env, replay_db, tmp_path):
    env.task("literature")
    deps = literature_deps(env, tmp_path / "recorded", papers=FakePapers())
    tools = slow_validate(env, 61, tools=env.tools(deps), name="search_papers")
    client = ScriptedClient(
        [
            tool_reply(
                call("search_papers", "c1", query="lettuce light"),
                call("fetch_source", "c2", url="https://example.org/paper"),
                # input the gate would refuse now: a replay that re-gated the call would give
                # that refusal instead of the recorded time_limit one
                call("fetch_source", "c3"),
            ),
            text_reply("never reached"),
        ]
    )
    roles = {role: RoleModel(max_seconds=60) for role in env.roles}
    trace = await record(env, client, tmp_path, roles=roles, tools=tools)
    assert all(line["content"].startswith(REFUSED) for line in trace.tools[1:])
    fresh, clock = fresh_env(replay_db, tmp_path, trace)
    fresh.task("literature")
    exploding, fetcher = ExplodingPapers(), FakeFetcher()
    replaying = literature_deps(fresh, tmp_path / "replayed", papers=exploding, fetcher=fetcher)

    report = await replay_trace(trace, make_for(fresh, replaying), clock)

    assert [step.same for step in report.steps] == [True, True, True]
    assert all(step.note != GATE_OPENED for step in report.steps)
    assert exploding.queries == [] and fetcher.urls == []
    assert report.exit_code == 0


async def test_a_deliverable_in_a_late_reply_still_runs_and_the_run_finishes(
    env, replay_db, tmp_path
):
    env.task("planner")
    sheet = env.sheet_json()
    reply = tool_reply(
        call("validate_run_sheet", "c1", run_sheet=sheet),
        call("save_plan_draft", "c2", round_id=env.round_id, run_sheet=sheet),
    )
    client = LateClient(env, ScriptedClient([reply, text_reply("no")]), 61)

    trace = await record(env, client, tmp_path, roles=capped(env))

    assert trace.tools[0]["content"].startswith(REFUSED)
    assert not trace.tools[1]["is_error"]
    assert trace.end["stop_reason"] == "time_limit"
    assert env.tasks.get(TASK_ID).state is TaskState.DONE
    fresh, clock = fresh_env(replay_db, tmp_path, trace)
    fresh.task("planner")
    report = await replay_trace(trace, make_for(fresh), clock)
    assert [step.same for step in report.steps] == [True, True]
    assert report.exit_code == 0


def test_only_deliverables_that_stay_on_the_machine_run_after_the_time_limit(env):
    tools = env.tools()
    researcher = build_toolset("researcher", tools["researcher"], RoleModel().tools)
    literature = build_toolset("literature", tools["literature"], RoleModel().tools)
    planner = build_toolset("planner", tools["planner"], RoleModel().tools)
    orchestrator = build_toolset("orchestrator", tools["orchestrator"], RoleModel().tools)
    assert {"submit_compute_job", "fetch_compute_artifacts"} <= set(researcher.names)

    assert deliverable_exemptions("researcher", researcher) == {"freeze_dataset", REPORT_TOOL}
    assert deliverable_exemptions("literature", literature) == {
        "propose_evidence_card",
        "report_no_sources",
    }
    assert deliverable_exemptions("planner", planner) == {"save_plan_draft"}
    assert deliverable_exemptions("orchestrator", orchestrator) == frozenset()
