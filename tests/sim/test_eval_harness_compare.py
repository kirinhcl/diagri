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


def test_budget_cap_stops_mid_scenario_and_never_mislabeled_completed_arm():
    # Case A: $20.0 default cap where arm 1 finishes (~$14.75) and arm 2 stops mid-scenario
    # before running all roles, while arm 3 never starts.
    # Each classic-5 scenario uses 6000 in + 1750 out tokens; at $1000/$5000 per MTok => $14.75/sc
    priced_for_20 = TokenPrice.from_stated(input_per_mtok=1000.0, output_per_mtok=5000.0)
    arms_20 = (
        HarnessCompareArmConfig(
            arm_id="arm_1_completed",
            harness_name="builtin",
            team_spec="classic-5",
            price=priced_for_20,
            per_run_budget_usd=20.0,
        ),
        HarnessCompareArmConfig(
            arm_id="arm_2_mid_stop",
            harness_name="claude-agent-sdk",
            team_spec="research-8",
            price=priced_for_20,
            per_run_budget_usd=20.0,
        ),
        HarnessCompareArmConfig(
            arm_id="arm_3_unstarted",
            harness_name="builtin",
            team_spec="research-8",
            price=priced_for_20,
            per_run_budget_usd=20.0,
        ),
    )
    report_20 = run_harness_comparison(
        arms_20,
        scenarios=[get_scenario(LightSpectrumDoseResponseScenario.scenario_id)],
        duration_days=1.0,
        budget_usd_cap=DEFAULT_COMPARISON_BUDGET_USD_CAP,
    )
    assert report_20.budget_usd_cap == 20.0
    assert report_20.budget_cap_reached is True
    by_id = {arm.arm_id: arm for arm in report_20.arms}
    # Arm 1 genuinely completed its scenario -> status == "completed" with full suite_report
    assert by_id["arm_1_completed"].status == "completed"
    assert by_id["arm_1_completed"].repeats_completed == 1
    assert by_id["arm_1_completed"].suite_report is not None
    # Arm 2 hit the $20 cap inside its scenario (halted before finishing all 4 research-8 roles)
    assert by_id["arm_2_mid_stop"].status == "stopped_budget_cap"
    assert by_id["arm_2_mid_stop"].suite_report is None
    assert len(by_id["arm_2_mid_stop"].accounting["roles_executed"]) < 4
    # Arm 3 never started
    assert by_id["arm_3_unstarted"].status == "stopped_budget_cap"
    assert by_id["arm_3_unstarted"].accounting["harness_runs"] == 0
    assert report_20.stopped_arms == ("arm_2_mid_stop", "arm_3_unstarted")

    # Case B: Exact boundary where arm 1 finishes its ONLY scenario right as cumulative spend
    # reaches the cap -> arm 1 is STILL "completed", arm 2 is "stopped_budget_cap".
    exact_cap = by_id["arm_1_completed"].accounting["charged_budget_usd"]
    report_exact = run_harness_comparison(
        arms_20[:2],
        scenarios=[get_scenario(LightSpectrumDoseResponseScenario.scenario_id)],
        duration_days=1.0,
        budget_usd_cap=exact_cap,
    )
    assert report_exact.budget_cap_reached is True
    assert report_exact.arms[0].status == "completed"
    assert report_exact.arms[0].repeats_completed == 1
    assert report_exact.arms[0].suite_report is not None
    assert report_exact.arms[1].status == "stopped_budget_cap"
    assert report_exact.arms[1].accounting["harness_runs"] == 0


def test_unknown_usage_arm_prechecks_per_run_budget_without_overshoot():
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
    # Role 1 charges $3.0; Role 2 needs $3.0 > $2.0 remaining -> pre-check halts cleanly!
    assert report.budget_cap_reached is True
    assert report.total_charged_budget_usd == 3.0
    assert report.arms[0].accounting["usage_unknown_runs"] == 1
    assert report.arms[0].status == "stopped_budget_cap"
    assert report.arms[0].suite_report is None
    assert report.arms[1].status == "stopped_budget_cap"
    assert report.arms[1].accounting["harness_runs"] == 0


def test_multi_repeat_comparison_aggregates_all_repeats():
    arms = (
        HarnessCompareArmConfig(
            arm_id="builtin__classic-5",
            harness_name="builtin",
            team_spec="classic-5",
            repeats=2,
        ),
        HarnessCompareArmConfig(
            arm_id="sdk__classic-5",
            harness_name="claude-agent-sdk",
            team_spec="classic-5",
            repeats=2,
        ),
    )
    report = run_harness_comparison(
        arms,
        scenarios=[get_scenario(LightSpectrumDoseResponseScenario.scenario_id)],
        duration_days=1.0,
        budget_usd_cap=20.0,
    )
    assert report.budget_cap_reached is False
    for arm in report.arms:
        assert arm.status == "completed"
        assert arm.repeats_completed == 2
        assert arm.suite_report is not None
        assert arm.suite_report["aggregate"]["repeats_completed"] == 2
        assert arm.suite_report["aggregate"]["total_scenario_runs"] == 2
        assert len(arm.suite_report["repeat_runs"]) == 2
        assert arm.suite_report["results"][0]["repeats_aggregated"] == 2


def test_run_harness_compare_cli_smoke_and_budget_cap(tmp_path):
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

    # Tight CLI --budget-cap triggers stopped_budget_cap cleanly
    proc_cap = subprocess.run(
        [
            sys.executable,
            str(script),
            "--harnesses",
            "builtin,claude-agent-sdk",
            "--team-specs",
            "classic-5,research-8",
            "--scenario",
            LightSpectrumDoseResponseScenario.scenario_id,
            "--days",
            "1",
            "--budget-cap",
            "0.05",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cap.returncode == 0, proc_cap.stderr
    cap_doc = json.loads(proc_cap.stdout)
    assert cap_doc["budget_cap_reached"] is True
    assert len(cap_doc["stopped_arms"]) >= 2
