"""The team record model: parsing, rendering, transitions and validation."""

import pytest


def _write(rec, task):
    task.path.parent.mkdir(parents=True, exist_ok=True)
    task.path.write_text(rec.render_task(task), encoding="utf-8")


def test_team_round_trip_keeps_every_field(rec, make_task, tmp_path):
    task = make_task(tmp_path, id="T-0007", claims=("src/growbridge/observer/",), pr=61)
    task.path.parent.mkdir(parents=True, exist_ok=True)
    task.path.write_text(rec.render_task(task), encoding="utf-8")
    assert rec.parse_task(task.path) == task


def test_team_next_id_pads_and_continues_after_the_highest(rec):
    assert rec.next_id([], "T") == "T-0001"
    assert rec.next_id(["T-0001", "T-0009"], "T") == "T-0010"


def test_team_transition_returns_new_task_and_appends_history(rec, make_task, tmp_path):
    old = make_task(tmp_path, state="building")
    new = rec.transition(old, "in-review", "PR #70 opened", "2026-12-16-0800", "2026-12-16")
    assert (old.state, new.state, new.updated) == ("building", "in-review", "2026-12-16")
    assert "- 2026-12-16 [2026-12-16-0800] building → in-review: PR #70 opened" in new.body


def test_team_illegal_transition_raises(rec, make_task, tmp_path):
    with pytest.raises(rec.RecordError, match="deployed → building"):
        rec.transition(make_task(tmp_path, state="deployed"), "building", "x", "s", "2026-12-16")


def test_team_done_ends_record_only_work(rec, make_task, tmp_path):
    for start in ("ready", "designing", "building"):
        task = make_task(tmp_path, state=start, claims=("x",))
        assert rec.transition(task, "done", "finished", "s", "2026-12-16").state == "done"
    with pytest.raises(rec.RecordError, match="done → building"):
        rec.transition(make_task(tmp_path, state="done"), "building", "x", "s", "2026-12-16")
    assert rec.STATES.index("deployed") + 1 == rec.STATES.index("done")
    assert rec.STATES.index("done") + 1 == rec.STATES.index("blocked")
    assert rec.TRANSITIONS["done"] == frozenset()
    assert "done" not in rec.ACTIVE_STATES
    assert "## done" in rec.render_board([], [], "2026-12-16")


def test_team_validate_reports_bad_toml_with_file_name(rec, tmp_path):
    (tmp_path / "tasks").mkdir()
    (tmp_path / "decisions").mkdir()
    (tmp_path / "tasks" / "T-0001-bad.md").write_text('+++\nid = "T-0001\n+++\n')
    assert any("T-0001-bad.md" in p for p in rec.validate(tmp_path))


def test_team_validate_flags_state_refs_and_unclaimed_active_task(rec, make_task, tmp_path):
    (tmp_path / "decisions").mkdir()
    _write(rec, make_task(tmp_path, id="T-0001", state="doing"))
    _write(
        rec,
        make_task(tmp_path, id="T-0002", depends_on=("T-0099",), decisions=("D-0005",)),
    )
    _write(rec, make_task(tmp_path, id="T-0003", state="building", claims=()))
    problems = "\n".join(rec.validate(tmp_path))
    for expected in ("unknown state 'doing'", "T-0099", "D-0005", "no claims"):
        assert expected in problems


def test_team_validate_flags_claims_naming_no_path(rec, make_task, tmp_path):
    (tmp_path / "decisions").mkdir()
    _write(rec, make_task(tmp_path, id="T-0001", state="building", claims=("src/x", "./")))
    _write(rec, make_task(tmp_path, id="T-0002", state="ready", claims=(".",)))
    assert rec.validate(tmp_path) == [
        "T-0001.md: claim './' names no path",
        "T-0002.md: claim '.' names no path",
    ]


def test_team_load_tasks_raises_on_bad_file(rec, tmp_path):
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "T-0001-bad.md").write_text("no frontmatter")
    with pytest.raises(rec.RecordError, match="T-0001-bad.md"):
        rec.load_tasks(tmp_path)
