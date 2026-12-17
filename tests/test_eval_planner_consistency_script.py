import sys
from pathlib import Path

import pytest

from growbridge.config import RoleModel
from growbridge.sim.fixtures import make_protocol, make_run_sheet, treated_run_sheet
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_planner_consistency.py"


@pytest.fixture
def script():
    import importlib.util

    spec = importlib.util.spec_from_file_location("eval_planner_consistency", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_identical_sheets_have_one_distinct_value_per_field(script):
    report = script.compare([make_run_sheet(), make_run_sheet()])
    assert report["runs"] == 2 and report["drafted"] == 2
    assert all(field["distinct"] == 1 for field in report["fields"].values())


def test_differing_durations_report_their_spread(script):
    sheets = [make_run_sheet(duration_seconds=600), make_run_sheet(duration_seconds=900), None]
    report = script.compare(sheets)
    assert report["drafted"] == 2
    assert report["fields"]["duration_seconds"] == {"distinct": 2, "spread": 300.0}
    assert report["fields"]["channels"]["spread"] is None


def test_sheet_fields_have_exactly_the_named_keys(script):
    fields = script.sheet_fields(make_run_sheet())
    assert set(fields) == {
        "timed_actions",
        "channels",
        "duration_seconds",
        "sampling",
        "manual_tasks",
        "feedback_rules",
        "care_rules",
        "end_actions",
    }
    assert fields["sampling"] == (1, 120)


def test_reports_with_different_settings_are_not_compared(script):
    with pytest.raises(ValueError, match="settings differ"):
        script.compare_reports(
            {"settings": {"model": "a"}, "report": {}}, {"settings": {"model": "b"}, "report": {}}
        )


def test_reports_with_equal_settings_give_before_and_after_per_field(script):
    settings = script.settings_of(RoleModel())
    before = {"settings": settings, "report": {"fields": {"duration_seconds": {"distinct": 3}}}}
    after = {"settings": settings, "report": {"fields": {"duration_seconds": {"distinct": 1}}}}
    assert script.compare_reports(before, after) == {"duration_seconds": {"before": 3, "after": 1}}
    summary = script.summary_zh({"runs": 3, "drafted": 3, **before["report"]})
    assert "3 次运行" in summary and "阶段时长：3 种取值" in summary


async def test_one_scripted_planner_run_returns_the_sheet_it_saved(script):
    from growbridge.agents.llm import ToolCall

    def client_for(project_id, round_id):
        sheet = treated_run_sheet(
            project_id=project_id, stage_id="stage-eval", id="sheet-eval", experiment_id="exp-eval"
        )
        assert make_protocol().id == sheet.protocol_id
        call = ToolCall(
            id="c1",
            name="save_plan_draft",
            input={"round_id": round_id, "run_sheet": sheet.model_dump(mode="json")},
        )
        return ScriptedClient([tool_reply(call), text_reply("drafted")])

    sheet = await script.draft_once(client_for, RoleModel(max_calls=4), run=1)
    assert sheet is not None and sheet.stage_id == "stage-eval"


def test_without_yes_it_only_prints_the_call_estimate(script, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["eval", "--runs", "3"])
    assert script.main() == 0
    assert "60" in capsys.readouterr().out  # 3 runs x default max_calls 20
