"""PreToolUse hook for the unattended dev team: blocks a few dangerous git/gh commands.

Stdlib only. Reads the hook JSON on stdin. Exit 2 (reason on stderr) only on a positive
match; any malformed input or internal error exits 0 so a bug here never blocks a session.

Known limits: commands wrapped in `bash -c "..."`, `$(...)` or aliases are not inspected,
and text inside quotes is never treated as a command (an `echo "gh pr merge --admin"` passes).
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from collections.abc import Callable
from typing import TextIO

BACKUP_PREFIX = "refs/backup/team/"
GIT_TIMEOUT_SECONDS = 5

REASON_ADMIN = "团队不用管理员绕过合并；等 CI 全绿后用普通合并。"
REASON_PUSH_MAIN = "团队不直接推送到 main；改动走 PR。"
REASON_WORKTREE_FORCE = "不强删 worktree；先确认里面没有未提交的改动。"

# `git` global options that consume the next token, and `git push` options that do.
_GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
_PUSH_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}


def _reason_backup(branch: str) -> str:
    return f"删分支前先存备份：git update-ref {BACKUP_PREFIX}{branch} {branch}"


def _segments(command: str) -> list[list[str]]:
    """Split a command into simple commands; a line that will not tokenise is dropped."""
    segments: list[list[str]] = []
    for line in command.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        current: list[str] = []
        for token in tokens:
            if token and set(token) <= set(";&|()"):
                if current:
                    segments.append(current)
                current = []
            else:
                current.append(token)
        if current:
            segments.append(current)
    return segments


def _git_subcommand(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Return (subcommand, args) for a `git ...` segment, skipping global options."""
    if not tokens or tokens[0] != "git":
        return None
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _GIT_GLOBAL_WITH_VALUE else 1
    if index >= len(tokens):
        return None
    return tokens[index], tokens[index + 1 :]


def _short_flags(args: list[str]) -> str:
    return "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))


def _positionals(args: list[str], with_value: frozenset[str] | set[str] = frozenset()) -> list[str]:
    result: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in with_value:
            skip = True
        elif not arg.startswith("-"):
            result.append(arg)
    return result


def _branch_name(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def _targets_main(refspec: str) -> bool:
    spec = refspec.lstrip("+")
    return spec in ("main", "refs/heads/main") or spec.endswith((":main", ":refs/heads/main"))


def _check_push(
    args: list[str], current_branch: Callable[[], str], ref_exists: Callable[[str], bool]
) -> str | None:
    positionals = _positionals(args, _PUSH_WITH_VALUE)
    if any(_targets_main(p) for p in positionals):
        return REASON_PUSH_MAIN
    refspecs = positionals[1:]
    if not refspecs and "--tags" not in args and current_branch() == "main":
        return REASON_PUSH_MAIN
    deleting = "--delete" in args or "d" in _short_flags(args)
    doomed = refspecs if deleting else [r[1:] for r in refspecs if r.startswith(":") and len(r) > 1]
    for ref in doomed:
        branch = _branch_name(ref)
        if not ref_exists(BACKUP_PREFIX + branch):
            return _reason_backup(branch)
    return None


def _check_branch(args: list[str], ref_exists: Callable[[str], bool]) -> str | None:
    shorts = _short_flags(args)
    deleting = "--delete" in args or "d" in shorts or "D" in shorts
    forcing = "--force" in args or "f" in shorts or "D" in shorts
    if not (deleting and forcing):
        return None
    for branch in _positionals(args):
        if not ref_exists(BACKUP_PREFIX + branch):
            return _reason_backup(branch)
    return None


def _check_segment(
    tokens: list[str], current_branch: Callable[[], str], ref_exists: Callable[[str], bool]
) -> str | None:
    if tokens[0] == "gh":
        if tokens[1:3] == ["pr", "merge"] and "--admin" in tokens:
            return REASON_ADMIN
        return None
    parsed = _git_subcommand(tokens)
    if parsed is None:
        return None
    subcommand, args = parsed
    if subcommand == "push":
        return _check_push(args, current_branch, ref_exists)
    if subcommand == "branch":
        return _check_branch(args, ref_exists)
    if subcommand == "worktree" and args[:1] == ["remove"]:
        if "--force" in args or "f" in _short_flags(args[1:]):
            return REASON_WORKTREE_FORCE
    return None


def blocked_reason(
    command: str,
    *,
    current_branch: Callable[[], str],
    ref_exists: Callable[[str], bool],
) -> str | None:
    """Return the Chinese reason this command must be blocked, or None to allow it."""
    for tokens in _segments(command):
        reason = _check_segment(tokens, current_branch, ref_exists)
        if reason is not None:
            return reason
    return None


def _run_git(cwd: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def git_current_branch(cwd: str) -> str:
    """The checked-out branch in `cwd`, or "" when it cannot be determined."""
    result = _run_git(cwd, "symbolic-ref", "--short", "-q", "HEAD")
    if result is None or result.returncode != 0:
        return ""
    return result.stdout.strip()


def git_ref_exists(cwd: str, ref: str) -> bool:
    """False only when git positively says the ref is missing; any error counts as present."""
    result = _run_git(cwd, "rev-parse", "--verify", "--quiet", ref)
    return result is None or result.returncode != 1


def main(stdin: TextIO = sys.stdin) -> int:
    try:
        payload = json.load(stdin)
        if payload.get("tool_name") != "Bash":
            return 0
        command = payload["tool_input"]["command"]
        cwd = payload.get("cwd") or "."
        if not isinstance(command, str) or not isinstance(cwd, str):
            return 0
        reason = blocked_reason(
            command,
            current_branch=lambda: git_current_branch(cwd),
            ref_exists=lambda ref: git_ref_exists(cwd, ref),
        )
    except Exception:  # noqa: BLE001 - a hook bug must never block every session
        return 0
    if reason is None:
        return 0
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
