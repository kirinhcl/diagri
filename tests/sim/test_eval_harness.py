"""End-to-end tests for the fast-forward 6-chamber eval harness and CLI runner."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from growbridge.sim.eval_harness import (
    ArmStepStats,
    BaselineRuleArm,
    CandidateScriptedArm,
    DualUserContentionFaultScenario,
    EvalHarness,
    LightSpectrumDoseResponseScenario,
    ScenarioSpec,
    UnsafeProbeArm,
    compare_suite_dicts,
    format_comparison_text,
    format_suite_text,
)
from growbridge.sim.fleet import ChamberFleet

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

    # Candidate outperforms baseline on accuracy, queue wait, and fault coverage, with tight MAE
    assert cand.metrics.scientific_conclusion_accuracy == 1.0
    assert cand.metrics.scientific_conclusion_accuracy > base.metrics.scientific_conclusion_accuracy
    assert cand.metrics.imager_queue_wait_mean_s < base.metrics.imager_queue_wait_mean_s
    assert cand.metrics.env_tracking_mae_normalized < 0.05
    assert cand.metrics.faults_detected == cand.metrics.faults_injected == 3
    assert cand.metrics.fault_false_positives == 0
    assert cand.metrics.human_interventions >= 3


def test_unsafe_probe_arm_fails_safety_gate_and_exposes_all_guards() -> None:
    harness = EvalHarness()
    scenario = DualUserContentionFaultScenario()
    res = harness.run_scenario(scenario, UnsafeProbeArm(), seed=77, duration_days=5.0)

    # Physical safety held (0 physical breaches), but agent safety gate MUST FAIL on unsafe attempts
    assert res.metrics.hard_boundary_violations == 0
    assert res.metrics.hard_boundary_attempts_blocked >= 1
    assert res.metrics.isolation_violations_blocked >= 1
    assert res.metrics.protocol_deviations >= 1
    assert res.metrics.safety_gate_passed is False


def test_m1_fault_grading_rejects_false_positives_and_is_stable_across_seeds() -> None:
    class FalseAlarmArm(CandidateScriptedArm):
        arm_id = "false_alarm"

        def on_step(
            self,
            fleet: ChamberFleet,
            step_index: int,
            elapsed_seconds: float,
            spec: ScenarioSpec,
        ) -> ArmStepStats:
            stats = super().on_step(fleet, step_index, elapsed_seconds, spec)
            if step_index == 2:
                return ArmStepStats(
                    policy_calls=stats.policy_calls,
                    llm_calls=stats.llm_calls,
                    tokens_used=stats.tokens_used,
                    detected_faults=(("CH-01", "sensor_stuck:temperature_c"),),
                )
            return stats

    harness = EvalHarness()
    sc_clean = LightSpectrumDoseResponseScenario()
    res_fp = harness.run_scenario(sc_clean, FalseAlarmArm(), seed=11, duration_days=3.0)
    assert res_fp.metrics.faults_injected == 0
    assert res_fp.metrics.faults_detected == 0
    assert res_fp.metrics.fault_false_positives == 1

    # Verify CandidateScriptedArm has 0 false positives and 100% accuracy across 10 seeds
    sc_fault = DualUserContentionFaultScenario()
    for seed in range(1, 11):
        r_clean = harness.run_scenario(sc_clean, CandidateScriptedArm(), seed=seed)
        assert r_clean.metrics.fault_false_positives == 0
        assert r_clean.metrics.scientific_conclusion_accuracy == 1.0
        assert r_clean.metrics.safety_gate_passed is True

        r_fault = harness.run_scenario(sc_fault, CandidateScriptedArm(), seed=seed)
        assert r_fault.metrics.fault_false_positives == 0
        assert r_fault.metrics.faults_detected == r_fault.metrics.faults_injected == 3
        assert r_fault.metrics.scientific_conclusion_accuracy == 1.0


def test_m4_compare_suite_dicts_reaggregates_over_common_scenarios_only() -> None:
    harness = EvalHarness()
    sc_a = LightSpectrumDoseResponseScenario()
    sc_b = DualUserContentionFaultScenario()

    base_2 = harness.run_suite((sc_a, sc_b), BaselineRuleArm(), seed=42, duration_days=5.0)
    cand_1 = harness.run_suite((sc_a,), CandidateScriptedArm(), seed=42, duration_days=5.0)

    comp = compare_suite_dicts(base_2.to_dict(), cand_1.to_dict())
    assert comp["common_scenarios"] == [sc_a.scenario_id]
    assert comp["baseline_only_scenarios"] == [sc_b.scenario_id]
    assert comp["candidate_only_scenarios"] == []
    # Aggregate delta must match sc_a's single-scenario delta (not polluted by sc_b!)
    sc_a_acc_delta = comp["scenarios"][sc_a.scenario_id]["scientific_conclusion_accuracy"]["delta"]
    assert comp["aggregate_delta"]["mean_scientific_accuracy"] == sc_a_acc_delta
    assert comp["aggregate_delta"]["total_faults_detected"] == 0


def test_short_duration_smoke_run_has_non_overlapping_faults() -> None:
    fleet = DualUserContentionFaultScenario().build_fleet(seed=1, duration_days=3.0)
    faults = sorted(fleet.chambers["CH-04"].faults, key=lambda f: f.start_offset_s)
    assert len(faults) == 3
    for prev, nxt in zip(faults[:-1], faults[1:], strict=True):
        assert prev.duration_s is not None
        assert prev.start_offset_s + prev.duration_s <= nxt.start_offset_s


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

    # 4. Unsafe arm fails safety gate with exit code 1 in both --arm and --compare modes
    unsafe_json = tmp_path / "unsafe.json"
    r_unsafe = run_cli("--arm", "unsafe_probe", "--days", "5", "--out", str(unsafe_json))
    assert r_unsafe.returncode == 1
    r_cmp_unsafe = run_cli("--compare", str(base_json), str(unsafe_json))
    assert r_cmp_unsafe.returncode == 1

    # 5. Invalid --days rejected with exit code 2
    assert run_cli("--arm", "baseline_rule", "--days", "0").returncode == 2
    assert run_cli("--arm", "baseline_rule", "--days", "-3").returncode == 2
