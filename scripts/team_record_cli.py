"""Command line for the private team record (see team_record.py for the model).

Run it as `python3 scripts/team_record.py <subcommand> ...`; that file hands over to main().
Core functions are looked up as `rec.<name>` at call time so tests can monkeypatch them.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

try:
    import team_record as rec
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import team_record as rec

EXIT_PROBLEM = 1
EXIT_LOCK_HELD = 3
SLUG_MAX = 40
TASK_BODY = "## 为什么\n\n{why}\n\n## 做完的标准\n\n{done}\n\n{history}\n{line}\n"
DECISION_BODY = "## 背景\n\n## 决定\n\n## 理由\n\n## 错了的代价\n"


def _slug(title: str) -> str:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return "-".join(words)[:SLUG_MAX].strip("-")


def _file_name(item_id: str, title: str) -> str:
    slug = _slug(title)
    return f"{item_id}-{slug}.md" if slug else f"{item_id}.md"


def _find(items: Iterable, item_id: str, kind: str):
    for item in items:
        if item.id == item_id:
            return item
    raise rec.RecordError(f"unknown {kind} {item_id}")


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def _require_usable_claims(claims: Iterable[str] | None) -> None:
    """Refuse "" or "." claims: they overlap nothing, so check-claims could never stop a clash."""
    unusable = rec.unusable_claims(claims or ())
    if unusable:
        raise rec.RecordError(f"claim {unusable[0]!r} names no path; nothing written")


def _create(path: Path, item_id: str, text: str) -> None:
    """Create a new record file; never replace one, and never leave two files with one id."""
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError as exc:
        raise rec.RecordError(f"{item_id} already exists as {path.name}; nothing written") from exc
    twins = [
        other.name
        for other in path.parent.glob("*.md")
        if other != path and (other.name == f"{item_id}.md" or other.name.startswith(f"{item_id}-"))
    ]
    if twins:
        path.unlink()
        raise rec.RecordError(f"{item_id} already exists as {twins[0]}; nothing written")


def _cmd_init(args: argparse.Namespace) -> int:
    for path in rec.init_record(args.root):
        print(path)
    return 0


def _cmd_wish(args: argparse.Namespace) -> int:
    rec.append_wish(args.root, args.text, args.today)
    return 0


def _cmd_new_task(args: argparse.Namespace) -> int:
    _require_usable_claims(args.claims)
    task_id = rec.next_id((t.id for t in rec.load_tasks(args.root)), "T")
    who = f" [{args.shift}]" if args.shift else ""
    line = f"- {args.today}{who} created as {args.state}"
    task = rec.Task(
        id=task_id,
        title=args.title,
        state=args.state,
        created=args.today,
        updated=args.today,
        depends_on=(),
        claims=tuple(args.claims or ()),
        area=tuple(args.area or ()),
        branch=args.branch,
        worktree=args.worktree,
        pr=args.pr,
        decisions=(),
        body=TASK_BODY.format(
            why=args.why, done=args.done_when, history=rec.HISTORY_HEADING, line=line
        ),
        path=args.root / "tasks" / _file_name(task_id, args.title),
    )
    _create(task.path, task_id, rec.render_task(task))
    print(task_id)
    return 0


def _cmd_set_state(args: argparse.Namespace) -> int:
    task = _find(rec.load_tasks(args.root), args.id, "task")
    moved = rec.transition(task, args.state, args.note, args.shift, args.today)
    _write(moved.path, rec.render_task(moved))
    return 0


def _changes(args: argparse.Namespace) -> dict:
    """The fields the caller gave on `update`, keyed by Task field name."""
    given = {
        "claims": args.claims,
        "area": args.area,
        "decisions": args.decisions,
        "depends_on": args.depends_on,
        "branch": args.branch,
        "worktree": args.worktree,
        "pr": args.pr,
    }
    changes = {k: v for k, v in given.items() if v is not None}
    return {k: tuple(v) if isinstance(v, list) else v for k, v in changes.items()}


def _cmd_update(args: argparse.Namespace) -> int:
    _require_usable_claims(args.claims)
    task = _find(rec.load_tasks(args.root), args.id, "task")
    changes = _changes(args)
    who = f" [{args.shift}]" if args.shift else ""
    what = args.note or "fields " + ", ".join(sorted(changes))
    body = rec._append_history(task.body, f"- {args.today}{who} updated: {what}")
    changed = replace(task, **changes, updated=args.today, body=body)
    _write(changed.path, rec.render_task(changed))
    return 0


def _cmd_check_claims(args: argparse.Namespace) -> int:
    tasks = rec.load_tasks(args.root)
    task = _find(tasks, args.id, "task")
    found = rec.conflicting_tasks(task, tasks)
    for other, mine, theirs in found:
        print(f"{other}: {mine} overlaps {theirs}")
    return EXIT_PROBLEM if found else 0


def _cmd_new_decision(args: argparse.Namespace) -> int:
    decisions = rec.load_decisions(args.root)
    old = _find(decisions, args.supersedes, "decision") if args.supersedes else None
    decision_id = rec.next_id((d.id for d in decisions), "D")
    decision = rec.Decision(
        id=decision_id,
        title=args.title,
        date=args.today,
        area=tuple(args.area or ()),
        source=args.source,
        supersedes=args.supersedes,
        superseded_by="",
        body=DECISION_BODY,
        path=args.root / "decisions" / _file_name(decision_id, args.title),
    )
    _create(decision.path, decision_id, rec.render_decision(decision))
    if old is not None:
        _write(old.path, rec.render_decision(replace(old, superseded_by=decision_id)))
    print(decision_id)
    return 0


def _cmd_decisions_for(args: argparse.Namespace) -> int:
    task = _find(rec.load_tasks(args.root), args.id, "task")
    for decision in rec.decisions_for(task, rec.load_decisions(args.root)):
        print(f"{decision.id} {decision.title}")
    return 0


def _cmd_board(args: argparse.Namespace) -> int:
    tasks, decisions = rec.load_tasks(args.root), rec.load_decisions(args.root)
    _write(args.root / "board.md", rec.render_board(tasks, decisions, args.today))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    problems = rec.validate(args.root)
    for problem in problems:
        print(problem)
    return EXIT_PROBLEM if problems else 0


def _cmd_lock(args: argparse.Namespace) -> int:
    if args.action == "release":
        rec.release_lock(args.root, args.session)
        return 0
    if rec.acquire_lock(args.root, args.session, datetime.now(), args.max_hours):
        return 0
    print(f"shift lock is held by another session (not {args.session})", file=sys.stderr)
    return EXIT_LOCK_HELD


def _cmd_inventory(args: argparse.Namespace) -> int:
    repo = args.repo or args.root.resolve().parents[1]
    found = rec.take_inventory(repo, rec.load_tasks(args.root), run=rec.run_command)
    print(json.dumps(asdict(found), ensure_ascii=False, indent=2))
    return 0


def _add_task_fields(cmd: argparse.ArgumentParser, *, defaults: bool) -> None:
    """Fields shared by new-task and update; update leaves unset ones as None."""
    text, number = ("" if defaults else None), (0 if defaults else None)
    cmd.add_argument("--claims", action="append", help="path claimed (repeat; replaces)")
    cmd.add_argument("--area", action="append", help="area (repeat; replaces)")
    cmd.add_argument("--branch", default=text)
    cmd.add_argument("--worktree", default=text)
    cmd.add_argument("--pr", type=int, default=number)
    cmd.add_argument("--shift", default="")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="team_record", description="The private team record.")
    parser.add_argument("--root", type=Path, help="record folder (default: main checkout)")
    parser.add_argument("--today", default=None, help="YYYY-MM-DD (default: today)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:
        cmd = sub.add_parser(name, help=help_text, description=help_text)
        cmd.set_defaults(func=func)
        return cmd

    add("init", _cmd_init, "create the record folders and files")
    add("wish", _cmd_wish, "append the owner's words to the inbox").add_argument("text")

    new = add("new-task", _cmd_new_task, "create a task and print its id")
    new.add_argument("--title", required=True)
    new.add_argument("--state", default="idea", choices=rec.STATES)
    new.add_argument("--why", default="")
    new.add_argument("--done-when", default="")
    _add_task_fields(new, defaults=True)

    move = add("set-state", _cmd_set_state, "move a task to a new state")
    move.add_argument("id")
    move.add_argument("state")
    move.add_argument("--note", required=True)
    move.add_argument("--shift", required=True)

    upd = add("update", _cmd_update, "change only the given fields of a task")
    upd.add_argument("id")
    upd.add_argument("--decisions", action="append", help="decision id (repeat; replaces)")
    upd.add_argument("--depends-on", action="append", help="task id (repeat; replaces)")
    upd.add_argument("--note", default="")
    _add_task_fields(upd, defaults=False)

    add("check-claims", _cmd_check_claims, "list claim conflicts; exit 1 if any").add_argument("id")

    dec = add("new-decision", _cmd_new_decision, "record a decision and print its id")
    dec.add_argument("--title", required=True)
    dec.add_argument("--area", action="append")
    dec.add_argument("--source", required=True)
    dec.add_argument("--supersedes", default="")

    add("decisions-for", _cmd_decisions_for, "current decisions for a task").add_argument("id")
    add("board", _cmd_board, "write board.md")
    add("validate", _cmd_validate, "list record problems; exit 1 if any")

    lock = add("lock", _cmd_lock, "take or give back the shift lock (exit 3 if held)")
    lock.add_argument("action", choices=("acquire", "release"))
    lock.add_argument("--session", required=True)
    lock.add_argument("--max-hours", type=float, default=rec.DEFAULT_LOCK_HOURS)

    inv = add("inventory", _cmd_inventory, "branches, worktrees and PRs no task names, as JSON")
    inv.add_argument("--repo", type=Path, help="default: two levels above --root")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.root = args.root if args.root is not None else rec.default_root(Path.cwd())
        args.today = args.today or datetime.now().strftime("%Y-%m-%d")
        return args.func(args)
    except rec.RecordError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_PROBLEM


if __name__ == "__main__":
    raise SystemExit(main())
