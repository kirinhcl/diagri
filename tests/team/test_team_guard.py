"""Tests for the PreToolUse guard hook (scripts/team_guard.py)."""

import io
import json
import subprocess

import pytest

REASON_ADMIN = "团队不用管理员绕过合并；等 CI 全绿后用普通合并。"
REASON_PUSH_MAIN = "团队不直接推送到 main；改动走 PR。"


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


@pytest.mark.parametrize(
    "command",
    [
        'git push origin main "unterminated',
        "gh pr merge 3 --admin 'oops",
        'git branch -D feat/x "oops',
        'git worktree remove -f x "oops',
        'git push origin --delete feat/x "oops',
        'git push --all "oops',
    ],
)
def test_team_guard_unparsable_command_is_blocked_on_a_raw_pattern_match(guard, command):
    assert _reason(guard, command) is not None


@pytest.mark.parametrize(
    "command",
    [
        'echo "unterminated',
        'git commit -m "oops',
        'git push origin feat/main-menu "oops',
        'git branch -d merged "oops',
    ],
)
def test_team_guard_unparsable_harmless_command_passes(guard, command):
    assert _reason(guard, command, backup_exists=False) is None


# A. Redirections are not arguments.
@pytest.mark.parametrize(
    "command",
    [
        "git branch -D x 2>&1",
        "git push origin --delete x 2>&1",
        "git branch -D x > /dev/null",
        "git branch -D x &> /tmp/out",
        "git branch -D x >&2",
        "git branch -D x 2>/dev/null | tail",
    ],
)
def test_team_guard_redirects_are_not_branch_names(guard, command):
    asked = []

    def ref_exists(ref):
        asked.append(ref)
        return ref == "refs/backup/team/x"

    reason = guard.blocked_reason(command, current_branch=lambda: "feat/y", ref_exists=ref_exists)
    assert reason is None
    assert asked == ["refs/backup/team/x"]


def test_team_guard_redirect_without_backup_still_names_the_branch(guard):
    assert _reason(guard, "git branch -D x 2>&1").endswith("refs/backup/team/x x")


# B. Prefixes and wrappers.
@pytest.mark.parametrize(
    "command",
    [
        "FOO=1 git push origin main",
        "FOO=1 BAR=2 git push origin main",
        "env git push origin main",
        "env -i git push origin main",
        "env FOO=1 git push origin main",
        "env -u HOME git push origin main",
        "command git push origin main",
        "exec git push origin main",
        "time git push origin main",
        "nohup git push origin main",
        "/usr/bin/git push origin main",
        "sudo git push origin main",
        "sudo -u root git push origin main",
        "sudo env FOO=1 /usr/bin/git push origin main",
        "FOO=1 gh pr merge 1 --admin",
        "env /opt/homebrew/bin/gh pr merge 1 --admin",
        "if true; then git push origin main; fi",
        "FOO=1 git worktree remove --force x",
        "env git branch -D x",
    ],
)
def test_team_guard_wrapped_commands_are_inspected(guard, command):
    assert _reason(guard, command) is not None


@pytest.mark.parametrize(
    "command",
    ["FOO=1 git status", "env git push -u origin feat/x", "sudo ls", "time pytest"],
)
def test_team_guard_wrapped_safe_commands_pass(guard, command):
    assert _reason(guard, command) is None


# C. Multi-line commands and continuations.
def test_team_guard_quoted_multiline_message_passes(guard):
    assert _reason(guard, 'git commit -m "a\ngit push origin main\n"') is None
    assert _reason(guard, "git commit -m 'x\ngh pr merge 1 --admin'") is None


def test_team_guard_backslash_continuation_is_joined(guard):
    assert _reason(guard, "git push origin \\\n  main") is not None
    assert _reason(guard, "git push \\\n  -u origin feat/x") is None


def test_team_guard_unquoted_newline_separates_commands(guard):
    assert _reason(guard, "git status\n\ngit push origin main\n") is not None


# D. Push-to-main gaps.
@pytest.mark.parametrize(
    "command",
    [
        "git push --all",
        "git push --all origin",
        "git push --mirror",
        "git push origin HEAD:main",
        "git push origin +main",
        "git push origin +HEAD:refs/heads/main",
        "git push origin refs/heads/main",
        "git push origin 'refs/heads/*:refs/heads/*'",
        "git push origin '*:*'",
        "git push origin 'refs/heads/*:refs/heads/ma*'",
    ],
)
def test_team_guard_push_to_main_gaps_are_blocked(guard, command):
    assert _reason(guard, command, branch="feat/x") == REASON_PUSH_MAIN


@pytest.mark.parametrize("source", ["HEAD", "@", "+HEAD"])
def test_team_guard_head_source_on_main_is_blocked(guard, source):
    assert _reason(guard, f"git push origin {source}", branch="main") == REASON_PUSH_MAIN


@pytest.mark.parametrize(
    "command",
    [
        "git push -u origin feat/x",
        "git push origin HEAD",
        "git push origin @",
        "git push origin HEAD:feat/x",
        "git push origin 'refs/heads/feat/*:refs/heads/feat/*'",
    ],
)
def test_team_guard_feature_pushes_still_pass(guard, command):
    assert _reason(guard, command, branch="feat/x") is None


# E. gh global flags.
@pytest.mark.parametrize(
    "command",
    [
        "gh -R owner/repo pr merge 1 --admin",
        "gh --repo owner/repo pr merge 1 --merge --admin",
        "gh pr merge --admin 1",
    ],
)
def test_team_guard_gh_admin_merge_with_global_flags_is_blocked(guard, command):
    assert _reason(guard, command) == REASON_ADMIN


def test_team_guard_gh_other_commands_with_admin_pass(guard):
    assert _reason(guard, "gh -R owner/repo pr view 1") is None
    assert _reason(guard, "gh api repos/o/r --admin") is None


# F. Lookups run where the command runs.
def _recorder(*, ref_answer=True, branch="feat/x"):
    asked = {"refs": [], "branches": []}

    def ref_in(directory, ref):
        asked["refs"].append((directory, ref))
        if isinstance(ref_answer, Exception):
            raise ref_answer
        return ref_answer

    def branch_in(directory):
        asked["branches"].append(directory)
        return branch

    return asked, {"branch_in": branch_in, "ref_in": ref_in}


def _run(guard, command, cwd="/repo", **kwargs):
    asked, lookups = _recorder(**kwargs)
    reason = guard.blocked_reason(
        command,
        current_branch=lambda: pytest.fail("directory-aware lookup expected"),
        ref_exists=lambda ref: pytest.fail("directory-aware lookup expected"),
        cwd=cwd,
        **lookups,
    )
    return reason, asked


def test_team_guard_delete_looks_up_the_payload_cwd(guard):
    reason, asked = _run(guard, "git branch -D x", cwd="/repo")
    assert reason is None
    assert asked["refs"] == [("/repo", "refs/backup/team/x")]


def test_team_guard_cd_changes_the_lookup_directory(guard):
    _, asked = _run(guard, "cd other && git branch -D x", cwd="/repo")
    assert asked["refs"] == [("/repo/other", "refs/backup/team/x")]
    _, asked = _run(guard, "cd /abs/place; cd sub; git branch -D x")
    assert asked["refs"] == [("/abs/place/sub", "refs/backup/team/x")]


def test_team_guard_git_dash_c_changes_the_lookup_directory(guard):
    _, asked = _run(guard, "git -C ../o branch -D x", cwd="/repo/sub")
    assert asked["refs"] == [("/repo/sub/../o", "refs/backup/team/x")]
    _, asked = _run(guard, "git -C /abs push origin --delete x")
    assert asked["refs"] == [("/abs", "refs/backup/team/x")]


def test_team_guard_cd_is_literal_and_ordered(guard):
    _, asked = _run(guard, "git branch -D a && cd other && git branch -D b", cwd="/repo")
    assert [d for d, _ in asked["refs"]] == ["/repo", "/repo/other"]


def test_team_guard_branch_lookup_follows_the_directory(guard):
    reason, asked = _run(guard, "cd other && git push", cwd="/repo", branch="main")
    assert reason == REASON_PUSH_MAIN
    assert asked["branches"] == ["/repo/other"]


@pytest.mark.parametrize(
    "command",
    [
        "cd $WT && git branch -D x",
        "cd `pwd`/x && git branch -D x",
        "cd $(mktemp -d) && git branch -D x",
        "cd - && git branch -D x",
        "git -C $OTHER branch -D x",
        "cd $A; cd rel; git branch -D x",
    ],
)
def test_team_guard_unknown_directory_blocks_deletion_without_lookup(guard, command):
    reason, asked = _run(guard, command)
    assert reason == _reason(guard, "git branch -D x")
    assert asked["refs"] == []


def test_team_guard_unknown_directory_does_not_block_other_commands(guard):
    reason, asked = _run(guard, "cd $WT && git push -u origin feat/x && git status")
    assert reason is None
    assert asked["refs"] == []


def test_team_guard_known_directory_resumes_after_unknown_one(guard):
    reason, asked = _run(guard, "cd $A; cd /abs; git branch -D x")
    assert reason is None
    assert asked["refs"] == [("/abs", "refs/backup/team/x")]


@pytest.mark.parametrize("answer", [False, None, RuntimeError("git exploded")])
def test_team_guard_deletion_needs_a_positive_backup_answer(guard, answer):
    reason, _ = _run(guard, "git branch -D x", ref_answer=answer)
    assert reason is not None
    assert reason.endswith("refs/backup/team/x x")


def test_team_guard_failing_branch_lookup_does_not_block_a_bare_push(guard):
    asked, lookups = _recorder()

    def broken(directory):
        raise RuntimeError("no git")

    reason = guard.blocked_reason(
        "git push",
        current_branch=lambda: "",
        ref_exists=lambda ref: True,
        cwd="/repo",
        branch_in=broken,
        ref_in=lookups["ref_in"],
    )
    assert reason is None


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
    # Not a repository: the lookups report "unknown", never a positive answer.
    missing = str(tmp_path / "nothing")
    assert guard.git_current_branch(missing) == ""
    assert guard.git_ref_exists(missing, "refs/x") is None
