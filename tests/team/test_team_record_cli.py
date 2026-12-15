"""Command-line tests: main(argv) runs in-process against a temporary record."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

TODAY = "2026-12-16"


@pytest.fixture
def run(cli, tmp_path, capsys):
    base = ["--root", str(tmp_path), "--today", TODAY]

    def call(*args: str) -> int:
        return cli.main([*base, *args])

    assert call("init") == 0
    capsys.readouterr()
    return call


def test_team_cli_new_task_then_set_state(rec, cli, tmp_path, capsys):
    base = ["--root", str(tmp_path), "--today", TODAY]
    assert cli.main([*base, "init"]) == 0
    assert (
        cli.main(
            [
                *base,
                "new-task",
                "--title",
                "Light-dark alert",
                "--state",
                "ready",
                "--claims",
                "src/growbridge/observer/",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip().endswith("T-0001")
    assert (tmp_path / "tasks" / "T-0001-light-dark-alert.md").exists()
    argv = [*base, "set-state", "T-0001", "building", "--note", "go", "--shift", "s"]
    assert cli.main(argv) == 0
    task = rec.load_tasks(tmp_path)[0]
    assert task.state == "building"
    assert "ready → building: go" in task.body
    assert "created as ready" in task.body


def test_team_cli_new_task_without_ascii_title_uses_id_only(rec, run, tmp_path):
    assert run("new-task", "--title", "光照警报") == 0
    assert (tmp_path / "tasks" / "T-0001.md").exists()


def test_team_cli_new_task_slug_is_capped(rec, run, tmp_path):
    assert run("new-task", "--title", "word " * 30) == 0
    name = next((tmp_path / "tasks").glob("T-0001-*.md")).name
    slug = name[len("T-0001-") : -len(".md")]
    assert 0 < len(slug) <= 40
    assert not slug.endswith("-")


def test_team_cli_set_state_illegal_move_exits_1(rec, run, capsys):
    run("new-task", "--title", "x")
    capsys.readouterr()
    assert run("set-state", "T-0001", "deployed", "--note", "n", "--shift", "s") == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "cannot move" in err


def test_team_cli_record_only_task_ends_done(rec, run, tmp_path):
    run("new-task", "--title", "Migrate", "--state", "building", "--claims", ".local/team")
    assert run("set-state", "T-0001", "done", "--note", "finished", "--shift", "s") == 0
    assert rec.load_tasks(tmp_path)[0].state == "done"
    assert run("new-task", "--title", "Already done", "--state", "done") == 0


def test_team_cli_unknown_task_exits_1(run, capsys):
    assert run("set-state", "T-0042", "ready", "--note", "n", "--shift", "s") == 1
    assert "T-0042" in capsys.readouterr().err
    assert run("check-claims", "T-0042") == 1


def test_team_cli_usage_error_exits_2(cli, tmp_path):
    with pytest.raises(SystemExit) as info:
        cli.main(["--root", str(tmp_path), "new-task"])
    assert info.value.code == 2


def test_team_cli_update_changes_only_given_fields(rec, run, tmp_path):
    run("new-task", "--title", "x", "--claims", "a/", "--area", "obs")
    argv = ["update", "T-0001", "--branch", "feat/x", "--pr", "7", "--note", "pushed"]
    assert run(*argv, "--shift", "s") == 0
    task = rec.load_tasks(tmp_path)[0]
    assert (task.branch, task.pr, task.claims, task.area) == ("feat/x", 7, ("a/",), ("obs",))
    assert task.updated == TODAY
    assert "[s] updated: pushed" in task.body
    assert run("update", "T-0001", "--decisions", "D-0001", "--depends-on", "T-0002") == 0
    task = rec.load_tasks(tmp_path)[0]
    assert (task.decisions, task.depends_on) == (("D-0001",), ("T-0002",))


@pytest.mark.parametrize("claim", ["./", ".", ""])
def test_team_cli_new_task_refuses_claim_naming_no_path(run, tmp_path, capsys, claim):
    capsys.readouterr()
    assert run("new-task", "--title", "x", "--claims", "src/x", "--claims", claim) == 1
    assert not list((tmp_path / "tasks").glob("*.md"))
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "names no path" in err


def test_team_cli_update_refuses_claim_naming_no_path(run, tmp_path, capsys):
    run("new-task", "--title", "x", "--claims", "src/x")
    path = tmp_path / "tasks" / "T-0001-x.md"
    before = path.read_text(encoding="utf-8")
    capsys.readouterr()
    assert run("update", "T-0001", "--claims", "src/x", "--claims", "./", "--shift", "s") == 1
    assert path.read_text(encoding="utf-8") == before
    assert "names no path" in capsys.readouterr().err


def test_team_cli_check_claims_conflict_exits_1(run, capsys):
    run("new-task", "--title", "a", "--state", "building", "--claims", "src/x/")
    run("new-task", "--title", "b", "--state", "building", "--claims", "src/x/y.py")
    capsys.readouterr()
    assert run("check-claims", "T-0002") == 1
    assert "T-0001" in capsys.readouterr().out
    run("new-task", "--title", "c", "--state", "building", "--claims", "docs/")
    assert run("check-claims", "T-0003") == 0


def test_team_cli_validate_exit_codes(rec, run, tmp_path, capsys):
    run("new-task", "--title", "a")
    assert run("validate") == 0
    (tmp_path / "tasks" / "T-0009-bad.md").write_text("no frontmatter", encoding="utf-8")
    capsys.readouterr()
    assert run("validate") == 1
    assert "T-0009-bad.md" in capsys.readouterr().out


def test_team_cli_lock_held_exits_3(run, capsys):
    assert run("lock", "acquire", "--session", "a") == 0
    assert run("lock", "acquire", "--session", "b") == 3
    assert capsys.readouterr().err.strip()
    assert run("lock", "release", "--session", "b") == 1
    assert run("lock", "release", "--session", "a") == 0
    assert run("lock", "acquire", "--session", "b", "--max-hours", "1") == 0


def test_team_cli_new_decision_supersedes_marks_old(rec, run, tmp_path, capsys):
    assert run("new-decision", "--title", "Use TOML", "--source", "owner", "--area", "team") == 0
    assert (
        run("new-decision", "--title", "Use YAML", "--source", "owner", "--supersedes", "D-0001")
        == 0
    )
    assert capsys.readouterr().out.strip().endswith("D-0002")
    old, new = rec.load_decisions(tmp_path)
    assert old.superseded_by == "D-0002" and new.supersedes == "D-0001"
    assert (old.title, old.area, old.source, old.date) == ("Use TOML", ("team",), "owner", TODAY)
    assert run("validate") == 0


def test_team_cli_new_decision_body_has_the_four_sections(rec, run, tmp_path):
    assert run("new-decision", "--title", "Use TOML", "--source", "owner") == 0
    body = rec.load_decisions(tmp_path)[0].body
    headings = [line for line in body.splitlines() if line.startswith("## ")]
    assert headings == ["## 背景", "## 决定", "## 理由", "## 错了的代价"]


def test_team_cli_new_decision_unknown_supersedes_writes_nothing(run, tmp_path):
    assert run("new-decision", "--title", "x", "--source", "o", "--supersedes", "D-0099") == 1
    assert not list((tmp_path / "decisions").glob("*.md"))


def test_team_cli_decisions_for_and_board(rec, run, tmp_path, capsys):
    run("new-decision", "--title", "Use TOML", "--source", "owner", "--area", "team")
    run("new-task", "--title", "x", "--area", "team")
    capsys.readouterr()
    assert run("decisions-for", "T-0001") == 0
    assert capsys.readouterr().out.strip() == "D-0001 Use TOML"
    assert run("board") == 0
    assert "T-0001" in (tmp_path / "board.md").read_text(encoding="utf-8")


def test_team_cli_wish_appends_to_inbox(run, tmp_path):
    assert run("wish", "water the birch") == 0
    assert "「water the birch」" in (tmp_path / "inbox.md").read_text(encoding="utf-8")


def test_team_cli_inventory_prints_json(rec, run, capsys, monkeypatch):
    def fake(args, cwd):
        if args[:2] == ["gh", "pr"]:
            return "[]"
        if args[:2] == ["git", "for-each-ref"]:
            return "main\nfeat/x\n"
        if args[:2] == ["git", "rev-list"]:
            return "2\n"
        return "worktree /repo\n"

    monkeypatch.setattr(rec, "run_command", fake)
    assert run("inventory", "--repo", "/repo") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["unnamed_branches"][0]["name"] == "feat/x"
    assert data["unnamed_worktrees"] == [] and data["merged_prs"] == []


def test_team_cli_inventory_default_repo_is_two_levels_above_root(rec, cli, tmp_path, monkeypatch):
    seen = []

    def fake(args, cwd):
        seen.append(cwd)
        return "[]" if args[0] == "gh" else ""

    monkeypatch.setattr(rec, "run_command", fake)
    root = tmp_path / "main" / ".local" / "team"
    rec.init_record(root)
    assert cli.main(["--root", str(root), "inventory"]) == 0
    assert set(seen) == {tmp_path / "main"}


def test_team_cli_documented_entry_point_runs_as_subprocess(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "team_record.py"
    argv = [sys.executable, str(script), "--root", str(tmp_path), "--today", "2026-12-15", "init"]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "tasks").is_dir()


def test_team_record_on_old_python_prints_one_line_and_exits_1():
    # tomllib is blocked, so the message proves the version check runs before that import
    script = Path(__file__).resolve().parents[2] / "scripts" / "team_record.py"
    code = (
        "import runpy, sys\n"
        "sys.modules['tomllib'] = None\n"
        "sys.version_info = (3, 10, 12, 'final', 0)\n"
        f"runpy.run_path({str(script)!r}, run_name='__main__')\n"
    )
    argv = [sys.executable, "-I", "-c", code]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert done.stderr == (
        "team_record needs Python 3.11 or newer; run it with the project's .venv python\n"
    )


@pytest.fixture
def stuck_id(rec, monkeypatch):
    """Make next_id hand out an id that is already taken, as a concurrent creator would."""
    monkeypatch.setattr(rec, "next_id", lambda existing, prefix: f"{prefix}-0001")


def test_team_cli_new_task_never_overwrites_same_path(run, stuck_id, tmp_path, capsys):
    path = tmp_path / "tasks" / "T-0001-same-title.md"
    path.write_text("original", encoding="utf-8")
    capsys.readouterr()
    assert run("new-task", "--title", "Same title") == 1
    assert path.read_text(encoding="utf-8") == "original"
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "T-0001" in err


def test_team_cli_new_task_same_id_other_slug_leaves_only_original(run, stuck_id, tmp_path):
    path = tmp_path / "tasks" / "T-0001-old-title.md"
    path.write_text("original", encoding="utf-8")
    assert run("new-task", "--title", "New title") == 1
    assert list((tmp_path / "tasks").iterdir()) == [path]
    assert path.read_text(encoding="utf-8") == "original"


def test_team_cli_new_task_same_id_without_slug_leaves_only_original(run, stuck_id, tmp_path):
    path = tmp_path / "tasks" / "T-0001.md"
    path.write_text("original", encoding="utf-8")
    assert run("new-task", "--title", "New title") == 1
    assert list((tmp_path / "tasks").iterdir()) == [path]


def test_team_cli_new_decision_never_overwrites(rec, run, stuck_id, tmp_path, capsys):
    same = tmp_path / "decisions" / "D-0001-use-toml.md"
    same.write_text("original", encoding="utf-8")
    capsys.readouterr()
    assert run("new-decision", "--title", "Use TOML", "--source", "o") == 1
    assert same.read_text(encoding="utf-8") == "original"
    assert capsys.readouterr().err.count("\n") == 1
    assert run("new-decision", "--title", "Other", "--source", "o") == 1
    assert list((tmp_path / "decisions").iterdir()) == [same]
