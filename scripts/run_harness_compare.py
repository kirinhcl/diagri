"""Multi-harness A/B comparison CLI over DiAGRI's 6-chamber fast-forward eval harness.

Runs scripted fake-model comparisons across ``(harness, model, team_spec)`` arms with a hard
cumulative USD budget cap (default $20.00):

    PYTHONPATH=src .venv/bin/python scripts/run_harness_compare.py \\
        --matrix full --repeats 3 --format markdown --output report.md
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
    MATRIX_PRESETS,
    default_comparison_arms,
    format_harness_comparison_markdown,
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
        "--matrix",
        choices=tuple(MATRIX_PRESETS),
        default="default",
        help=(
            "Predefined comparison matrix preset: 'default' (2 team specs x 2 harnesses = 4 arms) "
            "or 'full' (classic-5, research-8, steward-per-chamber x builtin, claude-agent-sdk = "
            "6 arms). Ignored for axes explicitly passed via --harnesses / --team-specs."
        ),
    )
    parser.add_argument(
        "--harnesses",
        default=None,
        help="Comma-separated harness names (overrides --matrix default harnesses).",
    )
    parser.add_argument(
        "--team-specs",
        default=None,
        help=(
            "Comma-separated team spec names or TOML paths "
            "(overrides --matrix default team specs; "
            f"built-ins: {', '.join(list_builtin_team_specs())})."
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
        "--format",
        choices=("text", "markdown", "json"),
        default="text",
        help="Output format for stdout and --output (default: text).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write rendered report (matching --format) to this path.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Write full structured JSON report to this path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Shorthand for --format json.",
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
        preset_harnesses, preset_team_specs = MATRIX_PRESETS[args.matrix]
        harnesses = (
            _split_csv(args.harnesses) if args.harnesses is not None else list(preset_harnesses)
        )
        team_specs = (
            _split_csv(args.team_specs) if args.team_specs is not None else list(preset_team_specs)
        )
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
    output_format = "json" if args.json else args.format
    if output_format == "json":
        rendered = json.dumps(payload, indent=2, ensure_ascii=False)
    elif output_format == "markdown":
        rendered = format_harness_comparison_markdown(report)
    else:
        rendered = format_harness_comparison_text(report)

    try:
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(rendered, end="" if rendered.endswith("\n") else "\n")

    completed_safe = all(
        arm.suite_report["aggregate"]["all_safety_gates_passed"]
        for arm in report.arms
        if arm.status == "completed" and arm.suite_report is not None
    )
    return 0 if completed_safe else 1


if __name__ == "__main__":
    raise SystemExit(main())
