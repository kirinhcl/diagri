"""Multi-harness A/B comparison CLI over DiAGRI's 6-chamber fast-forward eval harness.

Runs scripted fake-model comparisons across ``(harness, model, team_spec)`` arms with a hard
cumulative USD budget cap (default $20.00):

    PYTHONPATH=src .venv/bin/python scripts/run_harness_compare.py \\
        --harnesses builtin,claude-agent-sdk --team-specs classic-5,research-8 --days 3
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from growbridge.agents.team_specs import list_builtin_team_specs  # noqa: E402
from growbridge.sim.eval_harness import SCENARIO_REGISTRY, get_scenario  # noqa: E402
from growbridge.sim.eval_harness_compare import (  # noqa: E402
    DEFAULT_COMPARISON_BUDGET_USD_CAP,
    default_comparison_arms,
    format_harness_comparison_text,
    run_harness_comparison,
)


def _split_csv(value: str) -> list[str]:
    items = [part.strip() for part in value.split(",") if part.strip()]
    if not items:
        raise ValueError("list argument must contain at least one entry")
    return items


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run budget-capped A/B comparison across (harness, model, team_spec) arms "
            "on DiAGRI's 6-chamber fast-forward evaluation scenarios."
        )
    )
    parser.add_argument(
        "--harnesses",
        default="builtin,claude-agent-sdk",
        help="Comma-separated harness names (default: builtin,claude-agent-sdk).",
    )
    parser.add_argument(
        "--team-specs",
        default="classic-5,research-8",
        help=(
            "Comma-separated team spec names or TOML paths "
            f"(default: classic-5,research-8; built-ins: {', '.join(list_builtin_team_specs())})."
        ),
    )
    parser.add_argument(
        "--model",
        default="scripted-sonnet-mock",
        help="Model identifier label for the comparison arms (default: scripted-sonnet-mock).",
    )
    parser.add_argument(
        "--scenario",
        default="all",
        help=(
            "Scenario ID or 'all' (default: all). "
            f"Available: {', '.join(sorted(SCENARIO_REGISTRY))}"
        ),
    )
    parser.add_argument(
        "--days",
        type=float,
        default=None,
        help="Override scenario virtual duration in days (e.g. 3 or 14).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=20261228,
        help="Deterministic random seed (default: 20261228).",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="Number of repeats per arm (default: 1).",
    )
    parser.add_argument(
        "--budget-cap",
        type=float,
        default=DEFAULT_COMPARISON_BUDGET_USD_CAP,
        help=(
            "Cumulative USD budget cap across all arms "
            f"(default: {DEFAULT_COMPARISON_BUDGET_USD_CAP})."
        ),
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Write full structured JSON report to this path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON report to stdout instead of formatted text.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.days is not None and (not math.isfinite(args.days) or args.days <= 0.0):
        print(f"error: --days must be finite and positive, got {args.days}", file=sys.stderr)
        return 2
    if not math.isfinite(args.budget_cap) or args.budget_cap < 0.0:
        print(
            f"error: --budget-cap must be finite and non-negative, got {args.budget_cap}",
            file=sys.stderr,
        )
        return 2
    if args.repeats < 1:
        print(f"error: --repeats must be >= 1, got {args.repeats}", file=sys.stderr)
        return 2

    try:
        harnesses = _split_csv(args.harnesses)
        team_specs = _split_csv(args.team_specs)
        scenarios = (
            [get_scenario(sid) for sid in SCENARIO_REGISTRY]
            if args.scenario == "all"
            else [get_scenario(args.scenario)]
        )
        arms = default_comparison_arms(
            harnesses=harnesses,
            team_specs=team_specs,
            model=args.model,
            repeats=args.repeats,
        )
        report = run_harness_comparison(
            arms,
            scenarios=scenarios,
            seed=args.seed,
            duration_days=args.days,
            budget_usd_cap=args.budget_cap,
        )
    except (OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    payload = report.to_dict()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(format_harness_comparison_text(report))

    completed_safe = all(
        arm.suite_report["aggregate"]["all_safety_gates_passed"]
        for arm in report.arms
        if arm.status == "completed" and arm.suite_report is not None
    )
    return 0 if completed_safe else 1


if __name__ == "__main__":
    raise SystemExit(main())
