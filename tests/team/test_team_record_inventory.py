"""Inventory of branches, worktrees and PRs that no task names (scripts/team_record.py)."""

import json
import sys

import pytest

BRANCH_CMD = ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"]
WORKTREE_CMD = ["git", "worktree", "list", "--porcelain"]
PR_CMD = [
    "gh",
    "pr",
    "list",
    "--state",
    "all",
    "--limit",
    "1000",
    "--json",
    "number,headRefName,state",
]
AHEAD_PREFIX = "origin/main.."


def make_runner(branches, ahead, worktrees, prs):
    """A fake runner answering the four inventory commands; unknown commands fail loudly."""
    calls = []

    def run(args, cwd):
        calls.append((list(args), cwd))
        if args == BRANCH_CMD:
            return "".join(f"{name}\n" for name in branches)
        if args[:3] == ["git", "rev-list", "--count"] and len(args) == 4:
            assert args[3].startswith(AHEAD_PREFIX)
            return f"{ahead[args[3][len(AHEAD_PREFIX) :]]}\n"
        if args == WORKTREE_CMD:
            return "".join(
                f"worktree {path}\nHEAD abc\nbranch refs/heads/x\n\n" for path in worktrees
            )
        if args == PR_CMD:
            return json.dumps(
                [{"number": n, "headRefName": head, "state": state} for n, head, state in prs]
            )
        raise AssertionError(f"unexpected command {args}")

    run.calls = calls
    return run


def test_team_orphan_branch_worktree_and_open_pr_are_listed(rec, tmp_path):
    main_checkout = tmp_path / "main"
    wt_a = tmp_path / "wt-a"
    run = make_runner(
        ["main", "feat/light-dark-alert"],
        {"feat/light-dark-alert": 3},
        [main_checkout, wt_a],
        [(37, "fix/demo-recorder", "OPEN")],
    )

    inv = rec.take_inventory(tmp_path, [], run)

    assert rec.BranchInfo("feat/light-dark-alert", 3, 0, "") in inv.unnamed_branches
    assert str(wt_a) in inv.unnamed_worktrees
    assert str(main_checkout) not in inv.unnamed_worktrees
    assert inv.unnamed_prs == (37,)
    assert inv.merged_prs == ()
    assert ["git", "rev-list", "--count", "origin/main..main"] not in [a for a, _ in run.calls]


def test_team_branch_with_merged_pr_reports_merged_state(rec, tmp_path):
    run = make_runner(
        ["main", "feat/manual-device-panel"],
        {"feat/manual-device-panel": 2},
        [tmp_path / "main"],
        [(43, "feat/manual-device-panel", "MERGED")],
    )

    inv = rec.take_inventory(tmp_path, [], run)

    assert rec.BranchInfo("feat/manual-device-panel", 2, 43, "MERGED") in inv.unnamed_branches
    assert inv.unnamed_prs == ()


def test_team_branch_with_several_prs_takes_the_highest_number(rec, tmp_path):
    run = make_runner(
        ["main", "feat/x"],
        {"feat/x": 1},
        [tmp_path / "main"],
        [(10, "feat/x", "CLOSED"), (12, "feat/x", "OPEN"), (11, "feat/x", "CLOSED")],
    )

    inv = rec.take_inventory(tmp_path, [], run)

    assert inv.unnamed_branches == (rec.BranchInfo("feat/x", 1, 12, "OPEN"),)


def test_team_branch_with_no_new_commits_is_not_listed(rec, tmp_path):
    run = make_runner(["main", "feat/done"], {"feat/done": 0}, [tmp_path / "main"], [])

    inv = rec.take_inventory(tmp_path, [], run)

    assert inv.unnamed_branches == ()


def test_team_named_items_are_not_listed(rec, make_task, tmp_path):
    wt_a = tmp_path / "wt-a"
    run = make_runner(
        ["main", "feat/light-dark-alert"],
        {"feat/light-dark-alert": 3},
        [tmp_path / "main", wt_a],
        [(37, "feat/light-dark-alert", "OPEN")],
    )
    task = make_task(
        tmp_path, branch="feat/light-dark-alert", worktree=str(wt_a), pr=37, state="building"
    )

    inv = rec.take_inventory(tmp_path, [task], run)

    assert inv.unnamed_branches == ()
    assert inv.unnamed_worktrees == ()
    assert inv.unnamed_prs == ()


def test_team_worktree_name_is_matched_after_resolving_the_path(rec, make_task, tmp_path):
    wt_a = tmp_path / "wt-a"
    wt_a.mkdir()
    run = make_runner(["main"], {}, [tmp_path / "main", wt_a], [])
    task = make_task(tmp_path, worktree=str(tmp_path / "other" / ".." / "wt-a"))

    inv = rec.take_inventory(tmp_path, [task], run)

    assert inv.unnamed_worktrees == ()


def test_team_in_review_task_whose_pr_merged_is_reported(rec, make_task, tmp_path):
    run = make_runner(["main"], {}, [tmp_path / "main"], [(59, "feat/y", "MERGED")])
    in_review = make_task(tmp_path, id="T-0001", state="in-review", pr=59)
    building = make_task(tmp_path, id="T-0002", state="building", pr=59)

    assert rec.take_inventory(tmp_path, [in_review], run).merged_prs == (59,)
    assert rec.take_inventory(tmp_path, [building], run).merged_prs == ()


def test_team_runner_failure_raises_record_error(rec, tmp_path):
    def failing(args, cwd):
        raise rec.RecordError("gh: not logged in")

    with pytest.raises(rec.RecordError, match="not logged in"):
        rec.take_inventory(tmp_path, [], failing)


def test_team_run_command_returns_stdout(rec, tmp_path):
    assert rec.run_command([sys.executable, "-c", "print('hi')"], tmp_path).strip() == "hi"


def test_team_run_command_failure_names_command_and_stderr(rec, tmp_path):
    script = "import sys; sys.stderr.write('boom'); sys.exit(3)"

    with pytest.raises(rec.RecordError) as excinfo:
        rec.run_command([sys.executable, "-c", script], tmp_path)

    assert "boom" in str(excinfo.value)
    assert "-c" in str(excinfo.value)


def test_team_run_command_missing_program_raises_record_error(rec, tmp_path):
    with pytest.raises(rec.RecordError, match="no-such-program-xyz"):
        rec.run_command(["no-such-program-xyz"], tmp_path)


def test_team_bad_gh_json_raises_record_error(rec, tmp_path):
    def run(args, cwd):
        return "not json" if args[0] == "gh" else ""

    with pytest.raises(rec.RecordError, match="gh"):
        rec.take_inventory(tmp_path, [], run)
