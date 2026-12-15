"""Claim overlap, related decisions and the board renderer."""

import pytest


def _decision(rec, tmp_path, did, area, superseded_by=""):
    return rec.Decision(
        id=did,
        title=f"Decision {did}",
        date="2026-12-15",
        area=area,
        source="x",
        supersedes="",
        superseded_by=superseded_by,
        body="",
        path=tmp_path / "decisions" / f"{did}.md",
    )


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("src/growbridge/workflow", "./src/growbridge/workflow/service.py", True),
        ("src/growbridge/workflow/", "src/growbridge/workflow", True),
        ("src/growbridge/work", "src/growbridge/workflow/", False),
        ("docs/wiki/en/API-Reference.md", "docs/wiki/en/API-Reference.md", True),
        ("docs/wiki/en/", "docs/wiki/zh-CN/API-Reference.md", False),
    ],
)
def test_team_claims_overlap(rec, a, b, expected):
    assert rec.claims_overlap(a, b) is expected


def test_team_normalize_claim_strips_dot_slash_doubles_and_trailing(rec):
    assert rec.normalize_claim("./src//growbridge/") == "src/growbridge"


@pytest.mark.parametrize("claim", ["", ".", "./", "/", "//", " ./ ", "./."])
def test_team_claims_naming_no_path_are_unusable(rec, claim):
    # each normalizes to "" or ".", which overlaps nothing and would defeat file claims
    assert rec.unusable_claims(("src/growbridge/workflow", claim)) == (claim,)
    assert rec.unusable_claims(("docs", "./src/x.py")) == ()


def test_team_conflicts_only_with_active_tasks(rec, make_task, tmp_path):
    me = make_task(tmp_path, id="T-0003", state="ready", claims=("src/growbridge/runtime.py",))
    busy = make_task(tmp_path, id="T-0001", state="building", claims=("src/growbridge/",))
    done = make_task(tmp_path, id="T-0002", state="merged", claims=("src/growbridge/runtime.py",))
    assert rec.conflicting_tasks(me, [me, busy, done]) == [
        ("T-0001", "src/growbridge/runtime.py", "src/growbridge")
    ]


def test_team_decisions_for_skips_superseded_and_other_areas(rec, make_task, tmp_path):
    task = make_task(tmp_path, area=("workflow",))
    old = _decision(rec, tmp_path, "D-0001", ("workflow",), superseded_by="D-0002")
    current = _decision(rec, tmp_path, "D-0002", ("workflow",))
    other = _decision(rec, tmp_path, "D-0003", ("web",))
    assert rec.decisions_for(task, [old, current, other]) == [current]


def test_team_board_lists_states_in_order(rec, make_task, tmp_path):
    ready = make_task(tmp_path, id="T-0002", title="Second", state="ready")
    building = make_task(tmp_path, id="T-0001", title="First", state="building", pr=61)
    board = rec.render_board([building, ready], [], "2026-12-16")
    assert board.startswith("# 看板（2026-12-16 生成，勿手改）")
    assert board.index("T-0002") < board.index("T-0001 ")
    assert "- T-0001 First (PR #61)" in board
    assert "- T-0002 Second\n" in board


def test_team_board_lists_only_current_decisions_by_area(rec, tmp_path):
    old = _decision(rec, tmp_path, "D-0001", ("workflow",), superseded_by="D-0002")
    current = _decision(rec, tmp_path, "D-0002", ("workflow",))
    board = rec.render_board([], [old, current], "2026-12-16")
    section = board.split("## 决定（按领域）")[1]
    assert "D-0002" in section
    assert "D-0001" not in section
