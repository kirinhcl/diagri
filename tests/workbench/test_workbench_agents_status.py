"""Tests for GET /wb/projects/{project_id}/agents (pure-code bot status cards & isolation)."""

from __future__ import annotations

import pytest
from workbench_support import Bench

from growbridge.archive.models import Budget, ResearchTask
from growbridge.workflow.states import TaskState


def _task(
    task_id: str,
    project_id: str,
    role: str,
    question: str = "Check growth status",
    depends_on: tuple[str, ...] = (),
) -> ResearchTask:
    return ResearchTask(
        id=task_id,
        project_id=project_id,
        trigger_event_id=f"trigger:{task_id}",
        owner_role=role,
        question=question,
        depends_on=depends_on,
        budget=Budget(max_calls=10, max_cost=2.0),
        correlation_id=f"corr:{task_id}",
    )


def _by_role(payload: dict) -> dict[str, dict]:
    return {card["role"]: card for card in payload["agents"]}


def test_agents_cards_are_computed_without_calling_any_model(tmp_path):
    bench = Bench(tmp_path)
    alice = bench.user("alice")
    bench.seed_round_as("alice")
    pid = bench.project_id

    response = alice.get(f"/wb/projects/{pid}/agents")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["project_id"] == pid
    assert body["team_spec"] == "classic-5"
    assert body["harness"]["name"] == "builtin"
    assert body["harness"]["autonomy_level"] == "L0"

    cards = _by_role(body)
    for role in ("orchestrator", "planner", "researcher", "auditor", "literature"):
        assert cards[role]["enabled"] is True
        assert cards[role]["state"] == "idle"
        assert cards[role]["has_agent_write_right"] is False
    for role in ("climate", "phenotyping", "coordinator"):
        assert cards[role]["enabled"] is False
        assert cards[role]["state"] == "off"
    assert cards["orchestrator"]["is_lead"] is True
    assert cards["climate"]["holds_chamber_right"] is True


def test_agents_states_reflect_working_queued_waiting_interrupted_and_recent_actions(tmp_path):
    bench = Bench(tmp_path)
    alice = bench.user("alice")
    bench.seed_round_as("alice")
    pid = bench.project_id
    bench.budget.set(pid, Budget(max_calls=10, max_cost=5.0))

    # Ready task 1 (head -> working)
    t1 = bench.tasks.create(_task("t-orch", pid, "orchestrator", "Coordinate round 1"))
    # Ready task 2 (queued position 1)
    bench.tasks.create(_task("t-plan", pid, "planner", "Draft stage 2 sheet"))
    # Blocked on t1 -> waiting
    bench.tasks.create(_task("t-res", pid, "researcher", "Analyze results", depends_on=(t1.id,)))
    # Needs attention -> interrupted
    t4 = bench.tasks.create(_task("t-lit", pid, "literature", "Find light papers"))
    bench.tasks.transition(t4.id, TaskState.NEEDS_ATTENTION, "ev-lit-attn", "source timeout")
    # Needs review -> waiting
    t5 = bench.tasks.create(_task("t-aud", pid, "auditor", "Audit stage 1"))
    bench.tasks.transition(t5.id, TaskState.NEEDS_REVIEW, "ev-aud-rev", "check claim")

    # Add 4 conversation actions for orchestrator -> only 3 newest kept
    for i in range(4):
        bench.clock.advance(5)
        bench.conversation.add(
            pid, "orchestrator", "tool", f"tool_call_{i}", t1.id, {"is_error": i == 3}
        )

    body = alice.get(f"/wb/projects/{pid}/agents").json()
    cards = _by_role(body)

    assert cards["orchestrator"]["state"] == "working"
    assert cards["orchestrator"]["queue_position"] is None
    assert cards["orchestrator"]["current_task"]["task_id"] == "t-orch"
    assert len(cards["orchestrator"]["recent_actions"]) == 3
    assert [a["summary"] for a in cards["orchestrator"]["recent_actions"]] == [
        "tool_call_3",
        "tool_call_2",
        "tool_call_1",
    ]
    assert cards["orchestrator"]["recent_actions"][0]["is_error"] is True

    assert cards["planner"]["state"] == "queued"
    assert cards["planner"]["queue_position"] == 1

    assert cards["researcher"]["state"] == "waiting"

    assert cards["literature"]["state"] == "interrupted"
    assert cards["literature"]["pending"]["attention_tasks"] == 1
    assert cards["literature"]["pending"]["total"] == 1

    assert cards["auditor"]["state"] == "waiting"
    assert cards["auditor"]["pending"]["review_tasks"] == 1
    assert cards["auditor"]["pending"]["total"] == 1


def test_budget_exhausted_moves_ready_task_to_waiting(tmp_path):
    bench = Bench(tmp_path)
    alice = bench.user("alice")
    bench.seed_round_as("alice")
    pid = bench.project_id
    bench.budget.set(pid, Budget(max_calls=0, max_cost=0.0))
    bench.tasks.create(_task("t-orch", pid, "orchestrator", "Waiting for budget"))

    body = alice.get(f"/wb/projects/{pid}/agents").json()
    cards = _by_role(body)
    assert cards["orchestrator"]["state"] == "waiting"
    assert body["budget"]["calls_left"] == 0


def test_agents_endpoint_auth_and_multi_user_isolation(tmp_path):
    bench = Bench.full(tmp_path)
    alice = bench.user("alice")
    bob = bench.user("bob")
    root = bench.user("root", "admin")
    bench.pending_as("alice")
    pid = bench.project_id

    # Unauthenticated -> 401
    unauth = bench.lan.get(f"/wb/projects/{pid}/agents")
    assert unauth.status_code == 401
    assert unauth.json()["detail"]["code"] == "session"

    # Model role token -> 403 model_role
    model_resp = bench.lan.get(f"/wb/projects/{pid}/agents", headers=bench.model("planner"))
    assert model_resp.status_code == 403
    assert model_resp.json()["detail"]["code"] == "model_role"

    # User B cannot read User A's project agents; answer matches non-existent project identically
    twin = bench.absent_twin()
    bob_twin = twin.user("bob")
    seen = bob.get(f"/wb/projects/{pid}/agents")
    absent = bob_twin.get(f"/wb/projects/{pid}/agents")
    assert (seen.status_code, seen.json()) == (absent.status_code, absent.json())
    assert seen.status_code == 409
    assert seen.json()["detail"]["reason"] == "record_not_found"

    # Owner and admin succeed
    alice_body = alice.get(f"/wb/projects/{pid}/agents").json()
    assert alice_body["project_id"] == pid
    assert any(c["device_id"] == "SIMULATED" for c in alice_body["chambers"])

    root_resp = root.get(f"/wb/projects/{pid}/agents")
    assert root_resp.status_code == 200
    assert root_resp.json()["project_id"] == pid


@pytest.mark.parametrize("role", ["planner", "analyst"])
def test_agents_refuses_model_role_token_in_single_user_mode(tmp_path, role):
    bench = Bench(tmp_path)
    bench.seed_round_as("alice")
    resp = bench.lan.get(f"/wb/projects/{bench.project_id}/agents", headers=bench.model(role))
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "model_role"
