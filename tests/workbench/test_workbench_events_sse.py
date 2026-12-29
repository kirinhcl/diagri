"""Tests for SSE event streams (/wb/projects/{project_id}/events and /wb/me/events):
monotonic IDs, Last-Event-ID replay, heartbeat, live push, auth, and multi-user isolation."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from workbench_support import LAN_HOST, LAN_PORT, SECRET, Bench

from growbridge.archive.models import Budget
from growbridge.workbench import events as events_mod
from growbridge.workbench.auth import SESSION_SECONDS


@pytest.mark.asyncio
async def test_replay_rechecks_session_between_events_in_the_same_batch(tmp_path):
    bench = Bench(tmp_path)
    bench.operators.add("alice", SECRET, "user")
    bench.seed_round_as("alice")
    actor = bench.actor("alice")
    for i in range(2):
        bench.router.events.publish("bot.report", {"index": i}, project_id=bench.project_id)

    class ConnectedRequest:
        async def is_disconnected(self):
            return False

    stream = events_mod._event_stream(
        ConnectedRequest(),
        bench.router.events,
        cursor=0,
        project_id=bench.project_id,
        needs_you_only=False,
        access=None,
        resolve_actor=lambda: actor,
        follow=False,
        max_events=None,
        heartbeat_seconds=20,
    )
    async with asyncio.timeout(5):
        assert (await anext(stream)).startswith("retry:")
        assert "bot.report" in await anext(stream)
        actor = None
        with pytest.raises(StopAsyncIteration):
            await anext(stream)


def _parse_sse(body: str) -> tuple[list[dict], list[str]]:
    """Parse raw SSE wire text into (events, comments)."""
    events: list[dict] = []
    comments: list[str] = []
    for block in body.split("\n\n"):
        lines = [line for line in block.splitlines() if line != ""]
        if not lines:
            continue
        event_id = None
        event_name = None
        data_lines: list[str] = []
        for line in lines:
            if line.startswith(":"):
                comments.append(line[1:].strip())
            elif line.startswith("id:"):
                event_id = line.split(":", 1)[1].strip()
            elif line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append(
                {
                    "id": event_id,
                    "event": event_name,
                    "data": json.loads("\n".join(data_lines)),
                }
            )
    return events, comments


def test_project_sse_replay_last_event_id_and_heartbeat(tmp_path):
    bench = Bench(tmp_path)
    alice = bench.user("alice")
    bench.seed_round_as("alice")
    pid = bench.project_id

    ev1 = bench.router.events.publish("bot.state", {"role": "orchestrator"}, project_id=pid)
    ev2 = bench.router.events.publish("bot.report", {"text": "round started"}, project_id=pid)
    ev3 = bench.router.events.publish(
        "action.needs_review", {"change": "ppfd"}, project_id=pid, needs_you=True
    )
    assert ev1.seq < ev2.seq < ev3.seq

    # Full replay from start
    resp = alice.get(f"/wb/projects/{pid}/events?follow=false")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-store"
    events, comments = _parse_sse(resp.text)
    assert [int(e["id"]) for e in events] == [ev1.seq, ev2.seq, ev3.seq]
    assert [e["event"] for e in events] == ["bot.state", "bot.report", "action.needs_review"]
    assert "heartbeat" in comments

    # Reconnect with Last-Event-ID header -> only strictly newer events replayed
    replayed = alice.get(
        f"/wb/projects/{pid}/events?follow=false",
        headers={"Last-Event-ID": str(ev1.seq)},
    )
    assert replayed.status_code == 200
    after_ev1, _ = _parse_sse(replayed.text)
    assert [int(e["id"]) for e in after_ev1] == [ev2.seq, ev3.seq]

    # Reconnect at latest seq -> empty replay + heartbeat comment
    caught_up = alice.get(
        f"/wb/projects/{pid}/events?follow=false",
        headers={"Last-Event-ID": str(ev3.seq)},
    )
    after_ev3, comments3 = _parse_sse(caught_up.text)
    assert after_ev3 == []
    assert "heartbeat" in comments3

    # Query param fallback & malformed Last-Event-ID header
    via_query = alice.get(f"/wb/projects/{pid}/events?follow=false&last_event_id={ev2.seq}")
    q_events, _ = _parse_sse(via_query.text)
    assert [int(e["id"]) for e in q_events] == [ev3.seq]

    bad_header = alice.get(
        f"/wb/projects/{pid}/events?follow=false",
        headers={"Last-Event-ID": "not-a-number"},
    )
    assert bad_header.status_code == 200
    all_again, _ = _parse_sse(bad_header.text)
    assert len(all_again) == 3


def test_workbench_mutations_emit_sse_events(tmp_path):
    bench = Bench.full(tmp_path)
    alice = bench.user("alice")
    bench.pending_as("alice")
    pid = bench.project_id
    bench.budget.set(pid, Budget(max_calls=5, max_cost=2.0))

    assert (
        bench.post(
            alice,
            "/wb/goals",
            {"project_id": pid, "goal": "Compare photoperiods", "request_id": "goal-sse-01"},
        ).status_code
        == 200
    )
    bench.approve(alice)
    assert bench.post(alice, "/wb/stages/stage-1/start").status_code == 200
    assert bench.post(alice, "/wb/stages/stage-1/takeover").status_code == 200

    resp = alice.get(f"/wb/projects/{pid}/events?follow=false")
    events, _ = _parse_sse(resp.text)
    kinds = [e["event"] for e in events]
    assert "bot.state" in kinds
    assert "chamber.state" in kinds
    assert "chamber.takeover" in kinds


def test_multi_user_isolation_for_project_and_me_events(tmp_path):
    bench = Bench.full(tmp_path)
    alice = bench.user("alice")
    bob = bench.user("bob")
    root = bench.user("root", "admin")

    # Alice owns project_a + gh-01 (SIMULATED); Bob owns project_b + gh-02 (AC5-2)
    bench.pending_as("alice")
    project_a = bench.project_id
    bench.lock("bob", "gh-02")
    project_b = bench.workflow.create_project("Bob's trial", bench.actor("bob"))

    bench.router.events.publish(
        "action.needs_review",
        {"note": "alice secret review"},
        project_id=project_a,
        device_id="SIMULATED",
        needs_you=True,
    )
    bench.router.events.publish(
        "bot.report",
        {"note": "alice normal report"},
        project_id=project_a,
        needs_you=False,
    )
    bench.router.events.publish(
        "chamber.takeover",
        {"note": "bob takeover"},
        project_id=project_b,
        device_id="AC5-2",
        needs_you=True,
    )

    # Bob cannot open Alice's project event stream (indistinguishable from absent project)
    twin = bench.absent_twin()
    bob_twin = twin.user("bob")
    seen = bob.get(f"/wb/projects/{project_a}/events?follow=false")
    absent = bob_twin.get(f"/wb/projects/{project_a}/events?follow=false")
    assert (seen.status_code, seen.json()) == (absent.status_code, absent.json())
    assert seen.status_code == 409
    assert "alice secret" not in seen.text

    # /wb/me/events defaults to needs_you and strictly isolates by owner
    bob_me = bob.get("/wb/me/events?follow=false")
    assert bob_me.status_code == 200
    bob_events, _ = _parse_sse(bob_me.text)
    assert len(bob_events) == 1
    assert bob_events[0]["data"]["project_id"] == project_b
    assert "alice" not in bob_me.text

    # Even with include_all=true, Bob never sees Alice's events
    bob_all = bob.get("/wb/me/events?follow=false&include_all=true")
    bob_all_events, _ = _parse_sse(bob_all.text)
    assert all(e["data"]["project_id"] == project_b for e in bob_all_events)
    assert "alice" not in bob_all.text

    # Alice sees only her needs_you event on default /wb/me/events
    alice_me = alice.get("/wb/me/events?follow=false")
    alice_events, _ = _parse_sse(alice_me.text)
    assert len(alice_events) == 1
    assert alice_events[0]["data"]["project_id"] == project_a
    assert "bob" not in alice_me.text

    # Admin sees both users' needs_you events
    root_me = root.get("/wb/me/events?follow=false")
    root_events, _ = _parse_sse(root_me.text)
    assert {e["data"]["project_id"] for e in root_events} == {project_a, project_b}


def test_events_refuse_unauthenticated_and_model_role_tokens(tmp_path):
    bench = Bench.full(tmp_path)
    bench.user("alice")
    bench.seed_round_as("alice")
    pid = bench.project_id

    for path in (f"/wb/projects/{pid}/events?follow=false", "/wb/me/events?follow=false"):
        unauth = bench.lan.get(path)
        assert unauth.status_code == 401
        assert unauth.json()["detail"]["code"] == "session"

        model_resp = bench.lan.get(path, headers=bench.model("planner"))
        assert model_resp.status_code == 403
        assert model_resp.json()["detail"]["code"] == "model_role"


@pytest.mark.asyncio
async def test_live_sse_pushes_new_events_and_heartbeats_in_real_time(tmp_path, monkeypatch):
    monkeypatch.setattr(events_mod, "DEFAULT_HEARTBEAT_SECONDS", 0.02)
    bench = Bench(tmp_path)
    bench.operators.add("alice", SECRET, "user")
    bench.seed_round_as("alice")
    pid = bench.project_id

    transport = httpx.ASGITransport(app=bench.app)
    base_url = f"http://{LAN_HOST}:{LAN_PORT}"
    headers = {"origin": base_url, "x-growbridge-ui": "1"}

    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        login = await client.post(
            "/wb/login", json={"name": "alice", "secret": SECRET}, headers=headers
        )
        assert login.status_code == 200

        received: list[str] = []

        async def publish_later():
            await asyncio.sleep(0.05)
            bench.router.events.publish("bot.report", {"msg": "live ping"}, project_id=pid)

        task = asyncio.create_task(publish_later())
        async with asyncio.timeout(5):
            async with client.stream(
                "GET",
                f"/wb/projects/{pid}/events?follow=true&max_events=1",
            ) as resp:
                assert resp.status_code == 200
                async for chunk in resp.aiter_text():
                    received.append(chunk)
        await task

    full = "".join(received)
    events, comments = _parse_sse(full)
    assert len(events) == 1
    assert events[0]["event"] == "bot.report"
    assert events[0]["data"]["payload"]["msg"] == "live ping"
    assert "heartbeat" in comments


@pytest.mark.parametrize("header", ["²", "٩", "9" * 5000, str(1 << 63), "-1"])
def test_invalid_last_event_ids_fall_back_without_integer_conversion_errors(header):
    assert events_mod.parse_last_event_id(header, None) == 0
    assert events_mod.parse_last_event_id(header, 7) == 7
    assert events_mod.parse_last_event_id("0" * 5000 + "7", None) == 7


def test_last_event_id_rejects_unicode_digits_overflow_and_small_heartbeat(tmp_path):
    bench = Bench(tmp_path)
    alice = bench.user("alice")
    bench.seed_round_as("alice")
    pid = bench.project_id
    ev1 = bench.router.events.publish("bot.state", {"role": "orchestrator"}, project_id=pid)

    # Unicode superscript digit ("²".isdigit() is True in Python) must NOT 500
    resp_unicode = alice.get(
        f"/wb/projects/{pid}/events?follow=false",
        headers={b"Last-Event-ID": "²".encode()},
    )
    assert resp_unicode.status_code == 200
    events_u, _ = _parse_sse(resp_unicode.text)
    assert [int(e["id"]) for e in events_u] == [ev1.seq]

    # SQLite int64 overflow in header must NOT 500
    resp_overflow = alice.get(
        f"/wb/projects/{pid}/events?follow=false",
        headers={"Last-Event-ID": "99999999999999999999999999"},
    )
    assert resp_overflow.status_code == 200

    # SQLite int64 overflow in query param is rejected cleanly with 422
    resp_q_overflow = alice.get(
        f"/wb/projects/{pid}/events?follow=false&last_event_id=99999999999999999999999999"
    )
    assert resp_q_overflow.status_code == 422

    # Sub-minimum heartbeat_seconds is rejected with 422 (anti-DoS)
    assert alice.get(f"/wb/projects/{pid}/events?heartbeat_seconds=0.001").status_code == 422
    assert alice.get("/wb/me/events?heartbeat_seconds=1.0").status_code == 422


def test_ahead_of_db_last_event_id_emits_stream_resync(tmp_path):
    bench = Bench(tmp_path)
    alice = bench.user("alice")
    bench.seed_round_as("alice")
    pid = bench.project_id
    ev1 = bench.router.events.publish("bot.state", {"role": "orchestrator"}, project_id=pid)

    resp = alice.get(
        f"/wb/projects/{pid}/events?follow=false",
        headers={"Last-Event-ID": "999999"},
    )
    assert resp.status_code == 200
    events, _ = _parse_sse(resp.text)
    assert len(events) == 1
    assert events[0]["event"] == "stream.resync"
    assert events[0]["data"]["payload"]["latest_seq"] == ev1.seq


def test_device_only_event_respects_locked_at_boundary(tmp_path):
    bench = Bench.full(tmp_path)
    alice = bench.user("alice")
    bob = bench.user("bob")
    bench.lock("alice", "gh-01")

    # Device-only event published while Alice holds gh-01
    bench.router.events.publish(
        "chamber.state",
        {"note": "alice device event"},
        project_id=None,
        device_id="SIMULATED",
        needs_you=True,
    )
    bench.clock.advance(60)
    # Alice releases gh-01 and Bob locks it later
    assert (
        bench.post(alice, "/wb/greenhouses/gh-01/release", {"plants_removed": True}).status_code
        == 200
    )
    bench.clock.advance(10)
    bench.lock("bob", "gh-01")
    bench.clock.advance(5)
    ev_bob = bench.router.events.publish(
        "chamber.state",
        {"note": "bob device event"},
        project_id=None,
        device_id="SIMULATED",
        needs_you=True,
    )

    resp = bob.get("/wb/me/events?follow=false&include_all=true")
    assert resp.status_code == 200
    events, _ = _parse_sse(resp.text)
    assert [int(e["id"]) for e in events] == [ev_bob.seq]
    assert "alice device event" not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_kind", ["logout", "expire", "disable", "reset_secret", "recovery"])
@pytest.mark.parametrize("stream_scope", ["project", "me"])
async def test_active_sse_closes_immediately_when_session_invalidated(
    tmp_path, monkeypatch, revoke_kind, stream_scope
):
    monkeypatch.setattr(events_mod, "DEFAULT_HEARTBEAT_SECONDS", 0.03)
    bench = Bench.full(tmp_path)
    bench.operators.add("alice", SECRET, "user")
    bench.operators.add("root", SECRET, "admin")
    bench.seed_round_as("alice")
    pid = bench.project_id

    transport = httpx.ASGITransport(app=bench.app)
    base_url = f"http://{LAN_HOST}:{LAN_PORT}"
    headers = {"origin": base_url, "x-growbridge-ui": "1"}

    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        assert (
            await client.post(
                "/wb/login", json={"name": "alice", "secret": SECRET}, headers=headers
            )
        ).status_code == 200

        async def revoke_and_publish():
            await asyncio.sleep(0.03)
            if revoke_kind == "logout":
                await client.post("/wb/logout", headers=headers)
            elif revoke_kind == "expire":
                bench.clock.advance(SESSION_SECONDS + 5)
            elif revoke_kind == "disable":
                bench.operators.disable("alice", by="root")
                bench.router.events.notify_waiters()
            elif revoke_kind == "reset_secret":
                bench.operators.reset_secret("alice", "new secret phrase 1234", by="root")
                bench.router.events.notify_waiters()
            elif revoke_kind == "recovery":
                bench.control.bump_recovery("SSE revocation test")
                bench.router.events.notify_waiters()
            bench.router.events.publish(
                "bot.report", {"secret": "must-not-deliver"}, project_id=pid, needs_you=True
            )

        stream_path = (
            f"/wb/projects/{pid}/events?follow=true"
            if stream_scope == "project"
            else "/wb/me/events?follow=true"
        )
        received: list[str] = []
        async with asyncio.timeout(5):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(revoke_and_publish())
                async with client.stream("GET", stream_path) as resp:
                    assert resp.status_code == 200
                    async for chunk in resp.aiter_text():
                        received.append(chunk)
        assert "must-not-deliver" not in "".join(received)
