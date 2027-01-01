"""Tests for the offline interactive AI experimental-design guidance engine."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import Settings
from growbridge.guide.advisor import GuideAdvisor
from growbridge.guide.draft_tool import DRAFT_TOOL
from growbridge.ports import Actor
from growbridge.runtime import build_runtime
from growbridge.runtime_agents import make_dispatcher, run_agents
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.guided_client import (
    GuidedDesignModelClient,
    _detect_role,
    _sanitize_operator_text,
)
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
    "i18nKey": re.compile(
        r"\b(?:chat|ws|nav|state|report|stage|round|project|guide|error)\.[A-Za-z]+"
    ),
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


@pytest.mark.parametrize(
    ("utterance", "expected_snippets"),
    [
        ("我想用CH-01和CH-02做生菜CO2浓度对比", ("CH-01", "CH-02", "生菜", "CO2")),
        ("用CH-03和CH-04测试不同VPD对生菜的影响", ("CH-03", "CH-04", "生菜", "VPD")),
        ("用CH-01和CH-02做生菜PPFD对比", ("CH-01", "CH-02", "生菜", "PPFD")),
        ("用CH-01和CH-02做生菜RH对比", ("CH-01", "CH-02", "生菜", "湿度")),
        ("用CH-01和CH-02做生菜VWC对比", ("CH-01", "CH-02", "生菜", "VWC")),
        ("用CH-01和CH-02种lettuce对比温度", ("CH-01", "CH-02", "生菜", "温度")),
    ],
)
async def test_cjk_adjacent_ascii_keywords_and_chambers_are_recognized(
    tmp_path, utterance, expected_snippets
):
    """CJK text directly adjacent to ASCII tokens (CH-01, CO2, VPD, PPFD, RH, VWC, lettuce)
    must be parsed without requiring spaces."""
    runtime, project_id = await _make_runtime(tmp_path)
    client = GuidedDesignModelClient()
    try:
        dispatcher = make_dispatcher(
            runtime,
            client,
            tmp_path / "work-cjk",
            chambers_for_project=lambda _pid: (),
        )
        _submit_user_message(runtime, project_id, utterance, seq_idx=1, language="zh")
        assert await run_agents(runtime, dispatcher) == 1
        reply = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert "实验设计方案草稿" in reply
        for snippet in expected_snippets:
            assert snippet in reply, f"expected {snippet!r} in:\n{reply}"
        _assert_no_leaks(reply)
    finally:
        await runtime.stop()


def test_sanitizer_strips_unclosed_nested_json_and_i18n_keys():
    """Truncated/unclosed JSON and dotted i18n keys must never bypass _sanitize_operator_text."""
    raw = (
        'Summary {"nested": {"a": 1}} trailing {"unclosed": "value without brace '
        "and chat.pending ws.title task_9d38ffa4ca3049948194e0b60315c650"
    )
    cleaned = _sanitize_operator_text(raw)
    _assert_no_leaks(cleaned)
    assert "Summary" in cleaned


async def test_parameter_revision_overrides_old_values_and_never_false_delegates(tmp_path):
    """Revising parameters with '好的，不过改成...' updates the draft (overriding old values)
    without prematurely delegating; polite thanks after delegation never re-delegates."""
    runtime, project_id = await _make_runtime(tmp_path)
    client = GuidedDesignModelClient()
    try:
        dispatcher = make_dispatcher(
            runtime,
            client,
            tmp_path / "work-revise",
            chambers_for_project=lambda _pid: ("CH-01", "CH-02"),
        )
        # Turn 1: initial draft with 220 & 380 PPFD, 21 days
        _submit_user_message(
            runtime,
            project_id,
            "生菜，对比光照强度 220 和 380 μmol/m²/s，周期 21 天",
            seq_idx=1,
            language="zh",
        )
        assert await run_agents(runtime, dispatcher) == 1
        r1 = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert "220" in r1 and "380" in r1 and "21 天" in r1

        # Turn 2: starts with '好的' but revises PPFD to 250 & 350 and duration to 28 days
        _submit_user_message(
            runtime,
            project_id,
            "好的，不过我想把光照改成 250 和 350 μmol/m²/s，周期改成 28 天",
            seq_idx=2,
            language="zh",
        )
        assert await run_agents(runtime, dispatcher) == 1
        assert [t for t in runtime.tasks.list(project_id) if t.owner_role == "planner"] == []
        r2 = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert "实验设计方案草稿" in r2
        assert "250" in r2 and "350" in r2 and "28 天" in r2
        assert "220" not in r2 and "380" not in r2
        _assert_no_leaks(r2)

        # Turn 3: explicit confirmation delegates once
        _submit_user_message(
            runtime, project_id, "确认方案，交给规划助手", seq_idx=3, language="zh"
        )
        assert await run_agents(runtime, dispatcher) == 1  # orchestrator delegates
        assert await run_agents(runtime, dispatcher) == 1  # planner runs
        assert await run_agents(runtime, dispatcher) == 1  # orchestrator follow-up
        assert len([t for t in runtime.tasks.list(project_id) if t.owner_role == "planner"]) == 1

        # Turn 4: polite thank-you must NOT trigger duplicate delegation
        _submit_user_message(runtime, project_id, "好的，谢谢！", seq_idx=4, language="zh")
        assert await run_agents(runtime, dispatcher) == 1
        assert len([t for t in runtime.tasks.list(project_id) if t.owner_role == "planner"]) == 1
        r4 = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert "不客气" in r4
        _assert_no_leaks(r4)
    finally:
        await runtime.stop()


@pytest.mark.parametrize(
    ("lang", "prompt", "expected_phrase"),
    [
        ("zh", "你好，我想开始一个实验", "暂无空闲培养箱"),
        ("en", "Hi, I want to start an experiment", "0 free chambers available"),
    ],
)
async def test_zero_free_chambers_reported_honestly(tmp_path, lang, prompt, expected_phrase):
    """When all 6 chambers are occupied, Step 1 must NOT fabricate CH-01 ~ CH-06 as free."""
    runtime, project_id = await _make_runtime(tmp_path)
    client = GuidedDesignModelClient(free_chambers_provider=lambda: ())
    try:
        dispatcher = make_dispatcher(
            runtime,
            client,
            tmp_path / "work-full",
            chambers_for_project=lambda _pid: (),
        )
        _submit_user_message(runtime, project_id, prompt, seq_idx=1, language=lang)
        assert await run_agents(runtime, dispatcher) == 1
        reply = [e.text for e in runtime.conversation.entries(project_id) if e.kind == "reply"][-1]
        assert expected_phrase in reply
        assert "CH-01 ~ CH-06" not in reply
        _assert_no_leaks(reply)
    finally:
        await runtime.stop()


async def test_guided_client_fulfills_guide_advisor_draft_tool_contract(tmp_path):
    """Direct GuideAdvisor invocation with GuidedDesignModelClient returns a valid draft call."""
    runtime, project_id = await _make_runtime(tmp_path)
    try:
        advisor = GuideAdvisor(GuidedDesignModelClient(), runtime.budget)
        asked = await advisor.ask(
            project_id,
            "Does higher PPFD accelerate lettuce canopy growth?",
            DRAFT_TOOL,
        )
        assert asked.ok is True
        assert asked.tool_input is not None
        assert asked.tool_input["crop"]["scientific_names"] == ["Lactuca sativa"]
        assert asked.tool_input["hypothesis"]
    finally:
        await runtime.stop()


async def test_blank_and_long_inputs_and_research8_role_detection(tmp_path):
    """Blank/oversized inputs stay leak-free and research-8 specialist roles are detected."""
    assert _detect_role("You are the phenotyping specialist...", set()) == "phenotyper"
    assert _detect_role("You are the cross-chamber coordinator...", set()) == "coordinator"
    assert _detect_role("You are the literature agent...", set()) == "literature"
    assert _detect_role("You are a dedicated per-chamber steward...", set()) == "steward"

    runtime, project_id = await _make_runtime(tmp_path)
    client = GuidedDesignModelClient()
    try:
        dispatcher = make_dispatcher(
            runtime,
            client,
            tmp_path / "work-edge",
            chambers_for_project=lambda _pid: ("CH-01", "CH-02"),
        )
        _submit_user_message(runtime, project_id, "   ", seq_idx=1, language="zh")
        _submit_user_message(
            runtime,
            project_id,
            '{"unclosed": "json ' + ("生菜光照实验 " * 600),
            seq_idx=2,
            language="zh",
        )
        assert await run_agents(runtime, dispatcher) == 2
        for entry in runtime.conversation.entries(project_id):
            if entry.kind == "reply":
                _assert_no_leaks(entry.text)
    finally:
        await runtime.stop()
