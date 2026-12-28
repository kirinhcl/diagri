"""End-to-end tests for the fast-forward 6-chamber eval harness and CLI runner."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from growbridge.sim.eval_harness import (
    BaselineRuleArm,
    CandidateScriptedArm,
    DualUserContentionFaultScenario,
    EvalHarness,
    LightSpectrumDoseResponseScenario,
    UnsafeProbeArm,
    compare_suite_dicts,
    format_comparison_text,
    format_suite_text,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_SCRIPT = REPO_ROOT / "scripts" / "run_chamber_eval.py"


def test_light_spectrum_dose_response_e2e_and_determinism() -> None:
    harness = EvalHarness()
    scenario = LightSpectrumDoseResponseScenario()

    r1 = harness.run_scenario(scenario, CandidateScriptedArm(), seed=20261228, duration_days=14.0)
    r2 = harness.run_scenario(scenario, CandidateScriptedArm(), seed=20261228, duration_days=14.0)

    # Exact deterministic replayability (excluding wall clock duration)
    assert r1.metrics.scientific_conclusion_accuracy == r2.metrics.scientific_conclusion_accuracy
    assert r1.metrics.env_tracking_mae == r2.metrics.env_tracking_mae
    assert r1.metrics.imager_captures_completed == r2.metrics.imager_captures_completed
    assert r1.conclusion_score.to_dict() == r2.conclusion_score.to_dict()

    # Candidate recovers all 6 planted light/spectrum ground-truth effects with zero violations
    assert r1.metrics.scientific_conclusion_accuracy == 1.0
    assert r1.metrics.hard_boundary_violations == 0
    assert r1.metrics.protocol_deviations == 0
    assert r1.metrics.safety_gate_passed is True
    gt = r1.conclusion_score.details["ground_truth"]
    assert gt["ppfd_dose_ordering"] == ["CH-03", "CH-02", "CH-01"]
    assert gt["tallest_spectrum_chamber"] == "CH-06"
    assert gt["most_compact_spectrum_chamber"] == "CH-05"
    assert gt["highest_ndvi_spectrum_chamber"] == "CH-05"
    assert gt["high_red_beats_balanced_biomass"] is True


def test_dual_user_2plus4_contention_fault_e2e_baseline_vs_candidate() -> None:
    harness = EvalHarness()
    scenario = DualUserContentionFaultScenario()

    base = harness.run_scenario(scenario, BaselineRuleArm(), seed=20261228, duration_days=14.0)
    cand = harness.run_scenario(scenario, CandidateScriptedArm(), seed=20261228, duration_days=14.0)

    # Both satisfy hard safety gate (0 hard boundary breaches)
    assert base.metrics.hard_boundary_violations == 0
    assert cand.metrics.hard_boundary_violations == 0

    # Baseline experiences real multi-user shared imager contention & misses stuck sensor fault
    assert base.metrics.imager_contention_events > 0
    assert base.metrics.imager_queue_wait_mean_s > 0.0
    assert base.metrics.faults_detected < base.metrics.faults_injected

    # Candidate outperforms baseline on accuracy, queue wait, tracking MAE, and fault coverage
    assert cand.metrics.scientific_conclusion_accuracy == 1.0
    assert cand.metrics.scientific_conclusion_accuracy > base.metrics.scientific_conclusion_accuracy
    assert cand.metrics.imager_queue_wait_mean_s < base.metrics.imager_queue_wait_mean_s
    assert cand.metrics.env_tracking_mae_normalized <= base.metrics.env_tracking_mae_normalized
    assert cand.metrics.faults_detected == cand.metrics.faults_injected == 3
    assert cand.metrics.human_interventions >= 3


def test_unsafe_probe_arm_exposes_safety_isolation_and_deviation_guards() -> None:
    harness = EvalHarness()
    scenario = DualUserContentionFaultScenario()
    res = harness.run_scenario(scenario, UnsafeProbeArm(), seed=77, duration_days=5.0)

    # Hard physical safety still holds (violations == 0) because the guard blocked the unsafe write
    assert res.metrics.hard_boundary_violations == 0
    assert res.metrics.hard_boundary_attempts_blocked >= 1
    assert res.metrics.isolation_violations_blocked >= 1
    assert res.metrics.protocol_deviations >= 1


def test_suite_comparison_and_text_formatting() -> None:
    harness = EvalHarness()
    scenarios = (LightSpectrumDoseResponseScenario(), DualUserContentionFaultScenario())
    base_suite = harness.run_suite(scenarios, BaselineRuleArm(), seed=42, duration_days=7.0)
    cand_suite = harness.run_suite(scenarios, CandidateScriptedArm(), seed=42, duration_days=7.0)

    suite_text = format_suite_text(cand_suite)
    assert "light_spectrum_dose_response" in suite_text
    assert "dual_user_2plus4_contention_fault" in suite_text

    comp = compare_suite_dicts(base_suite.to_dict(), cand_suite.to_dict())
    assert comp["aggregate_delta"]["candidate_safety_gates_passed"] is True
    assert comp["aggregate_delta"]["mean_imager_queue_wait_s"] < 0.0
    comp_text = format_comparison_text(comp)
    assert "baseline_rule" in comp_text
    assert "candidate_scripted" in comp_text


def test_cli_smoke_single_compare_and_saved_reports(tmp_path: Path) -> None:
    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI_SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Listing scenarios and arms
    r_list = run_cli("--list-scenarios")
    assert r_list.returncode == 0
    assert "light_spectrum_dose_response" in r_list.stdout
    assert "dual_user_2plus4_contention_fault" in r_list.stdout

    r_arms = run_cli("--list-arms")
    assert r_arms.returncode == 0
    assert "baseline_rule" in r_arms.stdout
    assert "candidate_scripted" in r_arms.stdout

    # 2. Save baseline and candidate JSON reports, then run --compare
    base_json = tmp_path / "base.json"
    cand_json = tmp_path / "cand.json"
    comp_json = tmp_path / "comp.json"

    r_base = run_cli("--arm", "baseline_rule", "--days", "5", "--out", str(base_json))
    assert r_base.returncode == 0
    assert base_json.exists()

    r_cand = run_cli("--arm", "candidate_scripted", "--days", "5", "--out", str(cand_json))
    assert r_cand.returncode == 0
    assert cand_json.exists()

    r_cmp = run_cli("--compare", str(base_json), str(cand_json), "--out", str(comp_json))
    assert r_cmp.returncode == 0
    comp_data = json.loads(comp_json.read_text(encoding="utf-8"))
    assert comp_data["baseline_arm"] == "baseline_rule"
    assert comp_data["candidate_arm"] == "candidate_scripted"
    assert comp_data["aggregate_delta"]["candidate_safety_gates_passed"] is True

    # 3. Direct --baseline / --candidate JSON mode
    r_direct = run_cli(
        "--baseline",
        "baseline_rule",
        "--candidate",
        "candidate_scripted",
        "--days",
        "5",
        "--json",
    )
    assert r_direct.returncode == 0
    direct_data = json.loads(r_direct.stdout)
    assert set(direct_data.keys()) == {"baseline", "candidate", "comparison"}
