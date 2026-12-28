"""Fast-forward 6-chamber simulation and evaluation harness CLI.

Run a single evaluation arm across all built-in replayable scenarios:
    PYTHONPATH=src .venv/bin/python scripts/run_chamber_eval.py --arm candidate_scripted

Compare baseline vs candidate arms directly in one fast-forward run:
    PYTHONPATH=src .venv/bin/python scripts/run_chamber_eval.py \\
        --baseline baseline_rule --candidate candidate_scripted --out comparison.json

Or compare two saved JSON suite reports:
    PYTHONPATH=src .venv/bin/python scripts/run_chamber_eval.py --compare base.json cand.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

# Allow running directly from a checkout or git worktree without reinstalling editable wheel.
_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from growbridge.sim.eval_harness import (  # noqa: E402
    ARM_REGISTRY,
    SCENARIO_REGISTRY,
    EvalHarness,
    compare_suite_dicts,
    format_comparison_text,
    format_suite_text,
    get_arm,
    get_scenario,
)


def _resolve_scenarios(selector: str) -> list:
    if selector == "all":
        return [get_scenario(sid) for sid in SCENARIO_REGISTRY]
    return [get_scenario(selector)]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run fast-forward 6-chamber DiAGRI simulation scenarios and compare eval arms."
    )
    parser.add_argument(
        "--scenario",
        default="all",
        help=(
            "Scenario ID to run or 'all' (default: all). "
            f"Available: {', '.join(sorted(SCENARIO_REGISTRY))}"
        ),
    )
    parser.add_argument(
        "--arm",
        default="candidate_scripted",
        help=(
            "Single evaluation arm to run when --baseline/--candidate are not set "
            f"(default: candidate_scripted). Available: {', '.join(sorted(ARM_REGISTRY))}"
        ),
    )
    parser.add_argument(
        "--baseline",
        help="Baseline arm ID (or saved JSON report path when paired with --candidate).",
    )
    parser.add_argument(
        "--candidate",
        help="Candidate arm ID (or saved JSON report path when paired with --baseline).",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("BASELINE_JSON", "CANDIDATE_JSON"),
        help="Compare two previously saved JSON suite reports without re-running simulations.",
    )
    parser.add_argument(
        "--days",
        type=float,
        default=None,
        help="Override scenario virtual duration in days (e.g. 7 or 14).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=20261228,
        help="Deterministic random seed for chamber noise, faults, and imagers.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Write full structured JSON output to this path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout instead of formatted text.",
    )
    parser.add_argument(
        "--list-scenarios",
        action="store_true",
        help="List registered evaluation scenarios and exit.",
    )
    parser.add_argument(
        "--list-arms",
        action="store_true",
        help="List registered evaluation arms and exit.",
    )
    return parser


def _load_or_run_arm(
    arm_or_path: str,
    harness: EvalHarness,
    scenarios: list,
    *,
    seed: int,
    duration_days: float | None,
) -> dict:
    candidate_path = Path(arm_or_path)
    if candidate_path.is_file():
        return json.loads(candidate_path.read_text(encoding="utf-8"))
    arm = get_arm(arm_or_path)
    return harness.run_suite(scenarios, arm, seed=seed, duration_days=duration_days).to_dict()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_scenarios:
        for sid in sorted(SCENARIO_REGISTRY):
            sc = get_scenario(sid)
            print(f"{sid}: {sc.name} ({sc.default_duration_days:g}d)")
        return 0

    if args.list_arms:
        for aid in sorted(ARM_REGISTRY):
            arm = get_arm(aid)
            print(f"{aid}: {arm.name}")
        return 0

    if args.compare:
        base_path, cand_path = args.compare
        try:
            base_doc = json.loads(base_path.read_text(encoding="utf-8"))
            cand_doc = json.loads(cand_path.read_text(encoding="utf-8"))
            comparison = compare_suite_dicts(base_doc, cand_doc)
        except (OSError, ValueError, KeyError) as exc:
            print(f"--compare failed: {exc}", file=sys.stderr)
            return 2
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(comparison, indent=2, ensure_ascii=False))
        if args.json:
            print(json.dumps(comparison, indent=2, ensure_ascii=False))
        else:
            print(format_comparison_text(comparison))
        return 0 if comparison["aggregate_delta"]["candidate_safety_gates_passed"] else 1

    if args.days is not None and (not math.isfinite(args.days) or args.days <= 0.0):
        print(f"error: --days must be a finite positive number, got {args.days}", file=sys.stderr)
        return 2

    if bool(args.baseline) != bool(args.candidate):
        print("error: --baseline and --candidate must be provided together", file=sys.stderr)
        return 2

    try:
        scenarios = _resolve_scenarios(args.scenario)
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    harness = EvalHarness()

    if args.baseline and args.candidate:
        try:
            base_doc = _load_or_run_arm(
                args.baseline, harness, scenarios, seed=args.seed, duration_days=args.days
            )
            cand_doc = _load_or_run_arm(
                args.candidate, harness, scenarios, seed=args.seed, duration_days=args.days
            )
            comparison = compare_suite_dicts(base_doc, cand_doc)
        except (OSError, ValueError, KeyError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        payload = {
            "baseline": base_doc,
            "candidate": cand_doc,
            "comparison": comparison,
        }
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(format_comparison_text(comparison))
        return 0 if comparison["aggregate_delta"]["candidate_safety_gates_passed"] else 1

    try:
        arm = get_arm(args.arm)
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    report = harness.run_suite(scenarios, arm, seed=args.seed, duration_days=args.days)
    doc = report.to_dict()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, indent=2, ensure_ascii=False))
    if args.json:
        print(json.dumps(doc, indent=2, ensure_ascii=False))
    else:
        print(format_suite_text(report))
    return 0 if report.aggregate["all_safety_gates_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
