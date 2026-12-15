"""PreToolUse hook for the unattended dev team: blocks a few dangerous git/gh commands.

Stdlib only. Reads the hook JSON on stdin. Exit 2 (reason on stderr) only on a positive
match; malformed input or an internal error exits 0 so a bug here never blocks a session.
The one deliberate exception: deleting a branch is allowed only when its backup ref is
positively confirmed in the repository the command will run in.

Known limits: `bash -c "..."`, `$(...)` and aliases are not inspected, and text inside
quotes is never treated as a command (`echo "gh pr merge --admin"` passes).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import TextIO

BACKUP_PREFIX = "refs/backup/team/"
GIT_TIMEOUT_SECONDS = 5

REASON_ADMIN = "团队不用管理员绕过合并；等 CI 全绿后用普通合并。"
REASON_PUSH_MAIN = "团队不直接推送到 main；改动走 PR。"
REASON_WORKTREE_FORCE = "不强删 worktree；先确认里面没有未提交的改动。"

_GIT_GLOBAL_WITH_VALUE = {"-c", "--git-dir", "--work-tree", "--namespace"}
_PUSH_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}

_SEPARATOR_CHARS = set(";&|()\n")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "}"}
_WRAPPERS = {"env", "command", "exec", "time", "nohup", "sudo"}
_WRAPPER_VALUE_OPTS = {
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}
    | {"--user", "--group", "--host", "--prompt", "--chdir"},
}


def _reason_backup(branch: str) -> str:
    return f"删分支前先存备份：git update-ref {BACKUP_PREFIX}{branch} {branch}"


@dataclass(frozen=True)
class _Lookups:
    """Repository lookups by directory; every failure maps to the safe answer."""

    branch_in: Callable[[str], str]
    ref_in: Callable[[str, str], bool | None]

    def branch(self, workdir: str | None) -> str:
        if workdir is None:
            return ""
        try:
            return self.branch_in(workdir)
        except Exception:  # noqa: BLE001 - unknown branch means no positive match
            return ""

    def backed_up(self, workdir: str | None, branch: str) -> bool:
        if workdir is None:
            return False
        try:
            return self.ref_in(workdir, BACKUP_PREFIX + branch) is True
        except Exception:  # noqa: BLE001 - an unconfirmed backup blocks the delete
            return False


# --- tokenising -----------------------------------------------------------------------


def _segments(command: str) -> list[list[str]]:
    """Split into simple commands; raises ValueError when the quoting is unbalanced."""
    text = command.replace("\\\r\n", "").replace("\\\n", "")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";()|&<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    segments: list[list[str]] = []
    current: list[str] = []
    for token in lexer:
        if token and set(token) <= _SEPARATOR_CHARS:
            if current:
                segments.append(current)
            current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _is_redirect(token: str) -> bool:
    return bool(token) and set(token) <= set("<>&") and ("<" in token or ">" in token)


def _strip_redirects(tokens: list[str]) -> list[str]:
    result: list[str] = []
    skip_operand = False
    for token in tokens:
        if skip_operand:
            skip_operand = False
        elif _is_redirect(token):
            if result and result[-1].isdigit():
                result.pop()
            skip_operand = True
        else:
            result.append(token)
    return result


def _strip_prefix(tokens: list[str]) -> list[str]:
    """Drop NAME=value assignments, shell keywords and command wrappers (env, sudo, ...)."""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        name = os.path.basename(token)
        if _ASSIGNMENT.match(token) or token in _KEYWORDS:
            i += 1
        elif name in _WRAPPERS:
            i += 1
            value_opts = _WRAPPER_VALUE_OPTS.get(name, set())
            while i < len(tokens) and (
                tokens[i].startswith("-") or (name == "env" and _ASSIGNMENT.match(tokens[i]))
            ):
                i += 2 if tokens[i] in value_opts else 1
        else:
            break
    return tokens[i:]


# --- working directory tracking -------------------------------------------------------


def _resolve(workdir: str | None, target: str) -> str | None:
    """Directory after `cd target` from `workdir`; None when it cannot be known."""
    if any(char in target for char in "$`") or target == "-":
        return None
    expanded = os.path.expanduser(target)
    if os.path.isabs(expanded):
        return expanded
    return None if workdir is None else os.path.join(workdir, expanded)


def _cd_target(workdir: str | None, args: list[str]) -> str | None:
    paths = [a for a in args if a != "--" and (a == "-" or not a.startswith("-"))]
    return _resolve(workdir, paths[0] if paths else "~")


def _git_subcommand(
    tokens: list[str], workdir: str | None
) -> tuple[str, list[str], str | None] | None:
    """(subcommand, args, directory it runs in) for a git segment, honouring -C."""
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        if tokens[index] == "-C" and index + 1 < len(tokens):
            workdir = _resolve(workdir, tokens[index + 1])
            index += 2
        else:
            index += 2 if tokens[index] in _GIT_GLOBAL_WITH_VALUE else 1
    if index >= len(tokens):
        return None
    return tokens[index], tokens[index + 1 :], workdir


# --- rules ----------------------------------------------------------------------------


def _short_flags(args: list[str]) -> str:
    return "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))


def _positionals(args: list[str], with_value: set[str] | None = None) -> list[str]:
    with_value = with_value or set()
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


def _push_destination(spec: str, current: Callable[[], str]) -> str:
    source, colon, destination = spec.lstrip("+").partition(":")
    if colon:
        return destination
    return current() if source in ("HEAD", "@") else source


def _destination_is_main(destination: str) -> bool:
    if "*" in destination:
        return any(fnmatch.fnmatchcase(c, destination) for c in ("refs/heads/main", "main"))
    return destination in ("main", "refs/heads/main")


def _check_push(args: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    if "--all" in args or "--mirror" in args:
        return REASON_PUSH_MAIN
    positionals = _positionals(args, _PUSH_WITH_VALUE)
    if positionals[:1] in (["main"], ["refs/heads/main"]):
        return REASON_PUSH_MAIN
    refspecs = positionals[1:]
    if not refspecs:
        bare_on_main = "--tags" not in args and lookups.branch(workdir) == "main"
        return REASON_PUSH_MAIN if bare_on_main else None
    if any(
        _destination_is_main(_push_destination(s, lambda: lookups.branch(workdir)))
        for s in refspecs
    ):
        return REASON_PUSH_MAIN
    deleting = "--delete" in args or "d" in _short_flags(args)
    doomed = refspecs if deleting else [r[1:] for r in refspecs if r.startswith(":") and len(r) > 1]
    return _first_unbacked(doomed, workdir, lookups)


def _first_unbacked(refs: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    for ref in refs:
        branch = _branch_name(ref)
        if not lookups.backed_up(workdir, branch):
            return _reason_backup(branch)
    return None


def _check_branch(args: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    shorts = _short_flags(args)
    deleting = "--delete" in args or "d" in shorts or "D" in shorts
    forcing = "--force" in args or "f" in shorts or "D" in shorts
    if not (deleting and forcing):
        return None
    return _first_unbacked(_positionals(args), workdir, lookups)


def _check_gh(tokens: list[str]) -> str | None:
    if "pr" in tokens and "--admin" in tokens:
        if "merge" in tokens[tokens.index("pr") + 1 :]:
            return REASON_ADMIN
    return None


def _check_git(tokens: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    parsed = _git_subcommand(tokens, workdir)
    if parsed is None:
        return None
    subcommand, args, where = parsed
    if subcommand == "push":
        return _check_push(args, where, lookups)
    if subcommand == "branch":
        return _check_branch(args, where, lookups)
    if subcommand == "worktree" and args[:1] == ["remove"]:
        if "--force" in args or "f" in _short_flags(args[1:]):
            return REASON_WORKTREE_FORCE
    return None


# --- fallback when the command cannot be tokenised -----------------------------------

_SEG = r"[^;&|\n]*"
_FALLBACK_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"\bgh\b{_SEG}\bpr\b{_SEG}\bmerge\b{_SEG}--admin"), REASON_ADMIN),
    (
        re.compile(
            rf"\bgit\b{_SEG}\bpush\b{_SEG}(?<![\w./-])(?:\+|[\w./*-]*:)?(?:refs/heads/)?main(?![\w./-])"
        ),
        REASON_PUSH_MAIN,
    ),
    (
        re.compile(rf"\bgit\b{_SEG}\bpush\b{_SEG}(?:\s--all\b|\s--mirror\b)"),
        REASON_PUSH_MAIN,
    ),
    (
        re.compile(
            rf"\bgit\b{_SEG}\bbranch\b(?:{_SEG}\s-[a-zA-Z]*D"
            rf"|(?={_SEG}(?:\s-[a-zA-Z]*d|--delete))(?={_SEG}(?:\s-[a-zA-Z]*f|--force)))"
        ),
        _reason_backup("<分支>"),
    ),
    (
        re.compile(rf"\bgit\b{_SEG}\bpush\b{_SEG}(?:\s--delete\b|\s-[a-zA-Z]*d\b|\s:[\w./-]+)"),
        _reason_backup("<分支>"),
    ),
    (
        re.compile(rf"\bgit\b{_SEG}\bworktree\s+remove\b{_SEG}(?:\s--force\b|\s-[a-zA-Z]*f)"),
        REASON_WORKTREE_FORCE,
    ),
)


def _fallback_reason(command: str) -> str | None:
    for pattern, reason in _FALLBACK_RULES:
        if pattern.search(command):
            return reason
    return None


# --- public API -----------------------------------------------------------------------


def blocked_reason(
    command: str,
    *,
    current_branch: Callable[[], str],
    ref_exists: Callable[[str], bool | None],
    cwd: str | None = None,
    branch_in: Callable[[str], str] | None = None,
    ref_in: Callable[[str, str], bool | None] | None = None,
) -> str | None:
    """Return the Chinese reason this command must be blocked, or None to allow it.

    `current_branch`/`ref_exists` answer for any directory; pass `branch_in`/`ref_in`
    (taking a directory first) to get directory-aware answers instead.
    """
    lookups = _Lookups(
        branch_in=branch_in or (lambda _dir: current_branch()),
        ref_in=ref_in or (lambda _dir, ref: ref_exists(ref)),
    )
    try:
        segments = _segments(command)
    except ValueError:
        return _fallback_reason(command)
    workdir: str | None = cwd or "."
    for raw in segments:
        tokens = _strip_prefix(_strip_redirects(raw))
        if not tokens:
            continue
        program = os.path.basename(tokens[0])
        if program == "cd":
            workdir = _cd_target(workdir, tokens[1:])
            continue
        if program == "gh":
            reason = _check_gh(tokens)
        elif program == "git":
            reason = _check_git(tokens, workdir, lookups)
        else:
            reason = None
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


def git_ref_exists(cwd: str, ref: str) -> bool | None:
    """True/False when git answers; None when the lookup failed or the answer is unclear."""
    result = _run_git(cwd, "rev-parse", "--verify", "--quiet", ref)
    if result is None or result.returncode not in (0, 1):
        return None
    return result.returncode == 0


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
            cwd=cwd,
            branch_in=git_current_branch,
            ref_in=git_ref_exists,
        )
    except Exception:  # noqa: BLE001 - a hook bug must never block every session
        return 0
    if reason is None:
        return 0
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
