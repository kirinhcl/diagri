"""The route and the page data of a project's autonomy switch, and that nothing else changes."""

import json
import shutil
import sqlite3
from pathlib import Path
from typing import get_args

import pytest
from dispatch_helpers import make_task
from fastapi.testclient import TestClient
from workbench_support import LAN_HOST, LAN_PORT, ROLE_TOKENS, SECRET, Bench

from growbridge.agents.tools import ROLE_TOOLS, build_toolset
from growbridge.api import create_app
from growbridge.archive.models import Budget
from growbridge.config import Settings
from growbridge.ports import Actor
from growbridge.runtime import build_runtime
from growbridge.runtime_agents import make_dispatcher, role_tools
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.sim.llm import ScriptedClient, text_reply
from growbridge.workbench.api import create_workbench
from growbridge.workflow.autonomy import DAY, AutonomyStatus, EndReason, ProjectAutonomy

ROUTE = ("POST", "/wb/projects/{project_id}/autonomy")


def rebuilt(bench: Bench, autonomy: ProjectAutonomy | None) -> Bench:
    """The bench with a workbench built over ``autonomy``."""
    bench.workflow.autonomy = autonomy
    bench.router = create_workbench(
        bench.workflow,
        bench.control,
        bench.archive,
        bench.operators,
        bench.settings,
        ROLE_TOKENS,
        tasks=bench.tasks,
        budget=bench.budget,
        access=bench.access,
        locks=bench.locks,
    )
    bench.app = create_app(bench.settings, bridge=object(), workbench=bench.router)
    bench.lan = TestClient(bench.app, base_url=f"http://{LAN_HOST}:{LAN_PORT}")
    return bench


def with_autonomy(bench: Bench, notifies: bool = False) -> Bench:
    """The bench as ``autonomy_enabled = true`` builds it."""
    args = (bench.db, bench.clock, bench.access, bench.operators.active)
    number = bench.control.recovery_number
    return rebuilt(bench, ProjectAutonomy(*args, number, notifies=notifies))


@pytest.fixture
def site(tmp_path):
    bench = with_autonomy(Bench(tmp_path, multi_user=True))
    for name, role in (("alice", "user"), ("bob", "user"), ("root", "admin")):
        bench.user(name, role)
    bench.project_id = bench.workflow.create_project("light series", bench.actor("alice"))
    yield bench
    bench.db.close()


def switch(bench: Bench, client: TestClient, body: dict, project_id: str | None = None):
    return bench.post(client, f"/wb/projects/{project_id or bench.project_id}/autonomy", body)


def shown(bench: Bench, client: TestClient) -> dict:
    return client.get(f"/wb/projects/{bench.project_id}").json()["autonomy"]


def test_the_owner_switches_on_and_off(site):
    alice, now = site.user("alice"), site.clock.now()

    on = switch(site, alice, {"on": True, "days": 14})

    assert on.status_code == 200, on.text
    assert (
        on.json()
        == shown(site, alice)
        == {
            "state": "on",
            "switched_by": "alice",
            "switched_at": now,
            "until": now + 14 * DAY,
            "ended_by": None,
            "ended_at": None,
            "end_reason": None,
            "can_switch": True,
            "notifies": False,
            "now": now,
            "default_days": 14,
            "max_days": 30,
        }
    )
    off = switch(site, alice, {"on": False}).json()
    assert (off["state"], off["end_reason"], off["ended_by"]) == ("off", "switched_off", "alice")
    assert not site.workflow.autonomy_on(site.project_id)


@pytest.mark.parametrize("days", [None, 0, 31, -3])
def test_switching_on_needs_a_date_within_the_limit(site, days):
    reply = switch(site, site.user("alice"), {"on": True, "days": days})

    assert reply.status_code == 422
    detail = reply.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("param", "autonomy_days")
    assert detail["params"] == {"min_days": 1, "max_days": 30}
    assert not site.workflow.autonomy_on(site.project_id)


@pytest.mark.parametrize(
    "body", [{}, {"on": "yes"}, {"on": 1, "days": 3}, {"on": True, "days": 2.5}]
)
def test_a_body_that_does_not_say_it_plainly_is_refused(site, body):
    assert switch(site, site.user("alice"), body).status_code == 422
    assert not site.workflow.autonomy_on(site.project_id)


@pytest.mark.parametrize("body", [{"on": True, "days": 3}, {"on": False}])
def test_nobody_but_the_owner_switches(site, body):
    assert switch(site, site.user("alice"), {"on": True, "days": 14}).status_code == 200
    before = shown(site, site.user("alice"))

    admin = switch(site, site.user("root"), body)
    other = switch(site, site.user("bob"), body)
    absent = switch(site, site.user("bob"), body, "project-none")
    role = TestClient(site.app, base_url=site.lan.base_url).post(
        f"/wb/projects/{site.project_id}/autonomy", json=body, headers=site.model("planner")
    )

    assert (admin.status_code, admin.json()["detail"]["reason"]) == (403, "not_owner")
    assert other.status_code == absent.status_code  # another's project answers as a missing one
    assert other.text.replace(site.project_id, "project-none") == absent.text
    assert (role.status_code, role.json()["detail"]["code"]) == (403, "model_role")
    assert shown(site, site.user("alice")) == before


def test_an_administrator_sees_the_switch_but_cannot_use_it(site):
    switch(site, site.user("alice"), {"on": True, "days": 14})

    seen = shown(site, site.user("root"))

    assert (seen["state"], seen["switched_by"], seen["can_switch"]) == ("on", "alice", False)


def test_the_page_shows_an_end_that_came_by_itself(site):
    until = switch(site, site.user("alice"), {"on": True, "days": 1}).json()["until"]
    site.clock.advance(DAY)

    seen = shown(site, site.user("alice"))

    assert (seen["state"], seen["end_reason"], seen["ended_at"]) == ("off", "expired", until)
    assert (seen["switched_by"], seen["ended_by"]) == ("alice", None)


def test_disabling_the_owners_account_ends_the_switch(site):
    assert switch(site, site.user("alice"), {"on": True, "days": 14}).status_code == 200
    root = site.user("root")

    assert site.post(root, "/wb/admin/operators/disable", {"name": "alice"}).status_code == 200

    assert not site.workflow.autonomy_on(site.project_id)
    seen = shown(site, root)
    assert (seen["state"], seen["end_reason"]) == ("off", "account_disabled")
    refused = switch(site, root, {"on": True, "days": 1})  # no new power for administrators
    assert (refused.status_code, refused.json()["detail"]["reason"]) == (403, "not_owner")


def test_the_page_still_opens_with_a_record_this_version_cannot_read(site):
    alice = site.user("alice")
    switch(site, alice, {"on": True, "days": 14})
    switch(site, alice, {"on": False})
    site.db.execute("UPDATE autonomy_switches SET reason = 'from_later' WHERE action = 'end'")

    assert shown(site, alice)["state"] == "unsure"


def test_the_page_knows_whether_a_channel_is_set_up(tmp_path):
    bench = with_autonomy(Bench(tmp_path, multi_user=True), notifies=True)
    try:
        client = bench.user("alice")
        bench.project_id = bench.workflow.create_project("light series", bench.actor("alice"))
        assert shown(bench, client)["notifies"] is True
    finally:
        bench.db.close()


def test_a_locked_database_answers_503_and_can_be_pressed_again(site):
    alice = site.user("alice")
    site.db.never_wait()
    held = sqlite3.connect(site.db.path, isolation_level=None)
    held.execute("BEGIN IMMEDIATE")
    try:
        reply = switch(site, alice, {"on": True, "days": 14})
    finally:
        held.close()

    assert (reply.status_code, reply.json()["detail"]["reason"]) == (503, "database_locked")
    assert shown(site, alice)["state"] == "off"
    assert switch(site, alice, {"on": True, "days": 14}).status_code == 200


@pytest.mark.parametrize("multi_user", [False, True])
def test_without_the_setting_there_is_no_route_and_nothing_on_the_page(tmp_path, multi_user):
    bench = Bench(tmp_path, multi_user=multi_user)
    try:
        assert ROUTE not in bench.wb_routes()
        client = bench.user("alice")
        bench.project_id = bench.workflow.create_project("light series", bench.actor("alice"))
        assert "autonomy" not in client.get(f"/wb/projects/{bench.project_id}").json()
        assert switch(bench, client, {"on": True, "days": 14}).status_code == 404
    finally:
        bench.db.close()


def test_the_setting_adds_exactly_one_route(site):
    with_the_setting = site.wb_routes()
    assert with_the_setting - rebuilt(site, None).wb_routes() == {ROUTE}


def test_the_console_knows_every_state_and_end_reason():
    path = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "known-codes.json"
    known = json.loads(path.read_text(encoding="utf-8"))
    states = get_args(AutonomyStatus.model_fields["state"].annotation)
    assert set(known["project.autonomy.state"]) == set(states)
    assert set(known["project.autonomy.ended"]) == set(get_args(EndReason))


# --- nothing else changes ------------------------------------------------------------------------


def runtime_on(data_dir, **fields):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=data_dir,
        auto_research=True,
        multi_user=True,
        **fields,
    )
    device = SimulatedTransport()
    return build_runtime(settings, lambda _: device, FakeClock(), channels={})


async def what_a_model_gets(runtime, work_root, project_id: str, round_id: str) -> dict:
    """Each role's tools and its whole first request, and the check of a run sheet."""
    tools = role_tools(runtime, work_root)
    client = ScriptedClient([text_reply("done") for _ in ROLE_TOOLS])
    dispatcher = make_dispatcher(runtime, client, work_root, tracing=False)
    for role in sorted(ROLE_TOOLS):
        await dispatcher.run_task(f"task-ev-{role}")
    assert len(client.requests) == len(ROLE_TOOLS)
    flow, alice = runtime.workflow, Actor(kind="operator", id="alice", role="user")
    runtime.access_parts.locks.lock("alice", ["gh-01"])
    sheet = make_run_sheet(project_id=project_id)  # light 60 %: not the round's treatment
    findings = flow.submit_run_sheet(round_id, sheet, alice)
    assert findings
    return {
        "tools": {role: build_toolset(role, listed).schemas() for role, listed in tools.items()},
        "requests": client.requests,
        "findings": [item.model_dump(mode="json") for item in findings],
        "protocol": flow.store.round(round_id).protocol_version,
        "catalog": flow.catalog.digest,
    }


async def test_a_models_tools_prompts_and_the_sheet_check_do_not_depend_on_the_switch(tmp_path):
    base = runtime_on(tmp_path / "base")
    alice = Actor(kind="operator", id="alice", role="user", reauth_at=base.clock.now())
    base.operators.add("alice", SECRET, "user")
    project_id = base.workflow.create_project("light series", alice)
    base.workflow.save_protocol(make_protocol(project_id=project_id), alice)
    round_id = base.workflow.create_round(project_id, "protocol-1", alice)
    base.budget.set(project_id, Budget(max_calls=50, max_cost=50.0))
    for role in ROLE_TOOLS:
        base.tasks.create(make_task(role, f"ev-{role}", project_id=project_id))
    await base.stop()

    seen = {}
    for name, enabled, on in (
        ("setting off", False, False),
        ("project off", True, False),
        ("project on", True, True),
    ):
        shutil.copytree(tmp_path / "base", tmp_path / name)
        runtime = runtime_on(tmp_path / name, autonomy_enabled=enabled)
        try:
            if on:
                runtime.workflow.autonomy.switch(project_id, alice, 14)
            assert runtime.workflow.autonomy_on(project_id) is on
            seen[name] = await what_a_model_gets(runtime, tmp_path / "w", project_id, round_id)
        finally:
            await runtime.stop()

    assert seen["project off"] == seen["setting off"]
    assert seen["project on"] == seen["setting off"]  # no tool uses the switch yet
