"""PreToolUse hook for the unattended dev team: blocks a few dangerous git/gh commands.

Stdlib only. Reads the hook JSON on stdin. Exit 2 (reason on stderr) only on a positive
match; malformed input or an internal error exits 0 so a bug here never blocks a session.
The one deliberate exception: deleting a branch is allowed only when its backup ref is
positively confirmed in the repository the command will run in.

Known limits: `bash -c "..."`, `$(...)` and aliases are not inspected, and text inside
quotes is never treated as a command (`echo "gh pr merge --admin"` passes).

Threat model: this guard is a seatbelt against the team's own accidents, not a sandbox.
It does not model every shell form (abbreviated long options, xargs, `bash -c` strings,
aliases, functions). The CI-required ruleset on main does not stop the team: the team works
under the owner's admin account, which can bypass it (spec C15). So this guard, together with
the canary each shift runs to prove it is loaded (team-shift step 1), is what stops `--admin`
merges and direct pushes to main; reviewed pull requests guard against bad code.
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

# Options of `git` itself (before the subcommand). Anything else makes us fall back.
_GIT_DIR_OPTS = {"--git-dir", "--work-tree"}
_GIT_VALUE_OPTS = _GIT_DIR_OPTS | {"-c", "--namespace", "--config-env", "--super-prefix"}
_GIT_FLAGS = {
    "-p", "--paginate", "-P", "--no-pager", "--bare", "--no-replace-objects",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs",
    "--no-optional-locks", "--no-advice", "--version", "--help", "-h", "-v",
}  # fmt: skip
_PUSH_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}

_SEPARATOR_CHARS = set(";&|()\n")
_COMMENT_STARTS = set(" \t\r\n;&|()<>")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_GIT_ENV_PREFIXES = ("GIT_DIR=", "GIT_WORK_TREE=")
_KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "}"}
_WRAPPERS = {
    "env",
    "command",
    "exec",
    "time",
    "nohup",
    "sudo",
    "timeout",
    "nice",
    "ionice",
    "stdbuf",
}
_WRAPPER_VALUE_OPTS = {
    "env": {"-u", "-C", "--unset", "--chdir"},
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}
    | {"--user", "--group", "--host", "--prompt", "--chdir"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "--class", "--classdata"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
}
_WRAPPER_CHDIR_OPTS = {"env": {"-C", "--chdir"}, "sudo": {"-D", "--chdir"}}
_ENV_SPLIT_OPTS = {"-S", "--split-string"}


class _UnknownGitOption(Exception):
    """An option before the git subcommand that this guard does not understand."""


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


@dataclass(frozen=True)
class _Segment:
    """One simple command; `risky_cd` means a `cd` here may not affect later commands
    (subshell, `||`, pipeline or background), so the directory afterwards is unknown."""

    tokens: list[str]
    risky_cd: bool


def _strip_comments(text: str) -> str:
    """Remove `#` comments the way bash does: only where `#` starts a word, outside quotes."""
    result: list[str] = []
    quote = ""
    escaped = False
    skipping = False
    previous = "\n"
    for char in text:
        if skipping:
            if char == "\n":
                skipping = False
                result.append(char)
                previous = char
            continue
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "#" and previous in _COMMENT_STARTS:
            skipping = True
            continue
        result.append(char)
        previous = char
    return "".join(result)


def _is_risky(depth: int, previous_sep: str, next_sep: str) -> bool:
    background = next_sep.strip() in ("|", "|&", "&")
    return depth > 0 or "|" in previous_sep or background


def _segments(command: str) -> list[_Segment]:
    """Split into simple commands; raises ValueError when the quoting is unbalanced."""
    text = _strip_comments(command.replace("\\\r\n", "").replace("\\\n", ""))
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";()|&<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    pending: list[tuple[list[str], int, str, str]] = []
    current: list[str] = []
    depth, previous_sep, segment_depth, segment_prev = 0, "", 0, ""
    for token in lexer:
        if token and set(token) <= _SEPARATOR_CHARS:
            if current:
                pending.append((current, segment_depth, segment_prev, token))
            current = []
            depth += token.count("(") - token.count(")")
            previous_sep = token
        else:
            if not current:
                segment_depth, segment_prev = depth, previous_sep
            current.append(token)
    if current:
        pending.append((current, segment_depth, segment_prev, ""))
    return [_Segment(t, _is_risky(d, p, n)) for t, d, p, n in pending]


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


def _env_split_value(option: str, following: list[str]) -> tuple[str, int] | None:
    """The command string of `env -S value` / `--split-string[=]value`, and tokens it used."""
    if option in _ENV_SPLIT_OPTS:
        return (following[0], 2) if following else None
    if option.startswith("--split-string="):
        return option.split("=", 1)[1], 1
    if option.startswith("-S") and not option.startswith("--"):
        return option[2:], 1
    return None


def _wrapper_option_changes_dir(wrapper: str, option: str) -> bool:
    name = option.split("=", 1)[0] if option.startswith("--") else option
    return name in _WRAPPER_CHDIR_OPTS.get(wrapper, set())


def _skip_wrapper_options(wrapper: str, tokens: list[str], i: int) -> tuple[list[str], int, bool]:
    """Skip a wrapper's options (and timeout's duration); returns tokens, index, chdir flag."""
    value_opts = _WRAPPER_VALUE_OPTS.get(wrapper, set())
    chdir = False
    while i < len(tokens) and (
        tokens[i].startswith("-") or (wrapper == "env" and _ASSIGNMENT.match(tokens[i]))
    ):
        option = tokens[i]
        split = _env_split_value(option, tokens[i + 1 :]) if wrapper == "env" else None
        if split is not None:
            value, used = split
            tokens = tokens[:i] + shlex.split(value) + tokens[i + used :]
            continue
        chdir = chdir or _wrapper_option_changes_dir(wrapper, option)
        chdir = chdir or option.startswith(_GIT_ENV_PREFIXES)
        i += 2 if option in value_opts else 1
    if wrapper == "timeout" and i < len(tokens):
        i += 1  # the duration
    return tokens, i, chdir


def _strip_prefix(tokens: list[str]) -> tuple[list[str], bool]:
    """Drop assignments, shell keywords and wrappers (env, sudo, timeout, ...).

    Returns the remaining command and whether its directory became unknown (a wrapper
    chdir option or a GIT_DIR / GIT_WORK_TREE assignment)."""
    i = 0
    unknown_dir = False
    while i < len(tokens):
        token = tokens[i]
        name = os.path.basename(token)
        if _ASSIGNMENT.match(token) or token in _KEYWORDS:
            unknown_dir = unknown_dir or token.startswith(_GIT_ENV_PREFIXES)
            i += 1
        elif name in _WRAPPERS:
            tokens, i, chdir = _skip_wrapper_options(name, tokens, i + 1)
            unknown_dir = unknown_dir or chdir
        else:
            break
    return tokens[i:], unknown_dir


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
    """(subcommand, args, directory it runs in) for a git segment, honouring -C.

    Raises _UnknownGitOption for a global option this guard does not recognise."""
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        token = tokens[index]
        name = token.split("=", 1)[0] if token.startswith("--") else token
        if token == "-C" and index + 1 < len(tokens):
            workdir = _resolve(workdir, tokens[index + 1])
            index += 2
        elif token in _GIT_FLAGS or token.startswith("--exec-path"):
            index += 1
        elif name in _GIT_VALUE_OPTS:
            workdir = None if name in _GIT_DIR_OPTS else workdir
            index += 1 if name != token else 2
        else:
            raise _UnknownGitOption(token)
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


def _has_long(args: list[str], name: str) -> bool:
    """True when `--name` or `--name=value` is among the args (no abbreviations)."""
    return any(a.split("=", 1)[0] == name for a in args if a.startswith("--"))


def _branch_name(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def _push_destination(spec: str, current: Callable[[], str]) -> str:
    source, colon, destination = spec.lstrip("+").partition(":")
    if colon:
        return destination
    return current() if source in ("HEAD", "@") else source


_MAIN_NAMES = ("main", "refs/heads/main", "heads/main")


def _destination_is_main(destination: str) -> bool:
    if "*" in destination:
        return any(fnmatch.fnmatchcase(c, destination) for c in _MAIN_NAMES)
    return destination in _MAIN_NAMES


def _check_push(args: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    if _has_long(args, "--all") or _has_long(args, "--mirror"):
        return REASON_PUSH_MAIN
    positionals = _positionals(args, _PUSH_WITH_VALUE)
    if positionals[:1] and positionals[0] in _MAIN_NAMES:
        return REASON_PUSH_MAIN
    refspecs = positionals[1:]
    if not refspecs:
        bare_on_main = not _has_long(args, "--tags") and lookups.branch(workdir) == "main"
        return REASON_PUSH_MAIN if bare_on_main else None
    if any(
        _destination_is_main(_push_destination(s, lambda: lookups.branch(workdir)))
        for s in refspecs
    ):
        return REASON_PUSH_MAIN
    deleting = _has_long(args, "--delete") or "d" in _short_flags(args)
    plain = [r.lstrip("+") for r in refspecs]
    doomed = plain if deleting else [r[1:] for r in plain if r.startswith(":") and len(r) > 1]
    return _first_unbacked(doomed, workdir, lookups)


def _first_unbacked(refs: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    for ref in refs:
        branch = _branch_name(ref)
        if not lookups.backed_up(workdir, branch):
            return _reason_backup(branch)
    return None


def _check_branch(args: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    shorts = _short_flags(args)
    deleting = _has_long(args, "--delete") or "d" in shorts or "D" in shorts
    forcing = _has_long(args, "--force") or "f" in shorts or "D" in shorts
    if not (deleting and forcing):
        return None
    return _first_unbacked(_positionals(args), workdir, lookups)


def _check_gh(tokens: list[str]) -> str | None:
    if "pr" in tokens and any(t.startswith("--admin") for t in tokens):
        if "merge" in tokens[tokens.index("pr") + 1 :]:
            return REASON_ADMIN
    return None


def _check_git(tokens: list[str], workdir: str | None, lookups: _Lookups) -> str | None:
    try:
        parsed = _git_subcommand(tokens, workdir)
    except _UnknownGitOption:
        return _fallback_reason(" ".join(tokens))
    if parsed is None:
        return None
    subcommand, args, where = parsed
    if subcommand == "push":
        return _check_push(args, where, lookups)
    if subcommand == "branch":
        return _check_branch(args, where, lookups)
    if subcommand == "worktree" and args[:1] == ["remove"]:
        if _has_long(args, "--force") or "f" in _short_flags(args[1:]):
            return REASON_WORKTREE_FORCE
    return None


# --- fallback when the command cannot be tokenised -----------------------------------

_SEG = r"[^;&|\n]*"
_FALLBACK_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"\bgh\b{_SEG}\bpr\b{_SEG}\bmerge\b{_SEG}--admin"), REASON_ADMIN),
    (
        re.compile(
            rf"\bgit\b{_SEG}\bpush\b{_SEG}(?<![\w./-])(?:\+|[\w./*-]*:)?(?:(?:refs/)?heads/)?main(?![\w./-])"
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
        return _scan(command, cwd or ".", lookups)
    except ValueError:
        return _fallback_reason(command)


def _next_workdir(
    program: str, tokens: list[str], segment: _Segment, workdir: str | None
) -> str | None:
    """The directory after this segment, for the commands that can change it."""
    if program == "cd":
        return None if segment.risky_cd else _cd_target(workdir, tokens[1:])
    if program in ("pushd", "popd"):
        return None
    if program == "export" and any(t.startswith(_GIT_ENV_PREFIXES) for t in tokens):
        return None
    return workdir


def _scan(command: str, cwd: str, lookups: _Lookups) -> str | None:
    workdir: str | None = cwd
    for segment in _segments(command):
        tokens, unknown_here = _strip_prefix(_strip_redirects(segment.tokens))
        if not tokens:
            workdir = None if unknown_here else workdir
            continue
        program = os.path.basename(tokens[0])
        here = None if unknown_here else workdir
        if program == "gh":
            reason = _check_gh(tokens)
        elif program == "git":
            reason = _check_git(tokens, here, lookups)
        else:
            reason = None
        if reason is not None:
            return reason
        workdir = _next_workdir(program, tokens, segment, workdir)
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
