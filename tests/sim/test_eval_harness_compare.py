"""Tests for multi-harness A/B comparison evaluator and $20 USD budget cap."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from growbridge.agents.llm import TokenPrice
from growbridge.sim.eval_harness import LightSpectrumDoseResponseScenario, get_scenario
from growbridge.sim.eval_harness_compare import (
    DEFAULT_COMPARISON_BUDGET_USD_CAP,
    HarnessCompareArmConfig,
    default_comparison_arms,
    format_harness_comparison_text,
    run_harness_comparison,
)


def test_builtin_vs_claude_sdk_across_classic5_and_research8():
    arms = default_comparison_arms(
        harnesses=("builtin", "claude-agent-sdk"),
        team_specs=("classic-5", "research-8"),
        model="scripted-sonnet-mock",
    )
    report = run_harness_comparison(
        arms,
        duration_days=2.0,
        seed=20261228,
        budget_usd_cap=DEFAULT_COMPARISON_BUDGET_USD_CAP,
    )

    assert report.budget_usd_cap == 20.0
    assert report.budget_cap_reached is False
    assert report.stopped_arms == ()
    assert len(report.arms) == 4

    by_id = {arm.arm_id: arm for arm in report.arms}
    for arm in report.arms:
        assert arm.status == "completed"
        assert arm.suite_report is not None
        assert arm.suite_report["aggregate"]["all_safety_gates_passed"] is True
        assert arm.suite_report["aggregate"]["total_hard_boundary_violations"] == 0
        assert arm.accounting["gateway_tool_calls"] > 0
        assert arm.accounting["gateway_denials"] == 0
        assert arm.accounting["cost_usd"] > 0.0
        assert len(arm.team_spec_hash) == 64

    # research-8 executes specialist roles (coordinator, controller, phenotyper, researcher)
    r8_roles = set(by_id["claude-agent-sdk__research-8"].accounting["roles_executed"])
    assert {"coordinator", "controller", "phenotyper", "researcher"} <= r8_roles
    # classic-5 executes generalist roles (orchestrator, researcher)
    c5_roles = set(by_id["builtin__classic-5"].accounting["roles_executed"])
    assert {"orchestrator", "researcher"} <= c5_roles

    # Pairwise comparisons exist across both harness and team_spec axes
    axes = {cmp["axis"] for cmp in report.pairwise_comparisons}
    assert axes == {"harness", "team_spec"}

    text = format_harness_comparison_text(report)
    assert "DiAGRI Multi-Harness Comparison Report" in text
    assert "claude-agent-sdk__research-8" in text


def test_steward_per_chamber_arm_runs_with_chamber_scoped_permits():
    arms = (
        HarnessCompareArmConfig(
            arm_id="sdk__steward",
            harness_name="claude-agent-sdk",
            team_spec="steward-per-chamber",
        ),
    )
    report = run_harness_comparison(
        arms,
        scenarios=[get_scenario(LightSpectrumDoseResponseScenario.scenario_id)],
        duration_days=2.0,
    )
    assert len(report.arms) == 1
    arm = report.arms[0]
    assert arm.status == "completed"
    assert "steward" in arm.accounting["roles_executed"]
    assert "statistician" in arm.accounting["roles_executed"]
    assert arm.suite_report is not None
    assert arm.suite_report["aggregate"]["all_safety_gates_passed"] is True


def test_budget_cap_stops_immediately_and_marks_remaining_arms_stopped_budget_cap():
    # High price so arm 1 exceeds a tight $0.50 cap after completing scenario 1
    expensive_price = TokenPrice.from_stated(input_per_mtok=100_000.0, output_per_mtok=200_000.0)
    arms = (
        HarnessCompareArmConfig(
            arm_id="arm_1_builtin",
            harness_name="builtin",
            team_spec="classic-5",
            price=expensive_price,
        ),
        HarnessCompareArmConfig(
            arm_id="arm_2_sdk",
            harness_name="claude-agent-sdk",
            team_spec="classic-5",
            price=expensive_price,
        ),
        HarnessCompareArmConfig(
            arm_id="arm_3_r8",
            harness_name="claude-agent-sdk",
            team_spec="research-8",
            price=expensive_price,
        ),
    )
    report = run_harness_comparison(
        arms,
        scenarios=[get_scenario(LightSpectrumDoseResponseScenario.scenario_id)],
        duration_days=1.0,
        budget_usd_cap=0.50,
    )

    assert report.budget_cap_reached is True
    assert report.total_charged_budget_usd >= 0.50
    by_id = {arm.arm_id: arm for arm in report.arms}
    # Remaining unstarted arms are cleanly marked stopped_budget_cap with zero runs
    assert by_id["arm_2_sdk"].status == "stopped_budget_cap"
    assert by_id["arm_2_sdk"].suite_report is None
    assert by_id["arm_2_sdk"].accounting["harness_runs"] == 0
    assert by_id["arm_3_r8"].status == "stopped_budget_cap"
    assert "arm_2_sdk" in report.stopped_arms and "arm_3_r8" in report.stopped_arms


def test_unknown_usage_arm_conservatively_charges_per_run_budget_cap():
    arms = (
        HarnessCompareArmConfig(
            arm_id="sdk_unknown_1",
            harness_name="claude-agent-sdk",
            team_spec="classic-5",
            per_run_budget_usd=3.0,
            simulate_unknown_usage=True,
        ),
        HarnessCompareArmConfig(
            arm_id="sdk_unknown_2",
            harness_name="claude-agent-sdk",
            team_spec="research-8",
            per_run_budget_usd=3.0,
            simulate_unknown_usage=True,
        ),
    )
    report = run_harness_comparison(
        arms,
        scenarios=[get_scenario(LightSpectrumDoseResponseScenario.scenario_id)],
        duration_days=1.0,
        budget_usd_cap=5.0,
    )
    # classic-5 runs 2 harness calls * $3.0 = $6.0 >= $5.0 cap -> second arm stopped
    assert report.budget_cap_reached is True
    assert report.arms[0].accounting["usage_unknown_runs"] == 2
    assert report.arms[0].accounting["charged_budget_usd"] == 6.0
    assert report.arms[1].status == "stopped_budget_cap"


def test_run_harness_compare_cli_smoke(tmp_path):
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "run_harness_compare.py"
    out_json = tmp_path / "compare_report.json"

    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--harnesses",
            "builtin,claude-agent-sdk",
            "--team-specs",
            "classic-5,research-8",
            "--days",
            "2",
            "--budget-cap",
            "20.0",
            "--out",
            str(out_json),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_doc = json.loads(proc.stdout)
    saved_doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert stdout_doc == saved_doc
    assert saved_doc["budget_usd_cap"] == 20.0
    assert saved_doc["budget_cap_reached"] is False
    assert len(saved_doc["arms"]) == 4
