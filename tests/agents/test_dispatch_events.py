"""Tests for Dispatcher and runtime_agents instant SSE event emission callbacks."""

from __future__ import annotations

import asyncio

from growbridge.agents.llm import ModelReply
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import Settings
from growbridge.ports import Actor
from growbridge.runtime import build_runtime
from growbridge.runtime_agents import make_dispatcher, run_agents
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport


class _OneShotClient:
    def __init__(self, text: str) -> None:
        self._text = text

    async def create(
        self,
        *,
        model: str,
        system: str,
        messages,
        tools,
        max_tokens: int,
        effort: str,
    ) -> ModelReply:
        del model, system, messages, tools, max_tokens, effort
        return ModelReply(
            stop_reason="end_turn",
            text=self._text,
            content=[{"type": "text", "text": self._text}],
            input_tokens=20,
            output_tokens=20,
        )


async def _make_runtime(tmp_path):
    settings = Settings(
        device="SIM-01",
        token="test-token-events-1234567890",
        data_dir=tmp_path / "data",
        controls_enabled=True,
        auto_research=True,
    )
    clock = FakeClock()
    sim = SimulatedTransport()
    runtime = build_runtime(settings, lambda _: sim, clock, channels={})
    runtime.control.register_host()
    await runtime.start()
    actor = Actor(kind="operator", id="alice", reauth_at=clock.now())
    project_id = runtime.workflow.create_project("SSE Event Test", actor)
    runtime.budget.set(project_id, Budget(max_calls=20, max_cost=5.0))
    return runtime, project_id


async def test_dispatcher_on_event_callback_and_error_isolation(tmp_path):
    """Dispatcher emits bot.state on reply write/completion and survives callback errors."""
    runtime, project_id = await _make_runtime(tmp_path)
    recorded: list[tuple[str, dict, str | None, bool]] = []
    try:
        dispatcher = make_dispatcher(
            runtime,
            _OneShotClient("Ready to design your trial."),
            tmp_path / "work",
            on_event=lambda etype, payload, pid, needs: recorded.append(
                (etype, dict(payload), pid, needs)
            ),
        )
        task = runtime.tasks.create(
            ResearchTask(
                id="task_evt_1",
                project_id=project_id,
                question="Help design lettuce trial",
                owner_role="orchestrator",
                budget=Budget(max_calls=5, max_cost=1.0),
                trigger_event_id="goal:evt-1",
                correlation_id="corr-evt-1",
                language="en",
            )
        )
        assert await run_agents(runtime, dispatcher) == 1
        assert len(recorded) == 2
        turn_evt, end_evt = recorded
        assert turn_evt[0] == "bot.state"
        assert turn_evt[2] == project_id
        assert turn_evt[1]["role"] == "orchestrator"
        assert turn_evt[1]["has_reply"] is True
        assert turn_evt[3] is False

        assert end_evt[0] == "bot.state"
        assert end_evt[2] == project_id
        assert end_evt[1]["task_id"] == task.id
        assert end_evt[1]["state"] == "done"
        assert end_evt[3] is False

        # A raising on_event callback must never break task completion
        def _boom(_etype, _payload, _pid, _needs):
            raise RuntimeError("injected sink error")

        failing_dispatcher = make_dispatcher(
            runtime,
            _OneShotClient("Still completes cleanly."),
            tmp_path / "work2",
            on_event=_boom,
        )
        task2 = runtime.tasks.create(
            ResearchTask(
                id="task_evt_2",
                project_id=project_id,
                question="Second question",
                owner_role="orchestrator",
                budget=Budget(max_calls=5, max_cost=1.0),
                trigger_event_id="goal:evt-2",
                correlation_id="corr-evt-2",
                language="en",
            )
        )
        assert await run_agents(runtime, failing_dispatcher) == 1
        assert runtime.tasks.get(task2.id).state.value == "done"
    finally:
        await runtime.stop()


async def test_make_dispatcher_publishes_to_runtime_events_and_wakes_sse_waiters(tmp_path):
    """Default make_dispatcher wiring publishes bot.state to runtime.events and wakes SSE."""
    runtime, project_id = await _make_runtime(tmp_path)
    assert runtime.events is not None
    subscription = runtime.events.subscribe()
    _, wakeup = subscription
    try:
        before_seq = runtime.events.latest_seq()
        dispatcher = make_dispatcher(
            runtime,
            _OneShotClient("Instant SSE reply."),
            tmp_path / "work-sse",
        )
        runtime.tasks.create(
            ResearchTask(
                id="task_sse_1",
                project_id=project_id,
                question="Ping orchestrator",
                owner_role="orchestrator",
                budget=Budget(max_calls=5, max_cost=1.0),
                trigger_event_id="goal:sse-1",
                correlation_id="corr-sse-1",
                language="en",
            )
        )
        assert await run_agents(runtime, dispatcher) == 1

        # Waiter was woken immediately by publish_best_effort
        await asyncio.wait_for(wakeup.wait(), timeout=1.0)
        new_events = runtime.events.after(before_seq, project_id=project_id)
        bot_events = [e for e in new_events if e.event_type == "bot.state"]
        assert len(bot_events) >= 2
        assert any(e.payload.get("has_reply") is True for e in bot_events)
        assert any(e.payload.get("state") == "done" for e in bot_events)
    finally:
        runtime.events.unsubscribe(subscription)
        await runtime.stop()


async def test_dispatcher_emits_needs_you_when_task_needs_attention(tmp_path):
    """Tasks ending in NEEDS_ATTENTION emit bot.state with needs_you=True."""
    runtime, project_id = await _make_runtime(tmp_path)
    recorded: list[tuple[str, dict, str | None, bool]] = []
    try:
        # Planner ends with plain text (no save_plan_draft) -> NEEDS_ATTENTION
        dispatcher = make_dispatcher(
            runtime,
            _OneShotClient("Draft summary without saved run sheet yet."),
            tmp_path / "work-attn",
            on_event=lambda etype, payload, pid, needs: recorded.append(
                (etype, dict(payload), pid, needs)
            ),
        )
        runtime.tasks.create(
            ResearchTask(
                id="task_planner_attn",
                project_id=project_id,
                question="Draft a plan",
                owner_role="planner",
                budget=Budget(max_calls=5, max_cost=1.0),
                trigger_event_id="plan-attn-1",
                correlation_id="corr-attn-1",
                language="en",
            )
        )
        assert await run_agents(runtime, dispatcher) == 1
        end_events = [item for item in recorded if item[1].get("state") == "needs_attention"]
        assert len(end_events) == 1
        assert end_events[0][2] == project_id
        assert end_events[0][3] is True
    finally:
        await runtime.stop()


async def test_multi_user_bot_state_events_are_strictly_isolated(tmp_path):
    """Alice's Dispatcher bot.state SSE events never appear on Bob's event stream."""
    from growbridge.workbench.events import actor_sees_event

    settings = Settings(
        device="SIM-01",
        token="test-token-multi-sse-123456",
        data_dir=tmp_path / "data-multi",
        controls_enabled=True,
        auto_research=True,
        multi_user=True,
    )
    clock = FakeClock()
    sim = SimulatedTransport()
    runtime = build_runtime(settings, lambda _: sim, clock, channels={})
    runtime.control.register_host()
    await runtime.start()
    try:
        alice = Actor(kind="operator", id="alice", reauth_at=clock.now(), role="user")
        bob = Actor(kind="operator", id="bob", reauth_at=clock.now(), role="user")
        alice_pid = runtime.workflow.create_project("Alice Study", alice)
        runtime.workflow.create_project("Bob Study", bob)
        runtime.budget.set(alice_pid, Budget(max_calls=10, max_cost=5.0))

        before_seq = runtime.events.latest_seq()
        dispatcher = make_dispatcher(
            runtime,
            _OneShotClient("Alice private reply."),
            tmp_path / "work-multi",
        )
        runtime.tasks.create(
            ResearchTask(
                id="task_alice_private",
                project_id=alice_pid,
                question="Private Alice goal",
                owner_role="orchestrator",
                budget=Budget(max_calls=5, max_cost=1.0),
                trigger_event_id="goal:alice-priv",
                correlation_id="corr-alice-priv",
                language="en",
            )
        )
        assert await run_agents(runtime, dispatcher) == 1
        new_events = runtime.events.after(before_seq)
        assert new_events
        access = runtime.workflow.access
        assert all(actor_sees_event(access, alice, ev) for ev in new_events)
        assert not any(actor_sees_event(access, bob, ev) for ev in new_events)
    finally:
        await runtime.stop()
