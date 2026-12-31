"""Operators read only their own projects, rounds, stages and receipts; administrators read all.

A hidden object is answered exactly as the same id is answered where it does not exist."""

import pytest
from workbench_support import Bench

from growbridge.workbench.visibility import READ_RULES

NOTHING_YET = ("/report", "/export")  # answered 409 until a report or a snapshot exists


@pytest.fixture
def world(tmp_path):
    bench = Bench.full(tmp_path)
    for name, role in (("alice", "user"), ("bob", "user"), ("root", "admin")):
        bench.user(name, role)
    bench.pending_as("alice")
    alice = bench.user("alice")
    bench.approve(alice)
    bench.post(alice, "/wb/stages/stage-1/start")
    bench.post(alice, "/wb/stages/stage-1/takeover")
    write = {"stage_id": "stage-1", "request_id": "req-alice-1", "level": 10}
    assert bench.post(alice, "/wb/manual/light", write).status_code == 200
    return bench


def paths(bench: Bench) -> dict[str, list[str]]:
    """Concrete GET paths naming alice's objects, by rule."""
    project, round_id = bench.project_id, bench.round_id
    stage = [
        f"/wb/stages/stage-1{tail}"
        for tail in ("", "/history", "/manual-tasks", "/measurements", "/readings", "/run-sheet")
    ]
    return {
        "project": [
            f"/wb/projects/{project}",
            f"/wb/projects/{project}/agents",
            f"/wb/projects/{project}/conversation",
            f"/wb/projects/{project}/events?follow=false",
            f"/wb/projects/{project}/export",
            f"/wb/projects/{project}/harness",
            f"/wb/projects/{project}/model-actions",
            f"/wb/holdouts?project_id={project}",
            f"/wb/protocols/protocol-1/analysis?project_id={project}",
            "/wb/experiments/experiment-stage-1/variables",
        ],
        "stage": stage,
        "round": [
            f"/wb/rounds/{round_id}",
            f"/wb/rounds/{round_id}/report",
            f"/wb/rounds/{round_id}/export",
        ],
        "receipt": ["/wb/receipts/req-alice-1"],
    }


def test_every_get_route_is_registered(world):
    served = {path for method, path in world.wb_routes() if method == "GET"}

    assert served == set(READ_RULES)


@pytest.mark.parametrize("rule", ["project", "stage", "round", "receipt"])
def test_b_cannot_see_a(world, rule):
    twin = world.absent_twin()
    bob, bob_there = world.user("bob"), twin.user("bob")

    for path in paths(world)[rule]:
        seen, absent = bob.get(path), bob_there.get(path)
        assert (seen.status_code, seen.json()) == (absent.status_code, absent.json()), path
        assert seen.status_code >= 400, path
        assert world.project_id not in seen.text or world.project_id in path, path


@pytest.mark.parametrize("rule", ["project", "stage", "round", "receipt"])
def test_admin_sees_everything(world, rule):
    root = world.user("root")

    for path in paths(world)[rule]:
        if path.endswith(NOTHING_YET):
            continue  # no report was published, nothing frozen; the round itself is readable
        assert root.get(path).status_code == 200, path


def test_owner_sees_her_own(world):
    alice = world.user("alice")

    for rule in ("project", "stage", "round", "receipt"):
        for path in paths(world)[rule]:
            if not path.endswith(NOTHING_YET):
                assert alice.get(path).status_code == 200, path


def test_projects_list_only_own(world):
    names = lambda client: [p["project_id"] for p in client.get("/wb/projects").json()["projects"]]  # noqa: E731

    assert names(world.user("alice")) == [world.project_id]
    assert names(world.user("bob")) == []
    assert names(world.user("root")) == [world.project_id]


# --- model role tokens -----------------------------------------------------------------------
# A role token is bound to no task, so with several operators it has no project to be scoped to.

ROLE_TOKEN_READS = (
    "/wb/stages/stage-1",
    "/wb/experiments/experiment-stage-1/variables",
    "/wb/receipts/req-alice-1",
    "/wb/alerts",
)


@pytest.mark.parametrize("path", ROLE_TOKEN_READS)
@pytest.mark.parametrize("role", ["planner", "analyst"])
def test_a_role_token_is_refused_on_operator_reads_with_several_operators(world, path, role):
    world.alerts.raise_alert("threshold", "too_hot", "critical", "31 C", scope=("stage", "stage-1"))

    response = world.lan.get(path, headers=world.model(role))

    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("model_role", "role_token_unscoped")
    assert world.project_id not in response.text


def test_an_unknown_id_is_refused_the_same_way_for_a_role_token(world):
    """The refusal comes before any lookup, so it says nothing about which ids exist."""
    known = world.lan.get("/wb/stages/stage-1", headers=world.model())
    unknown = world.lan.get("/wb/stages/stage-none", headers=world.model())

    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())


def test_a_role_token_still_reads_its_own_identity_with_several_operators(world):
    response = world.lan.get("/wb/me", headers=world.model())

    assert response.status_code == 200 and response.json()["kind"] == "model"


@pytest.mark.parametrize("path", ROLE_TOKEN_READS)
def test_a_role_token_reads_as_before_with_a_single_operator(tmp_path, path):
    bench = Bench(tmp_path)
    bench.seed_round_as("alice")
    bench.workflow.submit_run_sheet(bench.round_id, bench.sheet("stage-1"), bench.actor("alice"))
    bench.alerts.raise_alert("threshold", "too_hot", "critical", "31 C", scope=("stage", "stage-1"))

    response = bench.lan.get(path, headers=bench.model())

    if path.startswith("/wb/receipts/"):  # no write was made here: an unknown request id
        assert response.json()["detail"]["reason"] == "unknown_request"
    else:
        assert response.status_code == 200, response.text
