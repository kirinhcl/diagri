"""Command-line tests: main(argv) runs in-process against a temporary record."""

import ast
import json
import os
import shutil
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


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
OLD_PYTHON_MESSAGE = (
    "team_record needs Python 3.11 or newer; run it with the project's .venv python\n"
)
MARKER = "TEAM_RECORD_REEXEC"
OLD = (3, 9, 6, "final", 0)
SYSTEM_PYTHON = "/usr/bin/python3"


def _executable(path: Path, text: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _copy_scripts(repo: Path) -> Path:
    (repo / "scripts").mkdir(parents=True)
    for name in ("team_record.py", "team_record_cli.py"):
        shutil.copy(SCRIPTS / name, repo / "scripts" / name)
    return repo / "scripts" / "team_record.py"


def _fake_venv_python(repo: Path) -> Path:
    """A stand-in interpreter that shows how it was started, echoes stdin and exits 7."""
    text = (
        '#!/bin/sh\nprintf "%s\\n" "marker=$TEAM_RECORD_REEXEC" "cwd=$(pwd -P)" "$@"\ncat\nexit 7\n'
    )
    return _executable(repo / ".venv" / "bin" / "python", text)


def _clean_env() -> dict:
    return {key: value for key, value in os.environ.items() if key not in (MARKER, "GIT_DIR")}


def _run_as_old_python(
    script: Path, *args: str, cwd: Path, env: dict, stdin: str = "", run_name: str = "__main__"
):
    # tomllib is blocked, so reaching the message or the re-run proves both come before it
    code = (
        "import runpy, sys\n"
        "sys.modules['tomllib'] = None\n"
        "sys.version_info = (3, 10, 12, 'final', 0)\n"
        f"runpy.run_path({str(script)!r}, run_name={run_name!r})\n"
    )
    argv = [sys.executable, "-I", "-c", code, *args]
    return subprocess.run(
        argv,
        cwd=cwd,
        env={**_clean_env(), **env},
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_team_record_old_python_picks_first_usable_venv(rec, tmp_path):
    venv = _executable(tmp_path / "main" / ".venv" / "bin" / "python")
    missing = tmp_path / "gone" / ".venv" / "bin" / "python"
    candidates = [str(missing), str(venv)]
    assert rec.python_to_reexec(OLD, {}, sys.executable, candidates) == str(venv)


def test_team_record_old_python_without_venv_gets_none(rec, tmp_path):
    missing = tmp_path / ".venv" / "bin" / "python"
    plain = tmp_path / "plain" / "python"
    plain.parent.mkdir()
    plain.write_text("not executable", encoding="utf-8")
    assert rec.python_to_reexec(OLD, {}, sys.executable, [str(missing), str(plain)]) is None


def test_team_record_old_python_already_rerun_gets_none(rec, tmp_path):
    venv = _executable(tmp_path / ".venv" / "bin" / "python")
    assert rec.python_to_reexec(OLD, {MARKER: "1"}, sys.executable, [str(venv)]) is None


def test_team_record_old_python_skips_the_running_interpreter(rec, tmp_path):
    same = tmp_path / "same" / "python"
    same.parent.mkdir()
    same.symlink_to(sys.executable)
    assert rec.python_to_reexec(OLD, {}, sys.executable, [str(same)]) is None
    venv = _executable(tmp_path / ".venv" / "bin" / "python")
    assert rec.python_to_reexec(OLD, {}, sys.executable, [str(same), str(venv)]) == str(venv)


def test_team_record_new_python_is_never_rerun(rec, tmp_path):
    venv = _executable(tmp_path / ".venv" / "bin" / "python")
    assert rec.python_to_reexec((3, 11, 0, "final", 0), {}, sys.executable, [str(venv)]) is None


def test_team_record_on_old_python_reruns_with_main_checkout_venv(tmp_path):
    # GIT_DIR stands in for a worktree: git names another checkout than the script's own
    subprocess.run(["git", "init", "-q", str(tmp_path / "main")], check=True)
    _fake_venv_python(tmp_path / "main")
    script = _copy_scripts(tmp_path / "worktree")
    # the worktree's own venv comes second: picking it first would print "decoy" and exit 9
    decoy = "#!/bin/sh\necho decoy\nexit 9\n"
    _executable(tmp_path / "worktree" / ".venv" / "bin" / "python", decoy)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env = {"GIT_DIR": str(tmp_path / "main" / ".git")}
    done = _run_as_old_python(script, "init", "two words", cwd=cwd, env=env, stdin="from stdin")
    assert done.returncode == 7, done.stderr
    expected = ["marker=1", f"cwd={cwd.resolve()}", str(script), "init", "two words"]
    assert done.stdout.splitlines() == [*expected, "from stdin"]


def test_team_record_on_old_python_without_git_uses_its_own_repo_venv(tmp_path):
    _fake_venv_python(tmp_path / "repo")
    script = _copy_scripts(tmp_path / "repo")
    env = {"GIT_DIR": str(tmp_path / "no-repo")}
    done = _run_as_old_python(script, "board", cwd=tmp_path, env=env)
    assert done.returncode == 7, done.stderr
    assert done.stdout.splitlines()[2:] == [str(script), "board"]


def test_team_record_on_old_python_without_venv_prints_one_line_and_exits_1(tmp_path):
    script = _copy_scripts(tmp_path / "repo")
    env = {"GIT_DIR": str(tmp_path / "no-repo")}
    done = _run_as_old_python(script, "board", cwd=tmp_path, env=env)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", OLD_PYTHON_MESSAGE)


def test_team_record_rerun_that_is_still_old_does_not_loop(tmp_path):
    _fake_venv_python(tmp_path / "repo")
    script = _copy_scripts(tmp_path / "repo")
    env = {"GIT_DIR": str(tmp_path / "no-repo"), MARKER: "1"}
    done = _run_as_old_python(script, "board", cwd=tmp_path, env=env)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", OLD_PYTHON_MESSAGE)


def test_team_record_imported_on_old_python_never_reruns(tmp_path):
    # a venv is there to re-run with, yet only a direct script run may replace the process
    _fake_venv_python(tmp_path / "repo")
    script = _copy_scripts(tmp_path / "repo")
    env = {"GIT_DIR": str(tmp_path / "no-repo")}
    done = _run_as_old_python(script, "board", cwd=tmp_path, env=env, run_name="team_record")
    assert (done.returncode, done.stdout, done.stderr) == (1, "", OLD_PYTHON_MESSAGE)


def test_team_record_new_enough_run_drops_the_marker_for_its_commands(tmp_path):
    # a re-run that passed the version check must not stop a later old-python run re-running
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    seen = tmp_path / "seen"
    fake_gh = '#!/bin/sh\nprintf "%s" "marker=$TEAM_RECORD_REEXEC" > "$SEEN_FILE"\necho "[]"\n'
    _executable(tmp_path / "bin" / "gh", fake_gh)
    path = f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
    env = {**_clean_env(), MARKER: "1", "SEEN_FILE": str(seen), "PATH": path}
    root = tmp_path / "team"
    argv = [sys.executable, str(SCRIPTS / "team_record.py"), "--root", str(root), "inventory"]
    argv += ["--repo", str(repo)]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    assert seen.read_text(encoding="utf-8") == "marker="


def test_team_record_whole_file_parses_as_python_3_9():
    # an old interpreter compiles every line before it can reach the version check
    source = (SCRIPTS / "team_record.py").read_text(encoding="utf-8")
    ast.parse(source, filename="team_record.py", feature_version=(3, 9))


def _system_python_is_old() -> bool:
    try:
        done = subprocess.run(
            [SYSTEM_PYTHON, "-c", "import sys; print(sys.version_info < (3, 11))"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and done.stdout.strip() == "True"


def test_team_record_runs_under_a_real_old_system_python(tmp_path):
    # probed here, not in a skipif, so collecting the tests never starts the system python
    if not _system_python_is_old():
        pytest.skip("no system python older than 3.11")
    repo = tmp_path / "repo"
    script = _copy_scripts(repo)
    _executable(repo / ".venv" / "bin" / "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    env = {**_clean_env(), "GIT_DIR": str(tmp_path / "no-repo")}
    argv = [SYSTEM_PYTHON, str(script), "--help"]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "usage:" in done.stdout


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
