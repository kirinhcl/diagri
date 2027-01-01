"""Tests for the offline interactive AI experimental-design guidance engine."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import Settings
from growbridge.ports import Actor
from growbridge.runtime import build_runtime
from growbridge.runtime_agents import make_dispatcher, run_agents
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.guided_client import GuidedDesignModelClient
from growbridge.workflow.states import TaskState

# Mirrors tests/web/support/leaks.mjs so operator replies never leak internal tokens.
LEAK_PATTERNS = {
    "snake": re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b"),
    "hexId": re.compile(r"(?<![0-9a-f])[0-9a-f]{32,}(?![0-9a-f])", re.IGNORECASE),
    "uuid": re.compile(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        re.IGNORECASE,
    ),
    "epoch": re.compile(r"\b1\d{9}(?:\.\d+)?\b"),
    "payload": re.compile(r"\{\s*\""),
}


def _assert_no_leaks(text: str) -> None:
    for kind, pattern in LEAK_PATTERNS.items():
        match = pattern.search(text)
        assert match is None, f"leak ({kind}: {match.group(0)!r}) in reply:\n{text}"


async def _make_runtime(tmp_path: Path):
    settings = Settings(
        device="CH-01",
        token="test-token-guided-client-123456",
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
    project_id = runtime.workflow.create_project("Guided Lettuce Study", actor)
    runtime.budget.set(project_id, Budget(max_calls=50, max_cost=10.0))
    return runtime, project_id


def _submit_user_message(
    runtime,
    project_id: str,
    text: str,
    *,
    seq_idx: int,
    language: str,
) -> ResearchTask:
    task = ResearchTask(
        id=f"task_user_{seq_idx}",
        project_id=project_id,
        question=text,
        owner_role="orchestrator",
        budget=Budget(max_calls=10, max_cost=2.0),
        trigger_event_id=f"goal:req-{seq_idx}",
        correlation_id=f"corr-{seq_idx}",
        language=language,
    )
    stored = runtime.tasks.create(task)
    runtime.conversation.add(
        project_id,
        "user",
        "message",
        text,
        stored.id,
        {"operator": "alice", "round_id": None},
    )
    return stored


async def test_chinese_multi_turn_guided_flow_and_planner_delegation(tmp_path):
    """Full Chinese multi-turn flow: Step 1 (no chambers) -> Step 2 (claimed + crop) ->
    Step 3 (structured draft) -> confirm -> real delegate_task to planner -> follow-up."""
    runtime, project_id = await _make_runtime(tmp_path)
    claimed_state: list[str] = []
    client = GuidedDesignModelClient(
        free_chambers_provider=lambda: ("CH-01", "CH-02", "CH-03", "CH-04", "CH-05", "CH-06")
    )
    try:
        dispatcher = make_dispatcher(
            runtime,
            client,
            tmp_path / "work",
            chambers_for_project=lambda _pid: tuple(claimed_state),
        )

        # Turn 1: User has NOT claimed any chamber yet -> Step 1 lists CH-01 ~ CH-06
        _submit_user_message(
            runtime, project_id, "你好，我想开始设计一个实验", seq_idx=1, language="zh"
        )
        assert await run_agents(runtime, dispatcher) == 1
        entries = runtime.conversation.entries(project_id)
        reply1 = [e for e in entries if e.kind == "reply" and e.role == "orchestrator"][-1].text
        assert "CH-01 ~ CH-06" in reply1
        assert "认领" in reply1
        _assert_no_leaks(reply1)

        # Turn 2: User claims CH-01 & CH-02 and names crop only -> Step 2 asks for factor & duration
        claimed_state.extend(["CH-01", "CH-02"])
        _submit_user_message(
            runtime, project_id, "我已经认领了两台箱子，想种生菜", seq_idx=2, language="zh"
        )
        assert await run_agents(runtime, dispatcher) == 1
        entries = runtime.conversation.entries(project_id)
        reply2 = [e for e in entries if e.kind == "reply" and e.role == "orchestrator"][-1].text
        assert "CH-01" in reply2 and "CH-02" in reply2
        assert "生菜" in reply2
        assert "Lactuca sativa" in reply2
        assert "示例回复" in reply2
        _assert_no_leaks(reply2)

        # Turn 3: User provides factor & cycle -> Step 3 structured control vs treatment table
        _submit_user_message(
            runtime,
            project_id,
            "对比光照强度 220 和 380 μmol/m²/s，周期 21 天",
            seq_idx=3,
            language="zh",
        )
        assert await run_agents(runtime, dispatcher) == 1
        entries = runtime.conversation.entries(project_id)
        reply3 = [e for e in entries if e.kind == "reply" and e.role == "orchestrator"][-1].text
        assert "实验设计方案草稿" in reply3
        assert "对照组" in reply3 and "处理组" in reply3
        assert "220" in reply3 and "380" in reply3
        assert "21 天" in reply3
        assert "| 组别 |" in reply3
        _assert_no_leaks(reply3)

        # Turn 4: Confirm -> Orchestrator calls delegate_task -> Planner runs -> Follow-up
        _submit_user_message(
            runtime, project_id, "确认方案，交给规划助手生成草案", seq_idx=4, language="zh"
        )
        assert await run_agents(runtime, dispatcher) == 1  # Orchestrator delegates to planner

        tasks = runtime.tasks.list(project_id)
        planner_tasks = [t for t in tasks if t.owner_role == "planner"]
        assert len(planner_tasks) == 1
        assert planner_tasks[0].state is TaskState.IN_PROGRESS

        assert await run_agents(runtime, dispatcher) == 1  # Planner inspects & writes draft summary
        assert await run_agents(runtime, dispatcher) == 1  # Orchestrator handles follow-up task

        all_entries = runtime.conversation.entries(project_id)
        tool_names = [e.text for e in all_entries if e.kind == "tool"]
        assert "delegate_task" in tool_names
        assert "list_project_rounds" in tool_names
        assert not (set(tool_names) & CONTROL_TOOLS)

        planner_replies = [e.text for e in all_entries if e.kind == "reply" and e.role == "planner"]
        assert planner_replies
        assert any("规划助手" in text and "生菜" in text for text in planner_replies)

        final_orch_reply = [
            e.text for e in all_entries if e.kind == "reply" and e.role == "orchestrator"
        ][-1]
        assert "规划助手" in final_orch_reply
        assert "下一步" in final_orch_reply

        # Every single bot reply in the entire conversation must be 100% leak-free
        for entry in all_entries:
            if entry.kind == "reply":
                _assert_no_leaks(entry.text)
    finally:
        await runtime.stop()


async def test_english_multi_turn_guided_flow_with_planned_count_and_timothy(tmp_path):
    """English flow where operator states planned chamber count before claiming, designs a
    Timothy grass CO2 experiment, and delegates to planner."""
    runtime, project_id = await _make_runtime(tmp_path)
    client = GuidedDesignModelClient(
        free_chambers_provider=lambda: ("CH-01", "CH-02", "CH-05", "CH-06")
    )
    try:
        dispatcher = make_dispatcher(
            runtime,
            client,
            tmp_path / "work-en",
            chambers_for_project=lambda _pid: (),
        )

        # Turn 1: Unclaimed chambers -> lists actual free chambers from provider
        _submit_user_message(
            runtime, project_id, "Hi, help me design a new experiment.", seq_idx=1, language="en"
        )
        assert await run_agents(runtime, dispatcher) == 1
        r1 = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert "Step 1: Select Growth Chambers" in r1
        assert "CH-01, CH-02, CH-05, CH-06" in r1
        _assert_no_leaks(r1)

        # Turn 2: User replies with planned count only -> moves naturally into Step 2
        _submit_user_message(
            runtime, project_id, "I plan to use 4 chambers.", seq_idx=2, language="en"
        )
        assert await run_agents(runtime, dispatcher) == 1
        r2 = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert "Step 2: Define Crop & Research Goal" in r2
        assert "4 chambers" in r2
        _assert_no_leaks(r2)

        # Turn 3: User names timothy grass + CO2 + 4 weeks -> structured 2-rep vs 2-rep draft
        _submit_user_message(
            runtime,
            project_id,
            "Timothy grass comparing CO2 450 ppm vs 1000 ppm for 4 weeks.",
            seq_idx=3,
            language="en",
        )
        assert await run_agents(runtime, dispatcher) == 1
        r3 = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert "Experimental Design Draft" in r3
        assert "Timothy grass" in r3 and "Phleum pratense" in r3
        assert "450 ppm" in r3 and "1000 ppm" in r3
        assert "28 days" in r3
        assert "2 reps" in r3
        _assert_no_leaks(r3)

        # Turn 4: Confirm -> delegate_task -> planner -> follow-up in English
        _submit_user_message(
            runtime,
            project_id,
            "Looks good, confirm and delegate to planner.",
            seq_idx=4,
            language="en",
        )
        assert await run_agents(runtime, dispatcher) == 1
        assert await run_agents(runtime, dispatcher) == 1
        assert await run_agents(runtime, dispatcher) == 1

        entries = runtime.conversation.entries(project_id)
        planner_replies = [e.text for e in entries if e.kind == "reply" and e.role == "planner"]
        assert planner_replies
        assert any("Planner" in t and "Timothy grass" in t for t in planner_replies)

        final_reply = [e.text for e in entries if e.kind == "reply" and e.role == "orchestrator"][
            -1
        ]
        assert "Planner bot has finished" in final_reply
        for entry in entries:
            if entry.kind == "reply":
                _assert_no_leaks(entry.text)
    finally:
        await runtime.stop()


@pytest.mark.parametrize(
    ("utterance", "expected_crop", "expected_token"),
    [
        ("我想用 2 台箱子做番茄高温对比实验，28 天", "番茄", "28 天"),
        ("用 2 台箱子做罗勒红蓝光谱对比，三周", "罗勒", "21 天"),
        ("用 2 台箱子做拟南芥湿度 VPD 实验，两周", "拟南芥", "14 天"),
        ("Use 2 chambers for basil irrigation deficit trial for 21 days", "Basil", "21 days"),
    ],
)
async def test_guided_client_recognizes_crops_factors_and_durations_without_leaks(
    tmp_path, utterance, expected_crop, expected_token
):
    runtime, project_id = await _make_runtime(tmp_path)
    client = GuidedDesignModelClient()
    try:
        dispatcher = make_dispatcher(
            runtime,
            client,
            tmp_path / "work-param",
            chambers_for_project=lambda _pid: ("CH-01", "CH-02"),
        )
        lang = "zh" if any("\u4e00" <= ch <= "\u9fff" for ch in utterance) else "en"
        _submit_user_message(runtime, project_id, utterance, seq_idx=1, language=lang)
        assert await run_agents(runtime, dispatcher) == 1
        reply = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert expected_crop in reply
        assert expected_token in reply
        _assert_no_leaks(reply)
    finally:
        await runtime.stop()
