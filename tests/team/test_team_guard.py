"""Tests for the PreToolUse guard hook (scripts/team_guard.py)."""

import io
import json
import subprocess

import pytest


def _reason(guard, command, *, branch="feat/x", backup_exists=False):
    return guard.blocked_reason(
        command,
        current_branch=lambda: branch,
        ref_exists=lambda ref: backup_exists,
    )


@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("cd x && git push origin main", True),
        ("git push -u origin HEAD:refs/heads/main", True),
        ("gh pr merge 61 --merge --admin", True),
        ("git push origin feat/main-menu", False),
        ('git commit -m "push to main later"', False),
        ("gh pr merge 61 --merge --delete-branch", False),
        ("git worktree remove --force .claude/worktrees/x", True),
        ("git worktree remove .claude/worktrees/x", False),
    ],
)
def test_team_guard_cases(guard, command, blocked):
    assert (_reason(guard, command) is not None) is blocked


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git diff main...HEAD",
        "git push -u origin feat/x",
        "git push origin feat/main-menu",
        "git push origin HEAD:feat/x",
        "git push --tags",
        "gh pr merge 12 --merge --delete-branch",
        "gh pr merge 12 --squash",
        "gh pr view 12",
        "git branch -d merged-branch",
        "git branch feat/new",
        "git worktree remove .claude/worktrees/x",
        "git worktree add .claude/worktrees/x -b feat/x",
        "git checkout main",
        "git commit -m 'merge --admin docs && push to main'",
        "pytest tests/team -q",
        "ls -la | grep main",
        "",
        "   ",
    ],
)
def test_team_guard_ordinary_commands_pass(guard, command):
    assert _reason(guard, command, backup_exists=False) is None


def test_team_guard_quoted_admin_in_echo_is_not_blocked(guard):
    # Decision: only real arguments of `gh pr merge` count; text inside quotes does not.
    assert _reason(guard, 'echo "gh pr merge 1 --admin"') is None


@pytest.mark.parametrize(
    "command",
    [
        "git status && git push origin main",
        "git status; git push origin main",
        "false || git push origin main",
        "echo hi | git push origin main",
        "git status\ngit push origin main",
        "git fetch&&git push origin main",
        "git status && gh pr merge 5 --admin",
        "git status && git worktree remove -f x",
    ],
)
def test_team_guard_checks_every_chained_segment(guard, command):
    assert _reason(guard, command) is not None


def test_team_guard_chained_safe_commands_pass(guard):
    assert _reason(guard, "git status && git push -u origin feat/x; pytest | tail") is None


@pytest.mark.parametrize(
    "command",
    [
        "git push origin main",
        "git push origin +main",
        "git push origin HEAD:main",
        "git push origin feat/x:refs/heads/main",
        "git -C other push origin main",
        "git push --force-with-lease origin main",
    ],
)
def test_team_guard_blocks_push_to_main_forms(guard, command):
    assert _reason(guard, command) == "团队不直接推送到 main；改动走 PR。"


def test_team_guard_bare_push_on_main_is_blocked(guard):
    assert _reason(guard, "git push", branch="main")
    assert _reason(guard, "git push origin", branch="main")
    assert _reason(guard, "git push --tags", branch="main") is None
    assert _reason(guard, "git push", branch="feat/x") is None


def test_team_guard_bare_push_with_failing_branch_lookup_passes(guard):
    assert _reason(guard, "git push", branch="") is None


def test_team_guard_branch_delete_needs_backup(guard):
    cmd = "git branch -D feat/light-dark-alert"
    assert guard.blocked_reason(cmd, current_branch=lambda: "main", ref_exists=lambda r: False)
    assert (
        guard.blocked_reason(cmd, current_branch=lambda: "main", ref_exists=lambda r: True) is None
    )


def test_team_guard_branch_delete_reason_names_branch(guard):
    reason = _reason(guard, "git branch -D feat/x")
    assert reason == "删分支前先存备份：git update-ref refs/backup/team/feat/x feat/x"


@pytest.mark.parametrize(
    "command",
    [
        "git branch -D feat/x",
        "git branch --delete --force feat/x",
        "git branch -d -f feat/x",
        "git branch -df feat/x",
        "git branch -fd feat/x",
        "git push origin --delete feat/x",
        "git push origin -d feat/x",
        "git push origin :feat/x",
        "git push origin :refs/heads/feat/x",
    ],
)
def test_team_guard_every_delete_form_checks_the_backup_ref(guard, command):
    seen = []

    def ref_exists(ref):
        seen.append(ref)
        return False

    reason = guard.blocked_reason(command, current_branch=lambda: "feat/y", ref_exists=ref_exists)
    assert reason is not None
    assert seen == ["refs/backup/team/feat/x"]


def test_team_guard_plain_safe_delete_passes_without_backup(guard):
    assert _reason(guard, "git branch -d merged-branch") is None
    assert _reason(guard, "git branch --delete merged-branch") is None


def test_team_guard_malformed_quoting_is_allowed(guard):
    assert _reason(guard, 'git push origin main "unterminated') is None


def test_team_guard_main_exit_codes(guard, capsys):
    payload = {"tool_name": "Bash", "tool_input": {"command": "gh pr merge 1 --admin"}, "cwd": "."}
    assert guard.main(io.StringIO(json.dumps(payload))) == 2
    assert "管理员" in capsys.readouterr().err
    assert guard.main(io.StringIO(json.dumps({"tool_name": "Read", "tool_input": {}}))) == 0
    assert guard.main(io.StringIO("not json")) == 0


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "[]",
        "null",
        '{"tool_name": "Bash"}',
        '{"tool_name": "Bash", "tool_input": null}',
        '{"tool_name": "Bash", "tool_input": {"command": 5}}',
        '{"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": 7}',
    ],
)
def test_team_guard_main_fails_open_on_malformed_input(guard, raw, capsys):
    assert guard.main(io.StringIO(raw)) == 0
    assert capsys.readouterr().err == ""


def test_team_guard_main_fails_open_on_internal_error(guard, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("bug in the guard")

    monkeypatch.setattr(guard, "blocked_reason", boom)
    payload = {"tool_name": "Bash", "tool_input": {"command": "git push origin main"}}
    assert guard.main(io.StringIO(json.dumps(payload))) == 0


def test_team_guard_main_blocks_with_reason_on_stderr(guard, capsys):
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git push origin main"},
        "cwd": ".",
    }
    assert guard.main(io.StringIO(json.dumps(payload))) == 2
    assert capsys.readouterr().err.strip() == "团队不直接推送到 main；改动走 PR。"


def test_team_guard_real_git_lookups_in_a_scratch_repo(guard, tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i")
    git("update-ref", "refs/backup/team/feat/x", "HEAD")
    assert guard.git_current_branch(str(tmp_path)) == "main"
    assert guard.git_ref_exists(str(tmp_path), "refs/backup/team/feat/x") is True
    assert guard.git_ref_exists(str(tmp_path), "refs/backup/team/feat/y") is False
    # Not a repository: lookups must not claim a positive match.
    missing = str(tmp_path / "nothing")
    assert guard.git_current_branch(missing) == ""
    assert guard.git_ref_exists(missing, "refs/x") is True
