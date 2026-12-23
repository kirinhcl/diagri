"""The files a person reads in an export: spreadsheet-safe tables, the report and the READMEs."""

import csv
import io
from pathlib import Path

import pytest

from growbridge.dataset.csvfmt import write_csv
from growbridge.dataset.schema import TABLES, table
from growbridge.export.readiness import StageLabel
from growbridge.export.readme import (
    MISSING_KEYS,
    ProjectInfo,
    RoundInfo,
    missing_text,
    project_readme,
    round_readme,
    stage_text,
)
from growbridge.export.report_md import report_markdown
from growbridge.export.spreadsheet import spreadsheet_copy

BOM = b"\xef\xbb\xbf"


def _measurements(*rows: dict) -> bytes:
    return write_csv(table("measurements.csv"), rows)


def _copy(folder: Path, data: bytes) -> bytes:
    source, target = folder / "table.csv", folder / "copy.csv"
    source.write_bytes(data)
    spreadsheet_copy("measurements.csv", source, target)
    return target.read_bytes()


def _row(**fields) -> dict:
    return {"time": 1_800_000_000.0, "record_id": "m1", "experiment_id": "e", "round": 1, **fields}


def test_text_cells_neutralised_numbers_untouched(tmp_path):
    data = _measurements(_row(plant_id="=1+1", batch="-b", value=-3.5, method="@x"))
    out = _copy(tmp_path, data)
    assert out.startswith(BOM)
    (row,) = csv.DictReader(io.StringIO(out[len(BOM) :].decode("utf-8"), newline=""))
    assert row["plant_id"] == "'=1+1"
    assert row["batch"] == "'-b"
    assert row["method"] == "'@x"
    assert row["value"] == "-3.5"
    assert row["round"] == "1"


def test_spreadsheet_copy_keeps_row_count_and_header(tmp_path):
    data = _measurements(_row(record_id="a", plant_id="p\n2"), _row(record_id="b", position="+t"))
    out = _copy(tmp_path, data)
    rows = list(csv.reader(io.StringIO(out[len(BOM) :].decode("utf-8"), newline="")))
    original = list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))
    assert rows[0] == original[0]
    assert len(rows) == len(original) == 3
    assert rows[1][original[0].index("plant_id")] == "p\n2"


REPORT = {
    "label": "exploratory",
    "conclusion": "uncertain",
    "conclusion_texts": {"en": "uncertain", "zh": "不确定"},
    "estimate": {"estimable": True, "effect": 0.25, "p_value": 0.03, "blocks": 4},
    "reasons": ["missing over limit"],
    "limitations": ["one tent", "two blocks"],
    "unresolved": ["why the sensor dropped"],
    "next_round": "repeat with three blocks",
}


def test_report_markdown_has_all_sections_in_order():
    text = report_markdown(
        REPORT, label="exploratory", sha256="ab" * 32, round_name="Round 1", lang="en"
    )
    marks = [
        "Round 1",
        "exploratory",
        "uncertain",
        "0.25",
        "missing over limit",
        "one tent",
        "two blocks",
        "why the sensor dropped",
        "repeat with three blocks",
        "ab" * 32,
    ]
    positions = [text.index(mark) for mark in marks]
    assert positions == sorted(positions)


def test_report_markdown_says_not_estimable():
    report = {**REPORT, "estimate": {"estimable": False, "effect": 0.0, "blocks": 1}}
    text = report_markdown(report, label="descriptive", sha256="0", round_name="R", lang="en")
    assert "not estimable" in text


def test_report_markdown_zh_says_not_stated():
    report = {k: v for k, v in REPORT.items() if k not in ("conclusion", "conclusion_texts")}
    text = report_markdown(report, label="exploratory", sha256="0", round_name="第 1 轮", lang="zh")
    assert "未说明" in text
    assert "结论" in text


def _round_info(**fields) -> RoundInfo:
    values = {
        "project_name": "Lettuce",
        "round_name": "Round 1",
        "round_state": "delivered",
        "snapshots": [("Stage 1", "snap_abc", 0.98)],
        "label": "exploratory",
        "files": [("report/report.md", "The report, for reading.")],
        "missing": ["No analysis run was recorded on this snapshot."],
        "cited_elsewhere": [("snap_old", "Round 0")],
    }
    return RoundInfo(**{**values, **fields})


@pytest.mark.parametrize(
    ("label", "en", "zh"),
    [
        (
            StageLabel(1, "leaf\ngrowth", 2),
            "Stage 1 · leaf growth (run sheet 2 of the round)",
            "第 1 阶段 · leaf growth（本轮第 2 份运行单）",
        ),
        (
            StageLabel(1, None, 1),
            "Stage 1 (run sheet 1 of the round)",
            "第 1 阶段（本轮第 1 份运行单）",
        ),
        (StageLabel(2, "flowering"), "Stage 2 · flowering", "第 2 阶段 · flowering"),
        (
            StageLabel(None, None, 3),
            "Run sheet 3 of the round (stage not recorded)",
            "本轮第 3 份运行单（阶段未记录）",
        ),
        (StageLabel(), "A stage that was not recorded", "未记录的阶段"),
    ],
)
def test_a_stage_is_named_by_its_place_or_said_not_to_be_recorded(label, en, zh):
    assert (stage_text(label, "en"), stage_text(label, "zh")) == (en, zh)


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_round_readme_lists_missing_and_columns(lang):
    text = round_readme(_round_info(), lang)
    for t in TABLES:
        assert t.file in text
        for column in t.columns:
            assert f"`{column.name}`" in text
    assert "No analysis run was recorded on this snapshot." in text
    assert "report/report.md" in text
    assert "snap_old" in text and "Round 0" in text
    assert "snap_abc" in text


def test_project_readme_names_skipped_rounds():
    info = ProjectInfo(
        project_name="Lettuce",
        exported_at=1_800_000_000.0,
        exported_by="op-0123456789ab",
        rounds=[("round-1", "Round 1", "delivered", "exploratory")],
        skipped=[("Round 2", "no frozen data")],
    )
    text = project_readme(info, "en")
    assert "Round 2" in text and "no frozen data" in text
    assert "op-0123456789ab" in text
    assert "round-1/" in text


def test_every_missing_reason_has_both_languages():
    params = {
        "detail": "d",
        "limit_mb": 200,
        "snapshot_id": "s",
        "reason": "r",
        "run_id": "x",
        "stage": 2,
    }
    for key in MISSING_KEYS:
        en = missing_text(key, "en", **params)
        zh = missing_text(key, "zh", **params)
        assert en and zh and en != zh, key
    for key in (
        "export_not_ready",
        "snapshot_invalidated",
        "archive_not_mounted",
        "snapshot_fails_verification",
        "export_holdout_conflict",
    ):
        assert key in MISSING_KEYS


def test_report_markdown_reads_coded_notes_in_the_chosen_language():
    report = {
        **REPORT,
        "reasons": ["只有一个区组"],
        "limitations": ["单个帐篷", "只有一个区组"],
        "model_limitations": ["single tent"],
        "notes": [
            {
                "code": "no_replicates",
                "kind": "reason",
                "text": {"en": "one block only", "zh": "只有一个区组"},
            },
            {"code": "x", "kind": "limitation", "text": {"en": "data gap", "zh": "数据缺口"}},
        ],
    }
    text = report_markdown(report, label="descriptive", sha256="0", round_name="R", lang="en")
    assert "one block only" in text and "data gap" in text and "single tent" in text
    assert "只有一个区组" not in text and "单个帐篷" not in text
    assert text.count("one block only") == 1
