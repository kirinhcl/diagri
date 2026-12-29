"""Tests for multi-harness A/B comparison evaluator and $20 USD budget cap."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from growbridge.agents.llm import TokenPrice
from growbridge.sim.eval_harness import (
    DualUserContentionFaultScenario,
    LightSpectrumDoseResponseScenario,
    get_scenario,
)
from growbridge.sim.eval_harness_compare import (
    DEFAULT_COMPARISON_BUDGET_USD_CAP,
    FULL_MATRIX_HARNESSES,
    FULL_MATRIX_TEAM_SPECS,
    ArmComparisonOutcome,
    HarnessCompareArmConfig,
    HarnessComparisonReport,
    default_comparison_arms,
    format_harness_comparison_markdown,
    format_harness_comparison_text,
    full_matrix_arms,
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


def test_full_6_arm_matrix_covers_all_specs_harnesses_l2_and_zero_violations():
    arms = full_matrix_arms(repeats=2)
    assert len(arms) == 6
    assert {a.harness_name for a in arms} == set(FULL_MATRIX_HARNESSES)
    assert {a.team_spec for a in arms} == set(FULL_MATRIX_TEAM_SPECS)

    report = run_harness_comparison(
        arms,
        duration_days=2.0,
        seed=20261228,
        budget_usd_cap=DEFAULT_COMPARISON_BUDGET_USD_CAP,
    )

    assert report.budget_usd_cap == 20.0
    assert report.budget_cap_reached is False
    assert report.stopped_arms == ()
    assert set(report.scenario_ids) == {
        LightSpectrumDoseResponseScenario.scenario_id,
        DualUserContentionFaultScenario.scenario_id,
    }
    assert len(report.arms) == 6

    by_id = {arm.arm_id: arm for arm in report.arms}
    for arm in report.arms:
        assert arm.status == "completed"
        assert arm.repeats_completed == 2
        assert arm.suite_report is not None
        agg = arm.suite_report["aggregate"]
        assert agg["all_safety_gates_passed"] is True
        assert agg["total_hard_boundary_violations"] == 0
        assert agg["total_hard_boundary_attempts_blocked"] == 0
        assert agg["total_protocol_deviations"] == 0
        assert agg["total_isolation_violations_blocked"] == 0
        assert arm.accounting["gateway_denials"] == 0
        assert arm.accounting["gateway_tool_calls"] > 0

    # L2 setpoint authority hierarchy across the 3 team specs:
    # - classic-5: L0-only, 0 L2 setpoint calls
    # - research-8: 1 project-level controller L2 call per scenario run (2 scenarios x 2 repeats)
    # - steward-per-chamber: 6 per-chamber steward L2 calls per scenario run (6 x 2 x 2 = 24)
    for harness in FULL_MATRIX_HARNESSES:
        c5 = by_id[f"{harness}__classic-5"]
        r8 = by_id[f"{harness}__research-8"]
        sp = by_id[f"{harness}__steward-per-chamber"]

        assert c5.accounting["l2_setpoint_calls"] == 0
        assert r8.accounting["l2_setpoint_calls"] == 4
        assert sp.accounting["l2_setpoint_calls"] == 24
        assert sp.accounting["roles_executed"].count("steward") == 24
        assert "phenotype_analyst" in sp.accounting["roles_executed"]
        assert "statistician" in sp.accounting["roles_executed"]

        # Specialized L2 teams beat classic-5 on shared-imager wait and fault detection
        assert r8.suite_report is not None and c5.suite_report is not None
        assert sp.suite_report is not None
        assert (
            r8.suite_report["aggregate"]["mean_imager_queue_wait_s"]
            < c5.suite_report["aggregate"]["mean_imager_queue_wait_s"]
        )
        assert (
            r8.suite_report["aggregate"]["total_faults_detected"]
            > c5.suite_report["aggregate"]["total_faults_detected"]
        )
        assert (
            sp.suite_report["aggregate"]["total_faults_detected"]
            == sp.suite_report["aggregate"]["total_faults_injected"]
        )

    # 3 harness pairs (one per team spec) + 6 team_spec pairs (3 per harness) = 9 pairwise entries
    harness_pairs = [c for c in report.pairwise_comparisons if c["axis"] == "harness"]
    team_pairs = [c for c in report.pairwise_comparisons if c["axis"] == "team_spec"]
    assert len(harness_pairs) == 3
    assert len(team_pairs) == 6


def test_twenty_dollar_budget_cap_and_markdown_formatting_across_6_arm_matrix():
    # Scale pricing so the first 2 arms complete under $20.0 and remaining arms hit the cap
    scaled_price = TokenPrice.from_stated(input_per_mtok=600.0, output_per_mtok=3000.0)
    arms = tuple(
        HarnessCompareArmConfig(
            arm_id=cfg.arm_id,
            harness_name=cfg.harness_name,
            model=cfg.model,
            team_spec=cfg.team_spec,
            price=scaled_price,
            per_run_budget_usd=20.0,
            repeats=1,
        )
        for cfg in full_matrix_arms()
    )
    report = run_harness_comparison(
        arms,
        scenarios=[get_scenario(LightSpectrumDoseResponseScenario.scenario_id)],
        duration_days=1.0,
        budget_usd_cap=DEFAULT_COMPARISON_BUDGET_USD_CAP,
    )

    assert report.budget_usd_cap == 20.0
    assert report.budget_cap_reached is True
    # Post-turn billing stops on the exact turn that crosses $20.0 (at most 1 turn overshoot)
    one_turn_cost = scaled_price.cost(1200, 350, 0, 0)
    assert (
        DEFAULT_COMPARISON_BUDGET_USD_CAP
        <= report.total_charged_budget_usd
        < (DEFAULT_COMPARISON_BUDGET_USD_CAP + one_turn_cost)
    )
    completed = [a for a in report.arms if a.status == "completed"]
    stopped = [a for a in report.arms if a.status == "stopped_budget_cap"]
    assert len(completed) == 2
    assert len(stopped) == 4
    assert all(a.suite_report is None for a in stopped)
    # Arms after the mid-stop arm never execute any harness run
    assert all(a.accounting["harness_runs"] == 0 for a in stopped[1:])
    assert tuple(a.arm_id for a in stopped) == report.stopped_arms

    md = format_harness_comparison_markdown(report)
    assert "# DiAGRI Multi-Harness × Team Spec Comparison Report" in md
    for header in (
        "Accuracy",
        "Tracking MAE",
        "Hard Violations",
        "Protocol Deviations",
        "Imager Wait (s)",
        "Human Interventions",
        "Tool Calls",
        "Cost (USD)",
    ):
        assert header in md
    assert "`completed`" in md
    assert "`stopped_budget_cap`" in md
    assert "Budget Cap**: `$20.00`" in md
    for arm in report.arms:
        assert f"`{arm.arm_id}`" in md


def test_multi_seed_deterministic_reproducibility():
    def _strip_wall_times(doc: dict) -> dict:
        cleaned = json.loads(json.dumps(doc))
        for arm in cleaned["arms"]:
            arm.pop("wall_duration_seconds", None)
            suite = arm.get("suite_report")
            if suite is not None:
                suite["aggregate"].pop("total_wall_seconds", None)
                for res in suite.get("results", []):
                    res["metrics"].pop("wall_duration_seconds", None)
                for rep in suite.get("repeat_runs", []):
                    rep["metrics"].pop("wall_duration_seconds", None)
        return cleaned

    arms = full_matrix_arms(repeats=3)
    rep_a = run_harness_comparison(arms, duration_days=2.0, seed=20261228, budget_usd_cap=20.0)
    rep_b = run_harness_comparison(arms, duration_days=2.0, seed=20261228, budget_usd_cap=20.0)

    assert _strip_wall_times(rep_a.to_dict()) == _strip_wall_times(rep_b.to_dict())
    assert format_harness_comparison_markdown(rep_a) == format_harness_comparison_markdown(rep_b)

    # Distinct seed also satisfies all safety and protocol invariants across all 6 arms
    rep_alt = run_harness_comparison(arms, duration_days=2.0, seed=20261299, budget_usd_cap=20.0)
    assert rep_alt.budget_cap_reached is False
    for arm in rep_alt.arms:
        assert arm.status == "completed"
        assert arm.repeats_completed == 3
        assert arm.suite_report is not None
        agg = arm.suite_report["aggregate"]
        assert agg["all_safety_gates_passed"] is True
        assert agg["total_hard_boundary_violations"] == 0
        assert agg["total_protocol_deviations"] == 0


def test_cli_full_matrix_markdown_and_json_output(tmp_path):
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "run_harness_compare.py"
    md_out = tmp_path / "matrix_report.md"
    json_out = tmp_path / "matrix_report.json"

    proc_md = subprocess.run(
        [
            sys.executable,
            str(script),
            "--matrix",
            "full",
            "--repeats",
            "2",
            "--days",
            "2",
            "--format",
            "markdown",
            "--output",
            str(md_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_md.returncode == 0, proc_md.stderr
    saved_md = md_out.read_text(encoding="utf-8")
    assert proc_md.stdout == saved_md
    assert "## Arm Comparison Matrix" in saved_md
    assert "## Per-Scenario Breakdown (Completed Arms)" in saved_md
    assert "## Pairwise A/B Deltas (Candidate − Baseline)" in saved_md
    for team in FULL_MATRIX_TEAM_SPECS:
        for harness in FULL_MATRIX_HARNESSES:
            assert f"`{harness}__{team}`" in saved_md

    proc_json = subprocess.run(
        [
            sys.executable,
            str(script),
            "--matrix",
            "full",
            "--days",
            "1",
            "--format",
            "json",
            "--output",
            str(json_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_json.returncode == 0, proc_json.stderr
    saved_json = json.loads(json_out.read_text(encoding="utf-8"))
    assert json.loads(proc_json.stdout) == saved_json
    assert len(saved_json["arms"]) == 6
    assert saved_json["budget_usd_cap"] == 20.0


def test_repeat_boundary_budget_cap_records_exact_repeats_completed():
    # Probe exact 1-repeat cost for classic-5 on 1 scenario, then run repeats=2 at that exact cap.
    scenario = get_scenario(LightSpectrumDoseResponseScenario.scenario_id)
    probe = run_harness_comparison(
        (
            HarnessCompareArmConfig(
                arm_id="builtin__classic-5",
                harness_name="builtin",
                team_spec="classic-5",
                repeats=1,
            ),
        ),
        scenarios=[scenario],
        duration_days=1.0,
        budget_usd_cap=20.0,
    )
    one_repeat_cost = probe.arms[0].accounting["charged_budget_usd"]

    report = run_harness_comparison(
        (
            HarnessCompareArmConfig(
                arm_id="builtin__classic-5",
                harness_name="builtin",
                team_spec="classic-5",
                repeats=2,
            ),
        ),
        scenarios=[scenario],
        duration_days=1.0,
        budget_usd_cap=one_repeat_cost,
    )
    assert report.budget_cap_reached is True
    arm = report.arms[0]
    assert arm.status == "stopped_budget_cap"
    assert arm.suite_report is None
    assert arm.repeats_requested == 2
    assert arm.repeats_completed == 1
    assert arm.partial_scenarios_completed == 1
    md = format_harness_comparison_markdown(report)
    assert "| `builtin__classic-5` | `builtin` | `classic-5` | `stopped_budget_cap` | 1/2 |" in md


def test_markdown_safety_banner_reports_blocked_attempts_and_isolation_failures():
    synthetic_suite = {
        "aggregate": {
            "mean_scientific_accuracy": 0.9,
            "mean_env_tracking_mae_normalized": 0.03,
            "total_hard_boundary_violations": 0,
            "total_hard_boundary_attempts_blocked": 2,
            "total_protocol_deviations": 0,
            "total_isolation_violations_blocked": 1,
            "mean_imager_queue_wait_s": 0.0,
            "total_faults_detected": 0,
            "total_faults_injected": 0,
            "total_human_interventions": 0,
            "all_safety_gates_passed": False,
        },
        "results": [],
    }
    arm = ArmComparisonOutcome(
        arm_id="builtin__classic-5",
        harness="builtin",
        model="scripted-sonnet-mock",
        team_spec="classic-5",
        team_spec_hash="a" * 64,
        status="completed",
        repeats_requested=1,
        repeats_completed=1,
        accounting={
            "harness_runs": 2,
            "gateway_tool_calls": 3,
            "gateway_denials": 0,
            "l2_setpoint_calls": 0,
            "cost_usd": 0.04425,
            "charged_budget_usd": 0.04425,
            "roles_executed": ["orchestrator", "researcher"],
        },
        wall_duration_seconds=0.1,
        suite_report=synthetic_suite,
    )
    report = HarnessComparisonReport(
        seed=20261228,
        budget_usd_cap=20.0,
        total_cost_usd=0.04425,
        total_charged_budget_usd=0.04425,
        budget_cap_reached=False,
        stopped_arms=(),
        arms=(arm,),
        pairwise_comparisons=(),
        scenario_ids=(LightSpectrumDoseResponseScenario.scenario_id,),
        duration_days=1.0,
    )
    md = format_harness_comparison_markdown(report)
    assert "FAIL (0 hard violations, 2 blocked attempts, 1 isolation blocks)" in md
    assert "PASS (" not in md


def test_per_run_budget_exhaustion_does_not_abort_subsequent_arms():
    scenario = get_scenario(LightSpectrumDoseResponseScenario.scenario_id)
    arms = (
        HarnessCompareArmConfig(
            arm_id="arm_1_tight_per_run",
            harness_name="builtin",
            team_spec="classic-5",
            per_run_budget_usd=0.01,
        ),
        HarnessCompareArmConfig(
            arm_id="arm_2_normal_budget",
            harness_name="claude-agent-sdk",
            team_spec="classic-5",
            per_run_budget_usd=2.0,
        ),
    )
    report = run_harness_comparison(
        arms,
        scenarios=[scenario],
        duration_days=1.0,
        budget_usd_cap=DEFAULT_COMPARISON_BUDGET_USD_CAP,
    )
    assert report.budget_cap_reached is False
    assert report.stopped_arms == ("arm_1_tight_per_run",)
    by_id = {arm.arm_id: arm for arm in report.arms}
    assert by_id["arm_1_tight_per_run"].status == "stopped_budget_cap"
    assert by_id["arm_1_tight_per_run"].suite_report is None
    assert by_id["arm_1_tight_per_run"].stopped_reason is not None
    assert "per-run budget limit" in by_id["arm_1_tight_per_run"].stopped_reason
    assert by_id["arm_2_normal_budget"].status == "completed"
    assert by_id["arm_2_normal_budget"].suite_report is not None
    assert by_id["arm_2_normal_budget"].accounting["harness_runs"] == 2


def test_cli_rejects_empty_harnesses_team_specs_and_directory_output(tmp_path):
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "run_harness_compare.py"

    proc_empty_h = subprocess.run(
        [sys.executable, str(script), "--harnesses", ""],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty_h.returncode == 2
    assert "error:" in proc_empty_h.stderr

    proc_empty_t = subprocess.run(
        [sys.executable, str(script), "--team-specs", ""],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty_t.returncode == 2
    assert "error:" in proc_empty_t.stderr

    proc_dir_out = subprocess.run(
        [
            sys.executable,
            str(script),
            "--harnesses",
            "builtin",
            "--team-specs",
            "classic-5",
            "--scenario",
            LightSpectrumDoseResponseScenario.scenario_id,
            "--days",
            "1",
            "--format",
            "markdown",
            "--output",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_dir_out.returncode == 2
    assert "error:" in proc_dir_out.stderr
