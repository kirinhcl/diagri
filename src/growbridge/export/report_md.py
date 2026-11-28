"""The published report as Markdown, for reading; ``report.json`` stays the record."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

TEXT: dict[str, dict[str, str]] = {
    "en": {
        "title": "Research report: {round_name}",
        "label": "Label",
        "conclusion": "Conclusion",
        "estimate": "Estimate",
        "estimate_line": "effect {effect}, p = {p_value}, {blocks} complete blocks",
        "not_estimable": "not estimable",
        "reasons": "Why the label is what it is",
        "limitations": "Limitations",
        "unresolved": "Unresolved",
        "next_round": "Suggested next round",
        "digest": "Integrity",
        "digest_line": "SHA-256 of `report.json`: `{sha256}`",
        "not_stated": "not stated",
        "none": "none",
    },
    "zh": {
        "title": "研究报告：{round_name}",
        "label": "结论等级",
        "conclusion": "结论",
        "estimate": "效应估计",
        "estimate_line": "效应 {effect}，p = {p_value}，{blocks} 个完整区组",
        "not_estimable": "无法估计",
        "reasons": "为什么是这个等级",
        "limitations": "局限",
        "unresolved": "尚未解决的问题",
        "next_round": "下一轮建议",
        "digest": "完整性",
        "digest_line": "`report.json` 的 SHA-256：`{sha256}`",
        "not_stated": "未说明",
        "none": "无",
    },
}


def _conclusion(report: Mapping[str, Any], lang: str) -> str | None:
    texts = report.get("conclusion_texts")
    if isinstance(texts, Mapping) and texts.get(lang):
        return str(texts[lang])
    value = report.get("conclusion")
    return None if value in (None, "") else str(value)


def _estimate(report: Mapping[str, Any], t: Mapping[str, str]) -> str | None:
    estimate = report.get("estimate")
    if not isinstance(estimate, Mapping):
        return None
    if not estimate.get("estimable"):
        return t["not_estimable"]
    fields = {key: estimate.get(key, t["not_stated"]) for key in ("effect", "p_value", "blocks")}
    return t["estimate_line"].format(**fields)


def _items(values: object, t: Mapping[str, str]) -> str:
    if not isinstance(values, Sequence) or isinstance(values, str):
        return t["not_stated"] if values in (None, "") else str(values)
    return "\n".join(f"- {value}" for value in values) if values else t["none"]


def _lists(report: Mapping[str, Any], lang: str) -> tuple[object, object]:
    """Reasons and limitations as the round page shows them: the coded notes in ``lang``, then
    the model's own limitations; a report without notes keeps its plain fields."""
    notes = report.get("notes")
    if not isinstance(notes, list):
        return report.get("reasons"), report.get("limitations")

    def of(kind: str) -> list[str]:
        found = [n for n in notes if isinstance(n, Mapping) and n.get("kind") == kind]
        texts = [n.get("text") if isinstance(n.get("text"), Mapping) else {} for n in found]
        return [
            str(t.get(lang) or t.get("en") or n.get("code"))
            for t, n in zip(texts, found, strict=True)
        ]

    model = report.get("model_limitations") or []
    return of("reason"), [*of("limitation"), *model]


def report_markdown(
    report: Mapping[str, Any], *, label: str, sha256: str, round_name: str, lang: str
) -> str:
    t = TEXT[lang]
    reasons, limitations = _lists(report, lang)
    sections = [
        (t["label"], label or t["not_stated"]),
        (t["conclusion"], _conclusion(report, lang) or t["not_stated"]),
        (t["estimate"], _estimate(report, t) or t["not_stated"]),
        (t["reasons"], _items(reasons, t)),
        (t["limitations"], _items(limitations, t)),
        (t["unresolved"], _items(report.get("unresolved"), t)),
        (t["next_round"], _items(report.get("next_round"), t)),
        (t["digest"], t["digest_line"].format(sha256=sha256)),
    ]
    body = "\n\n".join(f"## {heading}\n\n{text}" for heading, text in sections)
    return f"# {t['title'].format(round_name=round_name)}\n\n{body}\n"
