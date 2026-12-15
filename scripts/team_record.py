"""The private team record: tasks and decisions kept as Markdown files with TOML frontmatter.

Stdlib only. Every function returns new objects; nothing here mutates a task in place.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

STATES: tuple[str, ...] = (
    "idea",
    "ready",
    "designing",
    "building",
    "in-review",
    "merged",
    "awaiting-deploy",
    "deployed",
    "blocked",
    "dropped",
)
ACTIVE_STATES: frozenset[str] = frozenset({"designing", "building", "in-review"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "idea": frozenset({"ready", "dropped"}),
    "ready": frozenset({"designing", "building", "blocked", "dropped"}),
    "designing": frozenset({"ready", "building", "blocked", "dropped"}),
    "building": frozenset({"in-review", "blocked", "dropped"}),
    "in-review": frozenset({"building", "merged", "blocked", "dropped"}),
    "merged": frozenset({"awaiting-deploy"}),
    "awaiting-deploy": frozenset({"deployed", "blocked"}),
    "blocked": frozenset(
        {"ready", "designing", "building", "in-review", "awaiting-deploy", "dropped"}
    ),
    "deployed": frozenset(),
    "dropped": frozenset(),
}

HISTORY_HEADING = "## 历史"
FENCE = "+++"
TASK_REQUIRED = ("id", "title", "state", "created", "updated")
DECISION_REQUIRED = ("id", "title", "date")


class RecordError(Exception):
    """A record file is malformed or a requested change is not allowed."""


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    state: str
    created: str
    updated: str
    depends_on: tuple[str, ...]
    claims: tuple[str, ...]
    area: tuple[str, ...]
    branch: str
    worktree: str
    pr: int
    decisions: tuple[str, ...]
    body: str
    path: Path


@dataclass(frozen=True)
class Decision:
    id: str
    title: str
    date: str
    area: tuple[str, ...]
    source: str
    supersedes: str
    superseded_by: str
    body: str
    path: Path


def _split(path: Path) -> tuple[dict, str]:
    """Return the frontmatter table and the body of a record file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RecordError(f"{path.name}: cannot read file: {exc}") from exc
    if not text.startswith(FENCE + "\n"):
        raise RecordError(f"{path.name}: missing '{FENCE}' frontmatter")
    rest = text[len(FENCE) + 1 :]
    if rest.startswith(FENCE):
        head, after = "", rest[len(FENCE) :]
    else:
        end = rest.find("\n" + FENCE)
        if end == -1:
            raise RecordError(f"{path.name}: frontmatter is not closed with '{FENCE}'")
        head, after = rest[: end + 1], rest[end + 1 + len(FENCE) :]
    try:
        table = tomllib.loads(head)
    except tomllib.TOMLDecodeError as exc:
        raise RecordError(f"{path.name}: bad TOML in frontmatter: {exc}") from exc
    # The closing fence line ends with a newline, then one blank line before the body.
    body = after.removeprefix("\n").removeprefix("\n")
    return table, body


def _require(path: Path, table: dict, keys: tuple[str, ...]) -> None:
    missing = [key for key in keys if key not in table]
    if missing:
        raise RecordError(f"{path.name}: missing required keys: {', '.join(missing)}")


def _text(path: Path, table: dict, key: str) -> str:
    value = table.get(key, "")
    if not isinstance(value, str):
        raise RecordError(f"{path.name}: '{key}' must be a string")
    return value


def _texts(path: Path, table: dict, key: str) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RecordError(f"{path.name}: '{key}' must be a list of strings")
    return tuple(value)


def parse_task(path: Path) -> Task:
    table, body = _split(path)
    _require(path, table, TASK_REQUIRED)
    pr = table.get("pr", 0)
    if isinstance(pr, bool) or not isinstance(pr, int):
        raise RecordError(f"{path.name}: 'pr' must be an integer")
    return Task(
        id=_text(path, table, "id"),
        title=_text(path, table, "title"),
        state=_text(path, table, "state"),
        created=_text(path, table, "created"),
        updated=_text(path, table, "updated"),
        depends_on=_texts(path, table, "depends_on"),
        claims=_texts(path, table, "claims"),
        area=_texts(path, table, "area"),
        branch=_text(path, table, "branch"),
        worktree=_text(path, table, "worktree"),
        pr=pr,
        decisions=_texts(path, table, "decisions"),
        body=body,
        path=path,
    )


def parse_decision(path: Path) -> Decision:
    table, body = _split(path)
    _require(path, table, DECISION_REQUIRED)
    return Decision(
        id=_text(path, table, "id"),
        title=_text(path, table, "title"),
        date=_text(path, table, "date"),
        area=_texts(path, table, "area"),
        source=_text(path, table, "source"),
        supersedes=_text(path, table, "supersedes"),
        superseded_by=_text(path, table, "superseded_by"),
        body=body,
        path=path,
    )


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _array(values: Iterable[str]) -> str:
    return "[" + ", ".join(_quote(value) for value in values) + "]"


def render_task(task: Task) -> str:
    head = [
        f"id = {_quote(task.id)}",
        f"title = {_quote(task.title)}",
        f"state = {_quote(task.state)}",
        f"created = {_quote(task.created)}",
        f"updated = {_quote(task.updated)}",
        f"depends_on = {_array(task.depends_on)}",
        f"claims = {_array(task.claims)}",
        f"area = {_array(task.area)}",
        f"branch = {_quote(task.branch)}",
        f"worktree = {_quote(task.worktree)}",
        f"pr = {task.pr}",
        f"decisions = {_array(task.decisions)}",
    ]
    return f"{FENCE}\n" + "\n".join(head) + f"\n{FENCE}\n\n{task.body}"


def render_decision(decision: Decision) -> str:
    head = [
        f"id = {_quote(decision.id)}",
        f"title = {_quote(decision.title)}",
        f"date = {_quote(decision.date)}",
        f"area = {_array(decision.area)}",
        f"source = {_quote(decision.source)}",
        f"supersedes = {_quote(decision.supersedes)}",
        f"superseded_by = {_quote(decision.superseded_by)}",
    ]
    return f"{FENCE}\n" + "\n".join(head) + f"\n{FENCE}\n\n{decision.body}"


def _load(folder: Path, parse):
    if not folder.is_dir():
        return []
    return sorted((parse(path) for path in folder.glob("*.md")), key=lambda item: item.id)


def load_tasks(root: Path) -> list[Task]:
    return _load(root / "tasks", parse_task)


def load_decisions(root: Path) -> list[Decision]:
    return _load(root / "decisions", parse_decision)


def next_id(existing: Iterable[str], prefix: str) -> str:
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    numbers = [int(m.group(1)) for item in existing if (m := pattern.match(item))]
    return f"{prefix}-{max(numbers, default=0) + 1:04d}"


def _append_history(body: str, line: str) -> str:
    """Add a line at the end of the history section, creating the section if needed."""
    marker = body.find(HISTORY_HEADING)
    if marker == -1:
        return body.rstrip("\n") + f"\n\n{HISTORY_HEADING}\n{line}\n"
    next_section = body.find("\n## ", marker + len(HISTORY_HEADING))
    end = len(body) if next_section == -1 else next_section
    section = body[marker:end].rstrip("\n") + f"\n{line}\n"
    tail = "" if next_section == -1 else "\n" + body[end:].lstrip("\n")
    return body[:marker] + section + tail


def transition(task: Task, new_state: str, note: str, shift: str, today: str) -> Task:
    if new_state not in TRANSITIONS.get(task.state, frozenset()):
        raise RecordError(f"{task.path.name}: cannot move {task.state} → {new_state}")
    line = f"- {today} [{shift}] {task.state} → {new_state}: {note}"
    return replace(task, state=new_state, updated=today, body=_append_history(task.body, line))


def _check_file_name(item: Task | Decision) -> list[str]:
    if item.path.name.startswith(item.id):
        return []
    return [f"{item.path.name}: file name does not start with its id {item.id}"]


def _check_unique(items: list) -> list[str]:
    seen: dict[str, str] = {}
    problems = []
    for item in items:
        if item.id in seen:
            problems.append(f"{item.path.name}: duplicate id {item.id} (also in {seen[item.id]})")
        seen.setdefault(item.id, item.path.name)
    return problems


def _check_task(task: Task, task_ids: set[str], decision_ids: set[str]) -> list[str]:
    name = task.path.name
    problems = _check_file_name(task)
    if task.state not in STATES:
        problems.append(f"{name}: unknown state '{task.state}'")
    if task.state in ACTIVE_STATES and not task.claims:
        problems.append(f"{name}: {task.state} task has no claims")
    if task.state == "in-review" and not (task.pr > 0 or task.branch):
        problems.append(f"{name}: in-review task has neither a pr nor a branch")
    problems += [
        f"{name}: depends_on {ref} does not exist" for ref in task.depends_on if ref not in task_ids
    ]
    problems += [
        f"{name}: decision {ref} does not exist"
        for ref in task.decisions
        if ref not in decision_ids
    ]
    return problems


def _load_each(folder: Path, parse) -> tuple[list, list[str]]:
    """Load every file in a folder, reporting unreadable ones instead of raising."""
    items, problems = [], []
    if not folder.is_dir():
        return items, problems
    for path in sorted(folder.glob("*.md")):
        try:
            items.append(parse(path))
        except RecordError as exc:
            problems.append(str(exc))
    return items, problems


def validate(root: Path) -> list[str]:
    tasks, problems = _load_each(root / "tasks", parse_task)
    decisions, decision_problems = _load_each(root / "decisions", parse_decision)
    problems += decision_problems
    task_ids = {task.id for task in tasks}
    decision_ids = {decision.id for decision in decisions}
    problems += _check_unique(tasks) + _check_unique(decisions)
    for task in tasks:
        problems += _check_task(task, task_ids, decision_ids)
    for decision in decisions:
        problems += _check_file_name(decision)
        if decision.superseded_by and decision.superseded_by not in decision_ids:
            problems.append(
                f"{decision.path.name}: superseded_by {decision.superseded_by} does not exist"
            )
    return problems


def normalize_claim(path: str) -> str:
    """Drop leading ./, merge repeated slashes and drop the trailing slash."""
    cleaned = re.sub(r"/{2,}", "/", path.strip())
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def claims_overlap(a: str, b: str) -> bool:
    """True when the normalized paths are equal or one contains the other."""
    left, right = normalize_claim(a), normalize_claim(b)
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def conflicting_tasks(task: Task, others: Iterable[Task]) -> list[tuple[str, str, str]]:
    """(other id, my path, other path) for every overlap with another active task."""
    found: list[tuple[str, str, str]] = []
    for other in others:
        if other.id == task.id or other.state not in ACTIVE_STATES:
            continue
        for mine in task.claims:
            for theirs in other.claims:
                if claims_overlap(mine, theirs):
                    found.append((other.id, normalize_claim(mine), normalize_claim(theirs)))
    return found


def decisions_for(task: Task, decisions: Iterable[Decision]) -> list[Decision]:
    """Current decisions that share at least one area with the task."""
    areas = set(task.area)
    return [d for d in decisions if not d.superseded_by and areas.intersection(d.area)]


def _board_line(task: Task) -> str:
    suffix = f" (PR #{task.pr})" if task.pr else ""
    return f"- {task.id} {task.title}{suffix}"


def render_board(tasks: Sequence[Task], decisions: Sequence[Decision], today: str) -> str:
    lines = [f"# 看板（{today} 生成，勿手改）", ""]
    for state in STATES:
        lines += [f"## {state}", ""]
        lines += [_board_line(t) for t in tasks if t.state == state]
        lines.append("")
    lines += ["## 决定（按领域）", ""]
    by_area: dict[str, list[Decision]] = {}
    for decision in decisions:
        if decision.superseded_by:
            continue
        for area in decision.area or ("（无领域）",):
            by_area.setdefault(area, []).append(decision)
    for area in sorted(by_area):
        lines.append(f"### {area}")
        lines += [f"- {d.id} {d.title}" for d in by_area[area]]
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


RECORD_FOLDERS: tuple[str, ...] = ("tasks", "decisions", "shifts")
RECORD_FILES: dict[str, str] = {
    "charter.md": "# 团队章程\n",
    "inbox.md": "# 收件箱\n",
    "asks.md": "# 待问负责人\n",
    "board.md": "# 看板\n",
}
LOCK_NAME = "shift.lock"
DEFAULT_LOCK_HOURS = 4.0


def default_root(cwd: Path) -> Path:
    """The team record lives in the main checkout, even when called from a worktree."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, NotADirectoryError) as exc:
        raise RecordError(f"{cwd} is not inside a git repository") from exc
    return Path(result.stdout.strip()).resolve().parent / ".local" / "team"


def init_record(root: Path) -> list[Path]:
    """Create whatever is missing under root; never overwrite. Returns what was created."""
    created: list[Path] = []
    for name in RECORD_FOLDERS:
        folder = root / name
        if not folder.is_dir():
            folder.mkdir(parents=True)
            created.append(folder)
    for name, title in RECORD_FILES.items():
        path = root / name
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(title)
        except FileExistsError:
            continue
        created.append(path)
    return created


def append_wish(root: Path, text: str, today: str) -> None:
    """Add the owner's words to the inbox exactly as given."""
    with (root / "inbox.md").open("a", encoding="utf-8") as handle:
        handle.write(f"- {today} 「{text}」\n")


def _stage_lock(root: Path, session: str, now: datetime) -> Path:
    """Write the lock content to a private file so it can appear in place already complete."""
    fd, name = tempfile.mkstemp(dir=root, prefix=f".{LOCK_NAME}.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"session": session, "started": now.isoformat()}))
    return Path(name)


def _create_lock(root: Path, session: str, now: datetime) -> bool:
    """Create shift.lock complete or not at all; False if somebody else's lock exists."""
    staged = _stage_lock(root, session, now)
    try:
        os.link(staged, root / LOCK_NAME)
    except FileExistsError:
        return False
    finally:
        staged.unlink(missing_ok=True)
    return True


def _refresh_lock(root: Path, session: str, now: datetime) -> None:
    os.replace(_stage_lock(root, session, now), root / LOCK_NAME)


def _read_lock(path: Path) -> tuple[str, datetime]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["session"], datetime.fromisoformat(data["started"])
    except FileNotFoundError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RecordError(f"{path}: shift lock is unreadable") from exc


def _take_over_stale(root: Path, session: str, now: datetime, seen: tuple[str, datetime]) -> bool:
    """Move the stale lock aside, then race for a fresh one; the loser gets False."""
    path = root / LOCK_NAME
    aside = path.with_name(f"{LOCK_NAME}.stale.{session}.{os.getpid()}")
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        return _create_lock(root, session, now)
    try:
        moved = _read_lock(aside)
    except RecordError:
        moved = None
    if moved != seen:
        # Another shift took over first and we moved its fresh lock: put it back.
        try:
            os.link(aside, path)
        except FileExistsError:
            pass
        aside.unlink(missing_ok=True)
        return False
    aside.unlink(missing_ok=True)
    return _create_lock(root, session, now)


def acquire_lock(
    root: Path, session: str, now: datetime, max_hours: float = DEFAULT_LOCK_HOURS
) -> bool:
    """Take the shift lock. Free, own or stale locks are taken; a live foreign lock is not."""
    if _create_lock(root, session, now):
        return True
    try:
        seen = _read_lock(root / LOCK_NAME)
    except FileNotFoundError:
        return _create_lock(root, session, now)
    holder, started = seen
    if holder == session:
        _refresh_lock(root, session, now)
        return True
    if now - started <= timedelta(hours=max_hours):
        return False
    return _take_over_stale(root, session, now, seen)


def release_lock(root: Path, session: str) -> None:
    """Remove the lock if it is ours; refuse another session's lock."""
    path = root / LOCK_NAME
    if not path.exists():
        return
    holder, _ = _read_lock(path)
    if holder != session:
        raise RecordError(f"shift lock is held by {holder}, not {session}")
    path.unlink()


Runner = Callable[[list[str], Path], str]


def run_command(args: list[str], cwd: Path) -> str:
    """Run a command and return stdout; failure raises RecordError with command and stderr."""
    command = " ".join(args)
    try:
        done = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise RecordError(f"cannot run `{command}`: {exc}") from exc
    if done.returncode != 0:
        raise RecordError(
            f"`{command}` failed with exit code {done.returncode}: {done.stderr.strip()}"
        )
    return done.stdout


@dataclass(frozen=True)
class BranchInfo:
    name: str
    ahead: int
    pr: int
    pr_state: str


@dataclass(frozen=True)
class Inventory:
    unnamed_branches: tuple[BranchInfo, ...]
    unnamed_worktrees: tuple[str, ...]
    unnamed_prs: tuple[int, ...]
    merged_prs: tuple[int, ...]


def _list_branches(repo: Path, run: Runner) -> list[str]:
    out = run(["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"], repo)
    return [line.strip() for line in out.splitlines() if line.strip()]


def _list_worktrees(repo: Path, run: Runner) -> list[str]:
    out = run(["git", "worktree", "list", "--porcelain"], repo)
    return [line[len("worktree ") :] for line in out.splitlines() if line.startswith("worktree ")]


def _list_prs(repo: Path, run: Runner) -> list[dict]:
    args = ["gh", "pr", "list", "--state", "all", "--limit", "1000"]
    out = run([*args, "--json", "number,headRefName,state"], repo)
    try:
        prs = json.loads(out)
        return [
            {"number": int(p["number"]), "head": str(p["headRefName"]), "state": str(p["state"])}
            for p in prs
        ]
    except (ValueError, TypeError, KeyError) as exc:
        raise RecordError(f"gh pr list returned unreadable output: {exc}") from exc


def _resolved(path: str) -> str:
    return str(Path(path).resolve())


def take_inventory(repo: Path, tasks: Iterable[Task], run: Runner = run_command) -> Inventory:
    """List branches, worktrees and PRs that no task names, and merged PRs still in review."""
    tasks = list(tasks)
    named_branches = {t.branch for t in tasks if t.branch}
    named_worktrees = {_resolved(t.worktree) for t in tasks if t.worktree}
    named_prs = {t.pr for t in tasks if t.pr}

    prs = _list_prs(repo, run)
    latest_by_branch: dict[str, dict] = {}
    for pr in prs:
        known = latest_by_branch.get(pr["head"])
        if known is None or pr["number"] > known["number"]:
            latest_by_branch[pr["head"]] = pr

    branches = []
    for name in _list_branches(repo, run):
        if name == "main" or name in named_branches:
            continue
        ahead = int(run(["git", "rev-list", "--count", f"origin/main..{name}"], repo).strip())
        if ahead <= 0:
            continue
        pr = latest_by_branch.get(name)
        branches.append(
            BranchInfo(name, ahead, pr["number"] if pr else 0, pr["state"] if pr else "")
        )

    worktrees = tuple(
        path for path in _list_worktrees(repo, run)[1:] if _resolved(path) not in named_worktrees
    )
    unnamed_prs = tuple(
        pr["number"] for pr in prs if pr["state"] == "OPEN" and pr["number"] not in named_prs
    )
    merged_numbers = {pr["number"] for pr in prs if pr["state"] == "MERGED"}
    merged = tuple(
        t.pr for t in tasks if t.state == "in-review" and t.pr and t.pr in merged_numbers
    )
    return Inventory(tuple(branches), worktrees, unnamed_prs, merged)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

EXIT_PROBLEM = 1
EXIT_LOCK_HELD = 3
SLUG_MAX = 40
TASK_BODY = "## 为什么\n\n{why}\n\n## 做完的标准\n\n{done}\n\n{history}\n{line}\n"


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
    raise RecordError(f"unknown {kind} {item_id}")


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def _cmd_init(args: argparse.Namespace) -> int:
    for path in init_record(args.root):
        print(path)
    return 0


def _cmd_wish(args: argparse.Namespace) -> int:
    append_wish(args.root, args.text, args.today)
    return 0


def _cmd_new_task(args: argparse.Namespace) -> int:
    task_id = next_id((t.id for t in load_tasks(args.root)), "T")
    who = f" [{args.shift}]" if args.shift else ""
    line = f"- {args.today}{who} created as {args.state}"
    task = Task(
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
            why=args.why, done=args.done_when, history=HISTORY_HEADING, line=line
        ),
        path=args.root / "tasks" / _file_name(task_id, args.title),
    )
    _write(task.path, render_task(task))
    print(task_id)
    return 0


def _cmd_set_state(args: argparse.Namespace) -> int:
    task = _find(load_tasks(args.root), args.id, "task")
    moved = transition(task, args.state, args.note, args.shift, args.today)
    _write(moved.path, render_task(moved))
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
    task = _find(load_tasks(args.root), args.id, "task")
    changes = _changes(args)
    who = f" [{args.shift}]" if args.shift else ""
    what = args.note or "fields " + ", ".join(sorted(changes))
    body = _append_history(task.body, f"- {args.today}{who} updated: {what}")
    changed = replace(task, **changes, updated=args.today, body=body)
    _write(changed.path, render_task(changed))
    return 0


def _cmd_check_claims(args: argparse.Namespace) -> int:
    tasks = load_tasks(args.root)
    task = _find(tasks, args.id, "task")
    found = conflicting_tasks(task, tasks)
    for other, mine, theirs in found:
        print(f"{other}: {mine} overlaps {theirs}")
    return EXIT_PROBLEM if found else 0


def _cmd_new_decision(args: argparse.Namespace) -> int:
    decisions = load_decisions(args.root)
    old = _find(decisions, args.supersedes, "decision") if args.supersedes else None
    decision_id = next_id((d.id for d in decisions), "D")
    decision = Decision(
        id=decision_id,
        title=args.title,
        date=args.today,
        area=tuple(args.area or ()),
        source=args.source,
        supersedes=args.supersedes,
        superseded_by="",
        body="## 决定\n\n## 理由\n",
        path=args.root / "decisions" / _file_name(decision_id, args.title),
    )
    _write(decision.path, render_decision(decision))
    if old is not None:
        _write(old.path, render_decision(replace(old, superseded_by=decision_id)))
    print(decision_id)
    return 0


def _cmd_decisions_for(args: argparse.Namespace) -> int:
    task = _find(load_tasks(args.root), args.id, "task")
    for decision in decisions_for(task, load_decisions(args.root)):
        print(f"{decision.id} {decision.title}")
    return 0


def _cmd_board(args: argparse.Namespace) -> int:
    board = render_board(load_tasks(args.root), load_decisions(args.root), args.today)
    _write(args.root / "board.md", board)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    problems = validate(args.root)
    for problem in problems:
        print(problem)
    return EXIT_PROBLEM if problems else 0


def _cmd_lock(args: argparse.Namespace) -> int:
    if args.action == "release":
        release_lock(args.root, args.session)
        return 0
    if acquire_lock(args.root, args.session, datetime.now(), args.max_hours):
        return 0
    print(f"shift lock is held by another session (not {args.session})", file=sys.stderr)
    return EXIT_LOCK_HELD


def _cmd_inventory(args: argparse.Namespace) -> int:
    repo = args.repo or args.root.resolve().parents[1]
    found = take_inventory(repo, load_tasks(args.root), run=run_command)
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
    new.add_argument("--state", default="idea", choices=STATES)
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
    lock.add_argument("--max-hours", type=float, default=DEFAULT_LOCK_HOURS)

    inv = add("inventory", _cmd_inventory, "branches, worktrees and PRs no task names, as JSON")
    inv.add_argument("--repo", type=Path, help="default: two levels above --root")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.root = args.root if args.root is not None else default_root(Path.cwd())
        args.today = args.today or datetime.now().strftime("%Y-%m-%d")
        return args.func(args)
    except RecordError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_PROBLEM


if __name__ == "__main__":
    raise SystemExit(main())
