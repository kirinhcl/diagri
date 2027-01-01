"""Tests for one-step welcome project creation on POST /wb/projects."""

import re

from workbench_support import Bench

from growbridge.agents.handlers_orchestrator import ROLE as ORCHESTRATOR
from growbridge.workflow import permissions

GOAL = "does more light speed up canopy growth?"


def _detail(response) -> dict:
    return response.json()["detail"]


def test_bare_create_project_keeps_budget_unset_and_conversation_empty(bench, operator):
    project_id = bench.post(operator, "/wb/projects", {"name": "bare series"}).json()["project_id"]

    assert bench.budget.usage(project_id) is None
    assert bench.conversation.entries(project_id) == ()
    refused = bench.post(operator, "/wb/goals", {"project_id": project_id, "goal": GOAL})
    assert refused.status_code == 403 and _detail(refused)["reason"] == "budget_not_set"


def test_welcome_project_sets_default_budget_greeting_and_sse_without_fresh_reauth(
    bench, operator, monkeypatch
):
    # Tighten REAUTH_SECONDS and age past it to prove welcome creation needs no Fresh reauth.
    monkeypatch.setattr(permissions, "REAUTH_SECONDS", 300)
    bench.clock.advance(600)

    created = bench.post(
        operator,
        "/wb/projects",
        {"name": "Lettuce Red-Blue", "language": "zh", "welcome": True},
    )
    assert created.status_code == 200
    project_id = created.json()["project_id"]

    usage = bench.budget.usage(project_id)
    assert usage is not None
    assert (usage.max_calls, usage.max_cost) == (200, 20.0)

    entries = bench.conversation.entries(project_id)
    assert len(entries) == 1
    assert entries[0].role == ORCHESTRATOR
    assert entries[0].kind == "reply"
    assert entries[0].detail == {"final": True, "guided_welcome": True}
    assert "Lettuce Red-Blue" in entries[0].text
    # Zero internal leak patterns (snake_case, 32-char hex ids, UUIDs)
    assert not re.search(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", entries[0].text)
    assert not re.search(r"(?<![0-9a-f])[0-9a-f]{32,}(?![0-9a-f])", entries[0].text, re.I)

    # A follow-up goal succeeds immediately with the initialized budget.
    goal_resp = bench.post(operator, "/wb/goals", {"project_id": project_id, "goal": GOAL})
    assert goal_resp.status_code == 200

    # A bot.state SSE event was recorded for the welcome project.
    events = bench.router.events.after(0, project_id=project_id)
    assert any(ev.event_type == "bot.state" and ev.payload.get("welcome") is True for ev in events)


def test_welcome_project_names_claimed_and_free_chambers_in_multi_user_mode(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    try:
        alice = bench.user("alice")

        # No chambers claimed yet -> lists free chambers in English
        r1 = bench.post(
            alice,
            "/wb/projects",
            {"name": "Basil Trial", "language": "en", "welcome": True},
        )
        assert r1.status_code == 200
        pid1 = r1.json()["project_id"]
        msg1 = bench.conversation.entries(pid1)[0].text
        assert "Greenhouse 1" in msg1 and "Greenhouse 2" in msg1
        assert not re.search(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", msg1)

        # Claim Greenhouse 1 -> lists claimed and remaining free chambers in Chinese
        lock_resp = bench.post(alice, "/wb/greenhouses/lock", {"greenhouse_ids": ["gh-01"]})
        assert lock_resp.status_code == 200
        r2 = bench.post(
            alice,
            "/wb/projects",
            {"name": "番茄对比", "language": "zh", "welcome": True},
        )
        assert r2.status_code == 200
        pid2 = r2.json()["project_id"]
        msg2 = bench.conversation.entries(pid2)[0].text
        assert "已认领培养箱：Greenhouse 1" in msg2
        assert "Greenhouse 2" in msg2
        assert not re.search(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", msg2)
    finally:
        bench.db.close()
