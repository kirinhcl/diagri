"""Measure how much the planner's run sheets differ when it drafts the same round several times.

    ANTHROPIC_API_KEY=... .venv/bin/python scripts/eval_planner_consistency.py --runs 5 --yes \
        --out before.json
    .venv/bin/python scripts/eval_planner_consistency.py --compare before.json after.json

Each run seeds a fresh simulated project (safety limits, protocol, round 1), gives the planner
one task for that round and reads back the run sheet it filed. Nothing is approved or started.
Without ``--yes`` the script only prints the most model calls it may make (``--runs`` times the
role's ``max_calls``) and exits: it never calls a model by accident. ``--roles FILE.toml`` takes a
``[planner]`` table with the fields of ``RoleModel``, as ``dev_workbench.py`` does. ``--compare``
reads two reports and prints, per field, the number of distinct values before and after; it
refuses reports made with different model settings.
"""

import argparse
import asyncio
import json
import secrets
import sys
import tempfile
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

OPERATOR = "eval"
QUESTION = "Draft the run sheet for round 1 of this project and file it with save_plan_draft."
TASK_BUDGET_COST = 5.0
FIELD_NAMES = (
    "timed_actions",
    "channels",
    "duration_seconds",
    "sampling",
    "manual_tasks",
    "feedback_rules",
    "care_rules",
    "end_actions",
)
ZH_FIELDS = {
    "timed_actions": "定时动作",
    "channels": "通道归属",
    "duration_seconds": "阶段时长",
    "sampling": "采样计划",
    "manual_tasks": "人工任务",
    "feedback_rules": "反馈规则数",
    "care_rules": "养护规则数",
    "end_actions": "结束动作",
}


def load_roles(path: Path) -> dict:
    """The ``RoleModel`` of each table in a roles file; a bad field fails here, before any call."""
    from growbridge.config import RoleModel

    tables = tomllib.loads(path.read_text())
    return {name: RoleModel(**table) for name, table in tables.items()}


def settings_of(role) -> dict:
    return {
        "model": role.model,
        "effort": role.effort,
        "max_tokens": role.max_tokens,
        "max_calls": role.max_calls,
    }


def sheet_fields(sheet) -> dict[str, object]:
    """The parts of a run sheet whose agreement between runs is measured."""
    return {
        "timed_actions": sorted((a.channel.value, a.at, a.level) for a in sheet.timed_actions),
        "channels": sorted((c.channel.value, c.ownership.value) for c in sheet.channels),
        "duration_seconds": sheet.duration_seconds,
        "sampling": (sheet.sampling.interval_seconds, sheet.sampling.max_gap_seconds),
        "manual_tasks": sorted((t.kind, t.at) for t in sheet.manual_tasks),
        "feedback_rules": len(sheet.feedback_rules),
        "care_rules": len(sheet.care_rules),
        "end_actions": sorted((a.channel.value, a.level) for a in sheet.end_actions),
    }


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _field_summary(values: list) -> dict:
    distinct = len({json.dumps(value, sort_keys=True) for value in values})
    numeric = bool(values) and all(_is_number(value) for value in values)
    return {"distinct": distinct, "spread": float(max(values) - min(values)) if numeric else None}


def compare(sheets: Sequence) -> dict:
    """How far the drafted sheets agree, field by field; a run with no sheet is not counted."""
    drafted = [sheet_fields(sheet) for sheet in sheets if sheet is not None]
    fields = {name: _field_summary([fields[name] for fields in drafted]) for name in FIELD_NAMES}
    return {"runs": len(sheets), "drafted": len(drafted), "fields": fields}


def compare_reports(before: dict, after: dict) -> dict:
    if before["settings"] != after["settings"]:
        raise ValueError("settings differ")
    before_fields = before["report"].get("fields", {})
    after_fields = after["report"].get("fields", {})
    return {
        name: {"before": before_fields[name]["distinct"], "after": after_fields[name]["distinct"]}
        for name in before_fields
    }


def summary_zh(report: dict) -> str:
    """One line per field: how many different values the runs produced."""
    lines = [f"共 {report['runs']} 次运行，{report['drafted']} 次交出了运行单。"]
    for name, field in report["fields"].items():
        spread = "" if field.get("spread") is None else f"，极差 {field['spread']:g}"
        lines.append(f"{ZH_FIELDS.get(name, name)}：{field['distinct']} 种取值{spread}")
    return "\n".join(lines)


async def _seed(runtime, clock) -> tuple[str, str]:
    """Approve the safety limits and make a project with its protocol and round 1."""
    from growbridge.ports import Actor
    from growbridge.sim.fixtures import make_protocol, make_safety

    flow = runtime.workflow
    operator = Actor(kind="operator", id=OPERATOR, reauth_at=clock.now())
    runtime.control.approve_safety(make_safety(), operator.id)
    project = flow.create_project("planner consistency", operator)
    protocol = make_protocol(project_id=project)
    flow.save_protocol(protocol, operator)
    return project, flow.create_round(project, protocol.id, operator)


def _saved_sheet(runtime, round_id: str):
    stages = runtime.workflow.store.stages_of_round(round_id)
    if not stages:
        return None
    return runtime.workflow.store.run_sheet(stages[0].run_sheet_id, stages[0].run_sheet_version)


def _planner_task(project_id: str, round_id: str, role, run: int):
    from growbridge.archive.ids import new_id
    from growbridge.archive.models import Budget, ResearchTask

    return ResearchTask(
        id=new_id("task"),
        project_id=project_id,
        question=QUESTION,
        owner_role="planner",
        budget=Budget(max_calls=role.max_calls, max_cost=TASK_BUDGET_COST),
        trigger_event_id=f"eval-{run}",
        correlation_id=new_id("corr"),
        input_refs=(f"round:{round_id}",),
    )


async def draft_once(client_for: Callable, role, run: int):
    """One planner run on a fresh simulated project; the sheet it filed, or None."""
    from growbridge.archive.models import Budget
    from growbridge.config import Settings
    from growbridge.runtime import build_runtime
    from growbridge.sim.clock import FakeClock
    from growbridge.sim.device import SimulatedTransport

    with tempfile.TemporaryDirectory() as directory:
        settings = Settings(
            device="SIMULATED",
            token=secrets.token_urlsafe(32),
            data_dir=Path(directory) / "data",
            controls_enabled=True,
            pump_cooldown_seconds=0,
            auto_research=True,
            roles={"planner": role},
        )
        clock = FakeClock()
        runtime = build_runtime(settings, lambda _: SimulatedTransport(), clock, channels={})
        try:
            runtime.control.register_host()
            project, round_id = await _seed(runtime, clock)
            runtime.budget.set(project, Budget(max_calls=role.max_calls, max_cost=TASK_BUDGET_COST))
            task = runtime.tasks.create(_planner_task(project, round_id, role, run))
            await runtime.dispatcher(client_for(project, round_id)).run_task(task.id)
            return _saved_sheet(runtime, round_id)
        finally:
            await runtime.stop()


async def run_all(role, runs: int) -> list:
    from growbridge.agents.llm import AnthropicClient

    sheets = []
    for run in range(1, runs + 1):
        sheets.append(await draft_once(lambda _project, _round: AnthropicClient(), role, run))
    return sheets


def _compare_files(before: Path, after: Path) -> int:
    try:
        result = compare_reports(json.loads(before.read_text()), json.loads(after.read_text()))
    except (OSError, ValueError, KeyError) as error:
        print(f"--compare: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _planner_role(roles_file: Path | None):
    from growbridge.config import RoleModel

    return load_roles(roles_file).get("planner", RoleModel()) if roles_file else RoleModel()


def _measure(args) -> int:
    try:
        role = _planner_role(args.roles)
    except (OSError, tomllib.TOMLDecodeError, ValueError) as error:
        print(f"--roles {args.roles}: {error}", file=sys.stderr)
        return 2
    if not args.yes:
        print(
            f"Would make at most {args.runs * role.max_calls} model calls "
            f"({args.runs} runs x {role.max_calls}). Add --yes to run."
        )
        return 0
    sheets = asyncio.run(run_all(role, args.runs))
    report = compare(sheets)
    document = {
        "settings": settings_of(role),
        "report": report,
        "sheets": [sheet_fields(s) if s is not None else None for s in sheets],
    }
    if args.out:
        args.out.write_text(json.dumps(document, indent=2, ensure_ascii=False))
    print(summary_zh(report))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=5, help="planner runs (default 5)")
    parser.add_argument("--roles", type=Path, help="TOML file with a [planner] table")
    parser.add_argument("--out", type=Path, help="write the JSON report here")
    parser.add_argument("--yes", action="store_true", help="really call the model")
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        return _compare_files(*args.compare)
    return _measure(args)


if __name__ == "__main__":
    sys.exit(main())
