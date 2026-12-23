"""The README files of an export, in English or Chinese.

The round README says what the round is, what every file is for, what is missing and why, and
what every column of every table means. The project README lists the round folders and the
rounds left out. Column descriptions come from ``dataset.schema`` and stay English, like the
CSV headers and ``croissant.json``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from growbridge.dataset.schema import TABLES, Table
from growbridge.export.readiness import StageLabel

MISSING: dict[str, dict[str, str]] = {
    "en": {
        "report_unpublished": "No report has been published for this round, so `report/` is "
        "absent.",
        "report_unreadable": "The round's report file is missing or no longer matches the digest "
        "recorded when it was published, so `report/` is absent.",
        "no_analysis_run": "No analysis run was recorded on this round's snapshots, so "
        "`analysis/` is absent.",
        "dataset_refused": "The data tables of one snapshot could not be built: {detail}",
        "croissant_skipped": "`croissant.json` was left out because the protocol's crop is not "
        "described completely: {detail}. The tables are still there.",
        "outputs_over_limit": "The output files of run {run_id} are larger than {limit_mb} MB and "
        "were left out; ask whoever runs the server for them.",
        "output_not_saved": "Run {run_id} ran before DiAGRI kept the full printed output, so its "
        "`stdout.txt` and `stderr.txt` are absent.",
        "snapshot_skipped": "Snapshot {snapshot_id} was left out: {reason}",
        "stage_not_frozen": "{stage} started but has no complete, checked snapshot, so "
        "none of its data is here.",
        "snapshot_not_complete": "its sensor coverage was below the protocol's minimum when it "
        "was frozen.",
        "newer_freeze_not_used": "it is a newer freeze of a stage whose data the round's report "
        "and analysis used; that earlier snapshot is the one exported.",
        "export_not_ready": "This round has no frozen data snapshot yet.",
        "snapshot_invalidated": "The round's snapshot was invalidated by a later correction.",
        "archive_not_mounted": "No archive is set up on the server.",
        "snapshot_fails_verification": "The snapshot no longer passes its integrity check.",
        "export_holdout_conflict": "The export would contain held-out outcome data.",
    },
    "zh": {
        "report_unpublished": "这一轮还没有发布报告，所以没有 `report/`。",
        "report_unreadable": "这一轮的报告文件不见了，或者和发布时记录的摘要对不上，所以没有 "
        "`report/`。",
        "no_analysis_run": "这一轮的快照上没有分析运行记录，所以没有 `analysis/`。",
        "dataset_refused": "有一份快照的数据表生成不了：{detail}",
        "croissant_skipped": "方案里的作物信息不完整，所以没有放 `croissant.json`：{detail}。"
        "数据表照常导出。",
        "outputs_over_limit": "运行 {run_id} 的输出文件超过 {limit_mb} MB，没有放进来；"
        "需要的话请找管理服务器的人要。",
        "output_not_saved": "运行 {run_id} 发生在 DiAGRI 开始保存完整打印输出之前，所以没有 "
        "`stdout.txt` 和 `stderr.txt`。",
        "snapshot_skipped": "快照 {snapshot_id} 没有放进来：{reason}",
        "stage_not_frozen": "{stage}已经开始，但没有完整并校验通过的快照，所以这里没有它的数据。",
        "snapshot_not_complete": "冻结时它的传感器覆盖率低于方案要求的最低值。",
        "newer_freeze_not_used": "它是某个阶段后来又冻结的一份，而这一轮的报告和分析"
        "用的是之前那份快照，导出的是之前那份。",
        "export_not_ready": "这一轮还没有冻结的数据快照。",
        "snapshot_invalidated": "这一轮的快照被后来的更正作废了。",
        "archive_not_mounted": "服务器上没有配置档案。",
        "snapshot_fails_verification": "这份快照已经通不过完整性校验。",
        "export_holdout_conflict": "导出的内容会包含留出的结果数据。",
    },
}
MISSING_KEYS = frozenset(MISSING["en"])

PURPOSE: dict[str, dict[str, str]] = {
    "en": {
        "readme": "This file.",
        "report_md": "The published report, for reading.",
        "report_json": "The published report exactly as archived; its SHA-256 is in report.md.",
        "protocol": "The research protocol version the round ran under.",
        "run": "One analysis run: run.json (when and how it ended), script.py (the frozen "
        "script), stdout.txt and stderr.txt (what it printed), outputs/ (files it wrote).",
        "data": "The data tables of one stage's frozen snapshot, for programs and AI models, "
        "with croissant.json describing them.",
        "spreadsheet": "The same tables, safe to open in Excel or LibreOffice.",
    },
    "zh": {
        "readme": "本文件。",
        "report_md": "发布的报告，方便阅读。",
        "report_json": "和档案里一模一样的报告原件；它的 SHA-256 写在 report.md 里。",
        "protocol": "这一轮所用的研究方案版本。",
        "run": "一次分析运行：run.json（何时运行、怎样结束），script.py（冻结的脚本），"
        "stdout.txt 和 stderr.txt（运行时打印的内容），outputs/（脚本写出的文件）。",
        "data": "某一阶段冻结快照的数据表，给程序和 AI 模型读，croissant.json 是对它们的说明。",
        "spreadsheet": "同样的数据表，可以放心用 Excel 或 LibreOffice 打开。",
    },
}

TEXT: dict[str, dict[str, str]] = {
    "en": {
        "round_title": "DiAGRI result export: {project_name}, {round_name}",
        "intro": "This package holds the frozen results of one round, to read on your own "
        "computer or to hand to another AI model for further analysis.",
        "about": "About this round",
        "project": "Project",
        "round": "Round",
        "state": "Round state",
        "label": "Report label",
        "snapshots": "Frozen snapshots",
        "snapshot_line": "{stage}: `{snapshot_id}`, sensor coverage {coverage:.0%}",
        "stage": "Stage {n}",
        "stage_phase": "Stage {n} · {phase}",
        "stage_sheet": "{stage} (run sheet {sheet} of the round)",
        "stage_unrecorded": "Run sheet {sheet} of the round (stage not recorded)",
        "stage_unknown": "A stage that was not recorded",
        "contents": "What is in this package",
        "path": "Path",
        "purpose": "What it is for",
        "missing": "What is missing",
        "nothing_missing": "Nothing is missing.",
        "never": "Never included: the raw snapshot files and their manifest (the tables above "
        "are built from them), evidence cards, conversations with the assistant, and the "
        "stage history.",
        "cited": "Snapshots of other rounds cited by the report",
        "cited_line": "`{snapshot_id}` from {round_name}; export that round to get its data.",
        "reading": "How to read the data",
        "reading_text": "Files in `data/` are UTF-8 CSV with LF line ends; an empty cell means "
        "no value; times are UTC in ISO 8601. Files in `spreadsheet/` start with a byte-order "
        "mark, and a text cell that a spreadsheet would run as a formula (starting with `=`, "
        "`+`, `-` or `@`) has a leading `'`. Use `data/` for programs and AI models.",
        "columns": "Column dictionary",
        "columns_note": "",
        "column": "Column",
        "type": "Type",
        "description": "Description",
        "none": "none",
        "project_title": "DiAGRI result export: {project_name}",
        "project_intro": "Exported {exported_at} UTC by {exported_by}. Each folder holds one "
        "round with its own README.md.",
        "rounds": "Rounds in this package",
        "folder": "Folder",
        "skipped": "Rounds left out",
        "nothing_skipped": "No round was left out.",
    },
    "zh": {
        "round_title": "DiAGRI 结果导出：{project_name}，{round_name}",
        "intro": "这个压缩包里是某一轮冻结后的结果，可以在自己电脑上查看，也可以交给其他 AI "
        "模型做进一步分析。",
        "about": "关于这一轮",
        "project": "项目",
        "round": "轮次",
        "state": "轮次状态",
        "label": "报告结论等级",
        "snapshots": "冻结的快照",
        "snapshot_line": "{stage}：`{snapshot_id}`，传感器覆盖率 {coverage:.0%}",
        "stage": "第 {n} 阶段",
        "stage_phase": "第 {n} 阶段 · {phase}",
        "stage_sheet": "{stage}（本轮第 {sheet} 份运行单）",
        "stage_unrecorded": "本轮第 {sheet} 份运行单（阶段未记录）",
        "stage_unknown": "未记录的阶段",
        "contents": "压缩包里有什么",
        "path": "路径",
        "purpose": "用途",
        "missing": "缺了什么",
        "nothing_missing": "什么都不缺。",
        "never": "始终不包含：原始快照文件和它的清单（上面的数据表就是从它们生成的）、证据卡片、"
        "和助手的对话、阶段历史。",
        "cited": "报告引用的其他轮次的快照",
        "cited_line": "`{snapshot_id}`，来自{round_name}；要它的数据请导出那一轮。",
        "reading": "怎么读这些数据",
        "reading_text": "`data/` 里是 UTF-8 编码、LF 换行的 CSV；空单元格表示没有值；时间是 "
        "ISO 8601 格式的 UTC 时间。`spreadsheet/` 里的文件开头带字节顺序标记，表格软件会当成"
        "公式执行的文字单元格（以 `=`、`+`、`-` 或 `@` 开头）前面加了一个 `'`。给程序和 AI "
        "模型用请选 `data/`。",
        "columns": "列说明",
        "columns_note": "列名和列说明保持英文，和数据集元数据 croissant.json 一致。\n\n",
        "column": "列",
        "type": "类型",
        "description": "说明",
        "none": "无",
        "project_title": "DiAGRI 结果导出：{project_name}",
        "project_intro": "导出时间 {exported_at} UTC，导出人 {exported_by}。每个文件夹是一轮，"
        "里面有它自己的 README.md。",
        "rounds": "包含的轮次",
        "folder": "文件夹",
        "skipped": "没有包含的轮次",
        "nothing_skipped": "所有轮次都包含在内。",
    },
}


@dataclass
class RoundInfo:
    project_name: str
    round_name: str
    round_state: str
    snapshots: list[tuple[str, str, float]]  # (stage_text, snapshot id, coverage)
    label: str | None
    files: list[tuple[str, str]]  # (path in the zip, what it is for)
    missing: list[str]  # sentences from missing_text
    cited_elsewhere: list[tuple[str, str]] = field(default_factory=list)  # (snapshot, round)


@dataclass
class ProjectInfo:
    project_name: str
    exported_at: float
    exported_by: str  # a pseudonym, never the operator's name
    rounds: list[tuple[str, str, str, str]]  # (folder, round name, state, label)
    skipped: list[tuple[str, str]]  # (round name, why)


def missing_text(key: str, lang: str, /, **params: object) -> str:
    return MISSING[lang][key].format(**params)


def purpose(key: str, lang: str) -> str:
    return PURPOSE[lang][key]


def stage_text(label: StageLabel, lang: str) -> str:
    """The protocol's stage and the run sheet, or that the stage was not recorded."""
    t = TEXT[lang]
    if label.stage_index is None:
        key = "stage_unknown" if label.sheet_number is None else "stage_unrecorded"
        return t[key].format(sheet=label.sheet_number)
    phase = " ".join((label.phase or "").split())  # one line, whatever the protocol says
    stage = t["stage_phase" if phase else "stage"].format(n=label.stage_index, phase=phase)
    if label.sheet_number is None:
        return stage
    return t["stage_sheet"].format(stage=stage, sheet=label.sheet_number)


def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _table(head: tuple[str, ...], rows: list[tuple[object, ...]]) -> str:
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def _bullets(lines: list[str], empty: str) -> str:
    return "\n".join(f"- {line}" for line in lines) if lines else empty


def _columns(t: dict[str, str], table: Table) -> str:
    rows = [(f"`{c.name}`", c.data_type, c.description) for c in table.columns]
    head = (t["column"], t["type"], t["description"])
    return f"### {table.file}\n\n{table.description}\n\n{_table(head, rows)}"


def _about(info: RoundInfo, t: dict[str, str]) -> str:
    snaps = [
        t["snapshot_line"].format(stage=n, snapshot_id=s, coverage=c) for n, s, c in info.snapshots
    ]
    lines = [
        f"- {t['project']}: {info.project_name}",
        f"- {t['round']}: {info.round_name}",
        f"- {t['state']}: {info.round_state}",
        f"- {t['label']}: {info.label or t['none']}",
        f"- {t['snapshots']}:",
        *[f"  - {line}" for line in snaps],
    ]
    return "\n".join(lines)


def round_readme(info: RoundInfo, lang: str) -> str:
    t = TEXT[lang]
    cited = [t["cited_line"].format(snapshot_id=s, round_name=r) for s, r in info.cited_elsewhere]
    sections = [
        (t["about"], _about(info, t)),
        (t["contents"], _table((t["path"], t["purpose"]), list(info.files))),
        (t["missing"], _bullets(info.missing, t["nothing_missing"]) + "\n\n" + t["never"]),
        (t["cited"], _bullets(cited, t["none"])),
        (t["reading"], t["reading_text"]),
        (t["columns"], t["columns_note"] + "\n\n".join(_columns(t, x) for x in TABLES)),
    ]
    title = t["round_title"].format(project_name=info.project_name, round_name=info.round_name)
    body = "\n\n".join(f"## {heading}\n\n{text}" for heading, text in sections)
    return f"# {title}\n\n{t['intro']}\n\n{body}\n"


def project_readme(info: ProjectInfo, lang: str) -> str:
    t = TEXT[lang]
    when = datetime.fromtimestamp(info.exported_at, UTC).strftime("%Y-%m-%d %H:%M")
    intro = t["project_intro"].format(exported_at=when, exported_by=info.exported_by)
    head = (t["folder"], t["round"], t["state"], t["label"])
    rounds = [(f"`{folder}/`", name, state, label) for folder, name, state, label in info.rounds]
    skipped = [f"{name}: {why}" for name, why in info.skipped]
    title = t["project_title"].format(project_name=info.project_name)
    return (
        f"# {title}\n\n{intro}\n\n## {t['rounds']}\n\n{_table(head, rounds)}\n\n"
        f"## {t['skipped']}\n\n{_bullets(skipped, t['nothing_skipped'])}\n"
    )
