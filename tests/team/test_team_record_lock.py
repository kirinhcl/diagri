"""Root resolution, record initialisation, the wish inbox and the shift lock."""

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

GIT_IDENTITY = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")


def _git(cwd, *args):
    subprocess.run(["git", *GIT_IDENTITY, *args], cwd=cwd, check=True, capture_output=True)


def test_team_default_root_from_worktree_points_to_main_checkout(rec, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "first")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "wt"))
    expected = (repo / ".local" / "team").resolve()
    assert rec.default_root(tmp_path / "wt") == expected
    assert rec.default_root(repo) == expected


def test_team_default_root_outside_git_repo_raises(rec, tmp_path):
    with pytest.raises(rec.RecordError):
        rec.default_root(tmp_path)


def test_team_init_creates_folders_and_titled_files(rec, tmp_path):
    created = rec.init_record(tmp_path / "team")
    root = tmp_path / "team"
    for folder in ("tasks", "decisions", "shifts"):
        assert (root / folder).is_dir()
    for name in ("charter.md", "inbox.md", "asks.md", "board.md"):
        first = (root / name).read_text(encoding="utf-8").splitlines()[0]
        assert first.startswith("# ")
    assert root / "charter.md" in created
    assert root / "tasks" in created


def test_team_init_is_idempotent_and_never_overwrites(rec, tmp_path):
    rec.init_record(tmp_path)
    (tmp_path / "charter.md").write_text("负责人自己的规矩", encoding="utf-8")
    assert rec.init_record(tmp_path) == []
    assert (tmp_path / "charter.md").read_text(encoding="utf-8") == "负责人自己的规矩"


def test_team_append_wish_keeps_owner_words(rec, tmp_path):
    rec.init_record(tmp_path)
    rec.append_wish(tmp_path, "想让 DiAGRI 每天早上发一份温室小结", "2026-12-16")
    rec.append_wish(tmp_path, "第二个愿望", "2026-12-17")
    inbox = (tmp_path / "inbox.md").read_text(encoding="utf-8")
    assert "- 2026-12-16 「想让 DiAGRI 每天早上发一份温室小结」" in inbox
    assert inbox.index("2026-12-16") < inbox.index("2026-12-17")


def test_team_lock_free_then_held_by_other_session_refuses(rec, tmp_path):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    assert rec.acquire_lock(tmp_path, "s1", t0) is True
    held = json.loads((tmp_path / "shift.lock").read_text(encoding="utf-8"))
    assert held == {"session": "s1", "started": t0.isoformat()}
    assert rec.acquire_lock(tmp_path, "s2", t0 + timedelta(hours=1)) is False


def test_team_lock_same_session_refreshes(rec, tmp_path):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    rec.acquire_lock(tmp_path, "s1", t0)
    later = t0 + timedelta(hours=1)
    assert rec.acquire_lock(tmp_path, "s1", later) is True
    held = json.loads((tmp_path / "shift.lock").read_text(encoding="utf-8"))
    assert held["started"] == later.isoformat()


def test_team_lock_at_exactly_max_hours_is_not_stale(rec, tmp_path):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    rec.acquire_lock(tmp_path, "s1", t0)
    assert rec.acquire_lock(tmp_path, "s2", t0 + timedelta(hours=4)) is False


def test_team_stale_lock_is_taken_over(rec, tmp_path):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    rec.acquire_lock(tmp_path, "s1", t0)
    assert rec.acquire_lock(tmp_path, "s2", t0 + timedelta(hours=4, minutes=1)) is True
    assert json.loads((tmp_path / "shift.lock").read_text(encoding="utf-8"))["session"] == "s2"


def test_team_two_shifts_racing_for_one_stale_lock_only_one_wins(rec, tmp_path, monkeypatch):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    late = t0 + timedelta(hours=5)
    rec.acquire_lock(tmp_path, "s1", t0)
    real_read = rec._read_lock
    raced = []

    def read_then_lose_race(path):
        seen = real_read(path)
        if not raced:
            raced.append(True)
            # s2 takes over the stale lock after s3 has read it but before s3 acts.
            assert rec.acquire_lock(tmp_path, "s2", late) is True
        return seen

    monkeypatch.setattr(rec, "_read_lock", read_then_lose_race)
    assert rec.acquire_lock(tmp_path, "s3", late) is False
    monkeypatch.undo()
    held = json.loads((tmp_path / "shift.lock").read_text(encoding="utf-8"))
    assert held == {"session": "s2", "started": late.isoformat()}
    assert [p.name for p in tmp_path.iterdir()] == ["shift.lock"]


def test_team_lock_leaves_only_complete_file_and_no_temp_files(rec, tmp_path):
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    rec.acquire_lock(tmp_path, "s1", t0)
    rec.acquire_lock(tmp_path, "s1", t0 + timedelta(hours=1))
    rec.acquire_lock(tmp_path, "s2", t0 + timedelta(hours=9))
    assert [p.name for p in tmp_path.iterdir()] == ["shift.lock"]
    assert json.loads((tmp_path / "shift.lock").read_text(encoding="utf-8"))["session"] == "s2"


def test_team_unreadable_lock_raises_instead_of_being_taken(rec, tmp_path):
    (tmp_path / "shift.lock").write_text("not json", encoding="utf-8")
    with pytest.raises(rec.RecordError):
        rec.acquire_lock(tmp_path, "s1", datetime(2026, 12, 16, 8, 0, tzinfo=UTC))


def test_team_release_removes_own_lock(rec, tmp_path):
    rec.acquire_lock(tmp_path, "s1", datetime(2026, 12, 16, 8, 0, tzinfo=UTC))
    rec.release_lock(tmp_path, "s1")
    assert not (tmp_path / "shift.lock").exists()


def test_team_release_refuses_other_sessions_lock(rec, tmp_path):
    rec.acquire_lock(tmp_path, "s1", datetime(2026, 12, 16, 8, 0, tzinfo=UTC))
    with pytest.raises(rec.RecordError):
        rec.release_lock(tmp_path, "s2")
    assert (tmp_path / "shift.lock").exists()
