"""The re-authentication guard of the workbench routes, route by route.

A login counts as the re-authentication for the whole session, so the guard never refuses a live
login today. These tests shorten the window back to 300 seconds, as a later decision could, and
show that every route behind the ``fresh`` dependency would then ask again and change nothing,
while the routes that never ask still answer.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_workbench_actions import safety_body
from test_workbench_analysis import freeze, latest, nothing_ran, run, snapshot_of
from test_workbench_autonomy import switch, with_autonomy
from test_workbench_catalog import propose, review
from test_workbench_compute import BALANCE, budget_path, settle_path
from test_workbench_devices import BASE, CAPABILITIES
from test_workbench_evidence import enter
from test_workbench_holdouts import register
from test_workbench_model_tasks import settle, waiting
from test_workbench_rounds import designed, set_budget
from test_workbench_stages import act, running
from workbench_support import SECRET, Bench, default_compute

from growbridge.archive.models import Budget, Channel, ResearchTask, RightKind
from growbridge.ports import Denied
from growbridge.workflow import permissions
from growbridge.workflow.states import TaskState

TIGHTENED = 300  # the window before a login counted for the whole session
OTHER_SECRET = "a different staple battery horse"  # obviously fake


@dataclass(frozen=True)
class Guarded:
    """A request behind ``fresh``: what must exist first (made while the login still counts),
    the request itself, and the check that the refused request changed nothing."""

    arrange: Callable[[Bench, TestClient], Any]
    send: Callable[[Bench, TestClient, Any], Any]
    untouched: Callable[[Bench, Any], bool]
    multi_user: bool = False
    who: str = "alice"
    autonomy: bool = False  # the bench has the autonomy switch


def nothing(bench: Bench, client: TestClient) -> None:
    return None


def pending(bench: Bench, client: TestClient) -> None:
    bench.pending()


def paused(bench: Bench, client: TestClient) -> None:
    running(bench, client)
    assert act(bench, client, "pause", body={"reason": "check"}).status_code == 200


def research_task(bench: Bench, client: TestClient) -> None:
    bench.tasks.create(
        ResearchTask(
            id="task-ev-1",
            project_id="project-x",
            question="does more light speed up canopy growth?",
            owner_role="researcher",
            budget=Budget(max_calls=10, max_cost=5.0),
            trigger_event_id="ev-1",
            correlation_id="corr-1",
        )
    )


def stuck_attempt(bench: Bench, client: TestClient):
    """An attempt whose submit receipt was lost: only an operator can settle it."""
    research_task(bench, client)
    bench.compute.set_task_budget("task-ev-1", 40.0, 20.0)
    bench.compute.record_balance(500.0, "alice")
    bench.compute.backend.lose_receipt = True
    job = bench.compute.submit_compute_job("task-ev-1", "researcher", "segment", {"epochs": 3}, {})
    return bench.run(job)


def frozen_snapshot(bench: Bench, client: TestClient):
    bench.pending()
    assert freeze(bench, client).status_code == 200
    return snapshot_of(bench)


def outlets_held(bench: Bench, client: TestClient) -> None:
    bench.lock("alice", "gh-01")
    bench.control.capabilities = lambda: CAPABILITIES


def alice_holds_gh_02(bench: Bench, client: TestClient) -> None:
    bench.lock("alice", "gh-02")


def unowned_project(bench: Bench, client: TestClient) -> str:
    return bench.workflow.create_project("legacy", bench.designer)


def owned_project(bench: Bench, client: TestClient) -> str:
    return bench.workflow.create_project("alice's", bench.actor("alice"))


def has_no_call_budget(bench: Bench, project_id: str) -> bool:
    try:
        bench.budget.remaining(project_id)
    except Denied:
        return True
    return False


def task_still_waits(bench: Bench, _state) -> bool:
    return bench.tasks.get("task-1").state is TaskState.NEEDS_ATTENTION


def no_secret_reset(bench: Bench, _state) -> bool:
    return all(event["action"] != "reset_secret" for event in bench.operators.events())


def no_operator_right_nor_write(bench: Bench) -> bool:
    """No HAND or MANUAL right was granted and nothing was sent to the device."""
    control = bench.control
    granted = control.granted(RightKind.HAND) + control.granted(RightKind.MANUAL)
    return granted == [] and control.submitted == [] and control.irrigated == []


def still_running(bench: Bench, _state) -> bool:
    return bench.state() == "running" and no_operator_right_nor_write(bench)


def panel_closed(bench: Bench, _state) -> bool:
    return bench.hand.open_session("SIMULATED") is None and no_operator_right_nor_write(bench)


GUARDED = {
    "stage takeover": Guarded(running, lambda b, c, _: act(b, c, "takeover"), still_running),
    "stage resume": Guarded(
        paused, lambda b, c, _: act(b, c, "resume"), lambda b, _: b.state() == "paused"
    ),
    "safety approval": Guarded(
        nothing,
        lambda b, c, _: b.post(c, "/wb/safety/approve", safety_body()),
        lambda b, _: b.control.safety_config.version == 1,
    ),
    "catalog review": Guarded(
        lambda b, c: propose(b, c).json()["id"],
        lambda b, c, proposal_id: review(b, c, proposal_id),
        lambda b, _: b.workflow.catalog.get("leaf_spad") is None,
    ),
    "compute balance": Guarded(
        research_task,
        lambda b, c, _: b.post(c, BALANCE, {"cpu_hours": 500.0}),
        lambda b, _: b.compute.overview()["balance"] is None,
    ),
    "compute budget": Guarded(
        research_task,
        lambda b, c, _: b.post(c, budget_path(), {"cpu_hours": 40.0, "storage_gb": 20.0}),
        lambda b, _: b.compute.overview()["tasks"] == [],
    ),
    "compute settle": Guarded(
        stuck_attempt,
        lambda b, c, attempt: b.post(c, settle_path(attempt.id), {"reason": "stuck"}),
        lambda b, _: b.compute.overview()["tasks"][0]["cpu_hours_reserved"] == 10.0,
    ),
    "holdout register": Guarded(
        pending, lambda b, c, _: register(b, c), lambda b, _: b.holdout.holdouts(b.project_id) == ()
    ),
    "model task end": Guarded(
        lambda b, c: waiting(b, c), lambda b, c, _: settle(b, c, "end"), task_still_waits
    ),
    "model task retry": Guarded(
        lambda b, c: waiting(b, c), lambda b, c, _: settle(b, c, "retry"), task_still_waits
    ),
    "call budget": Guarded(
        lambda b, c: designed(b, c)[0],
        lambda b, c, project_id: set_budget(b, c, project_id),
        has_no_call_budget,
    ),
    "analysis freeze": Guarded(
        pending, lambda b, c, _: freeze(b, c), lambda b, _: b.runner.frozen_info(latest(b)) is None
    ),
    "analysis run": Guarded(
        frozen_snapshot,
        lambda b, c, snap: run(b, c, snap.id),
        lambda b, snap: nothing_ran(b, snap.id),
    ),
    "greenhouse lock": Guarded(
        nothing,
        lambda b, c, _: b.post(c, "/wb/greenhouses/lock", {"greenhouse_ids": ["gh-01"]}),
        lambda b, _: "gh-01" not in b.locks.held_by("alice"),
        multi_user=True,
    ),
    "device panel take": Guarded(
        outlets_held, lambda b, c, _: b.post(c, f"{BASE}/hand"), panel_closed, multi_user=True
    ),
    "autonomy switch": Guarded(
        owned_project,
        lambda b, c, project_id: switch(b, c, {"on": True, "days": 14}, project_id),
        lambda b, project_id: not b.workflow.autonomy_on(project_id),
        multi_user=True,
        autonomy=True,
    ),
    "admin add operator": Guarded(
        nothing,
        lambda b, c, _: b.post(c, "/wb/admin/operators", {"name": "eve", "secret": SECRET}),
        lambda b, _: b.operators.role("eve") is None,
        multi_user=True,
        who="root",
    ),
    "admin disable operator": Guarded(
        nothing,
        lambda b, c, _: b.post(c, "/wb/admin/operators/disable", {"name": "bob"}),
        lambda b, _: b.operators.active("bob") is True,
        multi_user=True,
        who="root",
    ),
    "admin reset secret": Guarded(
        nothing,
        lambda b, c, _: b.post(
            c, "/wb/admin/operators/secret", {"name": "bob", "secret": OTHER_SECRET}
        ),
        no_secret_reset,
        multi_user=True,
        who="root",
    ),
    "admin force release": Guarded(
        alice_holds_gh_02,
        lambda b, c, _: b.post(c, "/wb/admin/greenhouses/gh-02/release", {"note": "x"}),
        lambda b, _: "gh-02" in b.locks.held_by("alice"),
        multi_user=True,
        who="root",
    ),
    "admin transfer project": Guarded(
        unowned_project,
        lambda b, c, project_id: b.post(
            c, f"/wb/admin/projects/{project_id}/owner", {"owner": "alice", "note": "x"}
        ),
        lambda b, project_id: b.workflow.store.project_owner(project_id) is None,
        multi_user=True,
        who="root",
    ),
}


@pytest.fixture
def benches(tmp_path):
    """Makes the bench a case needs: single-user with compute, or multi-user with alice, bob
    and the administrator root; each is closed after the test."""
    made: list[Bench] = []

    def make(multi_user: bool) -> Bench:
        if multi_user:
            bench = Bench(tmp_path, multi_user=True)
            for name, role in (("alice", "user"), ("bob", "user"), ("root", "admin")):
                bench.operators.add(name, SECRET, role)
        else:
            bench = Bench(tmp_path, compute_factory=default_compute)
            bench.operators.add("alice", SECRET)
        made.append(bench)
        return bench

    yield make
    for bench in made:
        bench.db.close()


def signed_in(bench: Bench, name: str) -> TestClient:
    client = TestClient(bench.app, base_url=str(bench.lan.base_url))
    assert bench.login(client, name).status_code == 200
    return client


@pytest.mark.parametrize("case", GUARDED.values(), ids=GUARDED.keys())
def test_a_guarded_route_asks_again_once_the_window_is_tightened(benches, monkeypatch, case):
    bench = benches(case.multi_user)
    if case.autonomy:
        with_autonomy(bench)
    client = signed_in(bench, case.who)
    state = case.arrange(bench, client)
    monkeypatch.setattr(permissions, "REAUTH_SECONDS", TIGHTENED)
    bench.clock.advance(TIGHTENED + 1)

    stale = case.send(bench, client, state)

    assert stale.status_code == 403, stale.text
    assert stale.json()["detail"]["code"] == "reauth_required"
    assert case.untouched(bench, state)


@dataclass(frozen=True)
class NeverWaits:
    """A request that never asks for a re-authentication: what must exist first (made while the
    login still counts), the request itself, and the check that it took effect."""

    arrange: Callable[[Bench, TestClient], Any]
    send: Callable[[Bench, TestClient], Any]
    done: Callable[[Bench], bool]
    multi_user: bool = False


PUMP_OFF_ID = "hand-pump-off-001"


def panel_taken(bench: Bench, client: TestClient) -> None:
    outlets_held(bench, client)
    assert bench.post(client, f"{BASE}/hand").status_code == 200


def taken_over(bench: Bench, client: TestClient) -> None:
    running(bench, client)
    assert act(bench, client, "takeover").status_code == 200


def pumped_off(bench: Bench) -> bool:
    record = bench.control.receipt(PUMP_OFF_ID)
    return record is not None and (record.channel, record.planned_level) == (Channel.PUMP, 0)


def panel_handed_back(bench: Bench) -> bool:
    session_ended = bench.hand.open_session("SIMULATED") is None
    return session_ended and bench.control.live(RightKind.HAND) == []


def stage_handed_back(bench: Bench) -> bool:
    return bench.state() == "running" and bench.control.live(RightKind.MANUAL) == []


# Requests that never ask for a re-authentication; stopping water and handing the devices back
# must never wait for one. Others of this kind are tested beside their routes (stop and pause,
# round choices, reads).
NEVER_WAITS = {
    "evidence card entry": NeverWaits(
        nothing,
        lambda b, c: enter(b, c),
        lambda b: len(b.archive.evidence_entries()) == 1,
    ),
    "pump off": NeverWaits(
        running,
        lambda b, c: b.post(c, "/wb/pump/off", {"request_id": PUMP_OFF_ID}),
        pumped_off,
    ),
    "device panel pump off": NeverWaits(
        panel_taken,
        lambda b, c: b.post(c, f"{BASE}/devices/pump/off", {"request_id": PUMP_OFF_ID}),
        pumped_off,
        multi_user=True,
    ),
    "device panel pump off without a hand session": NeverWaits(
        outlets_held,
        lambda b, c: b.post(c, f"{BASE}/devices/pump/off", {"request_id": PUMP_OFF_ID}),
        pumped_off,
        multi_user=True,
    ),
    "device panel hand-back": NeverWaits(
        panel_taken, lambda b, c: b.post(c, f"{BASE}/hand/back"), panel_handed_back, multi_user=True
    ),
    "stage handback": NeverWaits(
        taken_over,
        lambda b, c: act(b, c, "handback", body={"accept_as_intervention": False}),
        stage_handed_back,
    ),
}


@pytest.mark.parametrize("case", NEVER_WAITS.values(), ids=NEVER_WAITS.keys())
def test_a_route_that_never_asks_answers_under_a_tightened_window(benches, monkeypatch, case):
    bench = benches(case.multi_user)
    client = signed_in(bench, "alice")
    case.arrange(bench, client)
    monkeypatch.setattr(permissions, "REAUTH_SECONDS", TIGHTENED)
    bench.clock.advance(TIGHTENED + 1)  # the login is older than the window

    response = case.send(bench, client)

    assert response.status_code == 200, response.text
    assert case.done(bench)
