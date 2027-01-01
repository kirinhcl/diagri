"""Local interactive AI experimental-design guidance engine implementing ``ModelClient``.

Runs completely inside DiAGRI's real agent pipeline (``TaskBoard`` -> ``Dispatcher`` ->
``BuiltinToolLoopHarness`` -> ``ToolGateway`` -> ``ConversationLog``) with zero external network
calls and zero API keys required. Supports bilingual (Chinese / English) multi-turn guidance:

1. Step 1 (Chamber Selection): inspects claimed chambers in the task context and live free
   chambers, guiding the operator to claim chambers in the left rail or state a planned count;
2. Step 2 (Crop & Research Goal): extracts crop, experimental factor(s), and duration from the
   conversation, asking only 1-2 focused questions with copy-pasteable examples for anything
   still missing;
3. Step 3 (Structured Design Draft & Multi-Bot Collaboration): generates a clean Markdown
   control-vs-treatment design draft and, once the operator confirms, delegates to the ``planner``
   role via the real ``delegate_task`` tool. Also responds as the ``planner`` role and handles
   the Orchestrator's post-delegation follow-up turn.

All operator-facing replies avoid internal identifiers (``snake_case``, UUIDs, 32-char hex IDs,
10-digit Unix timestamps, raw JSON, or dotted i18n keys) so the workbench UI stays leak-free.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from growbridge.agents.dispatch import INTRO
from growbridge.agents.llm import ModelReply, ToolCall
from growbridge.sim.fleet import DEFAULT_CHAMBER_IDS

FreeChambersProvider = Callable[[], Sequence[str]]


@dataclass(frozen=True)
class GuidedCropSpec:
    """Crop profile used by the local guided experimental-design state machine."""

    key: str
    label_en: str
    label_zh: str
    scientific_name: str
    aliases: tuple[str, ...]
    temp_day_c: float
    temp_night_c: float
    humidity_rh: float
    vpd_kpa: float
    co2_ppm: int
    ppfd_umol: int
    photoperiod_hours: int
    default_days: int
    endpoints_zh: str
    endpoints_en: str


DEFAULT_GUIDED_CROPS: tuple[GuidedCropSpec, ...] = (
    GuidedCropSpec(
        key="lettuce",
        label_en="Lettuce",
        label_zh="生菜",
        scientific_name="Lactuca sativa",
        aliases=("生菜", "莴苣", "奶油生菜", "罗马生菜", "lettuce", "lactuca"),
        temp_day_c=21.0,
        temp_night_c=18.0,
        humidity_rh=62.0,
        vpd_kpa=0.90,
        co2_ppm=800,
        ppfd_umol=260,
        photoperiod_hours=16,
        default_days=21,
        endpoints_zh="地上部鲜重、干重、冠层叶面积、SPAD 叶绿素指数",
        endpoints_en="shoot fresh weight, dry weight, canopy leaf area, SPAD chlorophyll index",
    ),
    GuidedCropSpec(
        key="tomato",
        label_en="Tomato",
        label_zh="番茄",
        scientific_name="Solanum lycopersicum",
        aliases=("番茄", "西红柿", "圣女果", "tomato", "tomatoes", "solanum"),
        temp_day_c=25.0,
        temp_night_c=19.0,
        humidity_rh=65.0,
        vpd_kpa=1.05,
        co2_ppm=900,
        ppfd_umol=420,
        photoperiod_hours=16,
        default_days=28,
        endpoints_zh="株高、茎粗、生物量、叶面积指数及糖度（Brix）",
        endpoints_en="plant height, stem diameter, biomass, leaf area index, and Brix",
    ),
    GuidedCropSpec(
        key="basil",
        label_en="Basil",
        label_zh="罗勒",
        scientific_name="Ocimum basilicum",
        aliases=("罗勒", "九层塔", "甜罗勒", "basil", "ocimum"),
        temp_day_c=24.0,
        temp_night_c=20.0,
        humidity_rh=60.0,
        vpd_kpa=1.00,
        co2_ppm=800,
        ppfd_umol=300,
        photoperiod_hours=16,
        default_days=21,
        endpoints_zh="地上部鲜重、干重、叶片挥发油与香气指标",
        endpoints_en="shoot fresh weight, dry weight, essential oil and aroma profile",
    ),
    GuidedCropSpec(
        key="arabidopsis",
        label_en="Arabidopsis",
        label_zh="拟南芥",
        scientific_name="Arabidopsis thaliana",
        aliases=("拟南芥", "arabidopsis", "thaliana"),
        temp_day_c=22.0,
        temp_night_c=20.0,
        humidity_rh=60.0,
        vpd_kpa=0.95,
        co2_ppm=450,
        ppfd_umol=140,
        photoperiod_hours=16,
        default_days=21,
        endpoints_zh="莲座叶面积、抽薹天数、叶绿素荧光 Fv/Fm",
        endpoints_en="rosette leaf area, bolting time, chlorophyll fluorescence Fv/Fm",
    ),
    GuidedCropSpec(
        key="timothy",
        label_en="Timothy grass",
        label_zh="梯牧草",
        scientific_name="Phleum pratense",
        aliases=("梯牧草", "猫尾草", "提摩西草", "timothy", "phleum"),
        temp_day_c=20.0,
        temp_night_c=15.0,
        humidity_rh=65.0,
        vpd_kpa=0.82,
        co2_ppm=600,
        ppfd_umol=340,
        photoperiod_hours=16,
        default_days=28,
        endpoints_zh="分蘖数、地上干物质产量、茎叶比与饲草品质",
        endpoints_en="tiller count, shoot dry matter yield, leaf-to-stem ratio, forage quality",
    ),
    GuidedCropSpec(
        key="cucumber",
        label_en="Cucumber",
        label_zh="黄瓜",
        scientific_name="Cucumis sativus",
        aliases=("黄瓜", "cucumber", "cucumis"),
        temp_day_c=25.0,
        temp_night_c=20.0,
        humidity_rh=68.0,
        vpd_kpa=0.95,
        co2_ppm=850,
        ppfd_umol=380,
        photoperiod_hours=16,
        default_days=21,
        endpoints_zh="叶面积增长速率、节间长、地上生物量",
        endpoints_en="leaf area expansion rate, internode length, shoot biomass",
    ),
    GuidedCropSpec(
        key="pepper",
        label_en="Pepper",
        label_zh="辣椒",
        scientific_name="Capsicum annuum",
        aliases=("辣椒", "甜椒", "彩椒", "pepper", "capsicum"),
        temp_day_c=25.0,
        temp_night_c=19.0,
        humidity_rh=64.0,
        vpd_kpa=1.02,
        co2_ppm=850,
        ppfd_umol=380,
        photoperiod_hours=16,
        default_days=28,
        endpoints_zh="株高、分枝数、开花节点与生物量",
        endpoints_en="plant height, branching count, flowering node, and biomass",
    ),
    GuidedCropSpec(
        key="strawberry",
        label_en="Strawberry",
        label_zh="草莓",
        scientific_name="Fragaria x ananassa",
        aliases=("草莓", "strawberry", "fragaria"),
        temp_day_c=21.0,
        temp_night_c=15.0,
        humidity_rh=65.0,
        vpd_kpa=0.85,
        co2_ppm=800,
        ppfd_umol=340,
        photoperiod_hours=14,
        default_days=28,
        endpoints_zh="叶面积、花序发育、果实糖酸比与鲜重",
        endpoints_en="leaf area, inflorescence development, sugar-acid ratio, fresh weight",
    ),
    GuidedCropSpec(
        key="spinach",
        label_en="Spinach",
        label_zh="菠菜",
        scientific_name="Spinacia oleracea",
        aliases=("菠菜", "spinach", "spinacia"),
        temp_day_c=19.0,
        temp_night_c=15.0,
        humidity_rh=62.0,
        vpd_kpa=0.82,
        co2_ppm=700,
        ppfd_umol=250,
        photoperiod_hours=12,
        default_days=21,
        endpoints_zh="鲜重、干重、叶绿素含量与硝酸盐水平",
        endpoints_en="fresh weight, dry weight, chlorophyll content, nitrate level",
    ),
)


@dataclass(frozen=True)
class FactorSpec:
    """Experimental factor definition recognized in user prompts."""

    key: str
    label_zh: str
    label_en: str
    keywords: tuple[str, ...]


FACTORS: tuple[FactorSpec, ...] = (
    FactorSpec(
        key="light",
        label_zh="光照强度 / 光谱（PPFD 与红蓝光比）",
        label_en="Light intensity / spectrum (PPFD and R:B ratio)",
        keywords=(
            "光照",
            "光强",
            "光谱",
            "红蓝光",
            "红光",
            "蓝光",
            "远红光",
            "光周期",
            "补光",
            "ppfd",
            "dli",
            "light",
            "spectrum",
            "photoperiod",
            "led",
            "red/blue",
            "far-red",
            "far red",
            "umol",
            "μmol",
        ),
    ),
    FactorSpec(
        key="temperature",
        label_zh="温度 / 昼夜温差",
        label_en="Temperature / day-night DIF",
        keywords=(
            "温度",
            "高温",
            "低温",
            "温差",
            "冷胁迫",
            "热胁迫",
            "temperature",
            "temp",
            "heat stress",
            "cold stress",
            "thermal",
            "°c",
        ),
    ),
    FactorSpec(
        key="humidity",
        label_zh="相对湿度 / VPD",
        label_en="Relative humidity / VPD",
        keywords=(
            "湿度",
            "vpd",
            "水汽压差",
            "相对湿度",
            "humidity",
            "rh",
            "vapor pressure",
        ),
    ),
    FactorSpec(
        key="co2",
        label_zh="二氧化碳浓度（CO2）",
        label_en="CO2 enrichment",
        keywords=(
            "二氧化碳",
            "co2",
            "co₂",
            "气肥",
            "碳施肥",
            "carbon dioxide",
        ),
    ),
    FactorSpec(
        key="irrigation",
        label_zh="灌溉 / 基质水分（VWC）",
        label_en="Irrigation / substrate moisture (VWC)",
        keywords=(
            "灌溉",
            "浇水",
            "水分",
            "干旱",
            "缺水",
            "基质",
            "营养液",
            "水肥",
            "vwc",
            "irrigation",
            "watering",
            "drought",
            "moisture",
            "fertigation",
        ),
    ),
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_CHAMBER_ID_RE = re.compile(r"(?<![A-Za-z0-9])CH-0?[1-6](?![A-Za-z0-9])", re.IGNORECASE)
_CHAMBER_COUNT_RE = re.compile(
    r"(?:([1-6])\s*(?:台|个|间)?\s*(?:培养箱|箱子|生长箱|箱|chambers?|tents?)|"
    r"(?:用|选|开|分配|need|use|with)\s*([1-6])\s*(?:台|个|箱|chambers?))",
    re.IGNORECASE,
)
_ZH_NUM_CHAMBER_RE = re.compile(r"([一二两三四五六])\s*(?:台|个|间)?\s*(?:培养箱|箱子|生长箱|箱)")
_EN_WORD_CHAMBER_RE = re.compile(
    r"(?<![A-Za-z])(one|two|three|four|five|six)\s+chambers?(?![A-Za-z])", re.IGNORECASE
)
_DAYS_RE = re.compile(r"(\d{1,3})\s*(?:天|日|days?(?![A-Za-z])|d(?![A-Za-z]))", re.IGNORECASE)
_WEEKS_RE = re.compile(r"(\d{1,2})\s*(?:周|星期|weeks?(?![A-Za-z])|w(?![A-Za-z]))", re.IGNORECASE)
_ZH_WEEKS_MAP: Mapping[str, int] = {
    "一周": 7,
    "两周": 14,
    "二周": 14,
    "三周": 21,
    "四周": 28,
    "五周": 35,
    "六周": 42,
    "半个月": 15,
    "一个月": 30,
}
_ZH_DIGIT_MAP: Mapping[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
}
_EN_DIGIT_MAP: Mapping[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
}

_CONFIRM_ZH = (
    "确认",
    "同意",
    "没问题",
    "就这样",
    "按这个",
    "交给规划",
    "委派",
    "生成草案",
    "开始规划",
    "采纳",
    "确定",
    "行，按",
    "好的",
    "可以",
)
_CONFIRM_EN = (
    "confirm",
    "looks good",
    "sounds good",
    "go ahead",
    "proceed",
    "delegate",
    "send to planner",
    "hand off",
    "approve draft",
    "generate draft",
    "create plan",
    "let's do it",
    "yes",
)
_EDIT_INTENT_ZH = (
    "改成",
    "改为",
    "换成",
    "调整",
    "修改",
    "不过",
    "但是",
    "再改",
    "重新",
)
_EDIT_INTENT_EN = (
    "change",
    "adjust",
    "modify",
    "update",
    "instead",
    "but",
    "however",
    "actually",
    "rather",
    "revise",
)
_GRATITUDE_ZH = ("谢谢", "感谢", "多谢", "辛苦了", "收到")
_GRATITUDE_EN = ("thanks", "thank you", "thx", "appreciate it", "got it")
_DELEGATE_EXPLICIT_ZH = ("交给规划", "委派", "转给规划", "规划助手")
_DELEGATE_EXPLICIT_EN = ("delegate", "planner", "hand off", "send to planner")
_DRAFT_MARKER_ZH = "实验设计方案草稿"
_DRAFT_MARKER_EN = "Experimental Design Draft"
_DELEGATED_MARKERS = (
    "委派给规划助手",
    "已完成实验设计草案整理",
    "delegated to the Planner",
    "Planner bot has finished",
)

# Patterns matching tests/web/support/leaks.mjs so sanitized text never leaks internals.
_LEAK_HEX_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{32,}(?![0-9a-f])", re.IGNORECASE)
_LEAK_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_LEAK_EPOCH_RE = re.compile(r"\b1\d{9}(?:\.\d+)?\b")
_LEAK_SNAKE_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
_LEAK_JSON_LEAF_RE = re.compile(r"\{\s*\"[^{}]*\}")
_LEAK_JSON_UNCLOSED_RE = re.compile(r"\{\s*\"[^\n]*")
_LEAK_JSON_PREFIX_RE = re.compile(r"\{\s*\"")
_LEAK_I18N_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:chat|ws|nav|state|report|stage|round|project|guide|error|inbox|alert|safety|admin|"
    r"greenhouses|evidence|catalog|rulebook|compute|tech|login|environment|protocol|runsheet)"
    r"\.[A-Za-z]+(?:\.[A-Za-z_]+)*(?![A-Za-z0-9])"
)

_NUMBER_UNIT_PPFD_RE = re.compile(r"(\d{2,4})\s*(?:μmol|umol|ppfd)", re.IGNORECASE)
_PAIR_UNIT_PPFD_RE = re.compile(
    r"(\d{2,4})\s*(?:和|与|及|到|~|-|vs\.?|and|to|/)\s*(\d{2,4})\s*(?:μmol|umol|ppfd)",
    re.IGNORECASE,
)
_NUMBER_UNIT_TEMP_RE = re.compile(r"(\d{1,2}(?:\.\d)?)\s*(?:°c|℃|度)", re.IGNORECASE)
_PAIR_UNIT_TEMP_RE = re.compile(
    r"(\d{1,2}(?:\.\d)?)\s*(?:和|与|及|到|~|-|vs\.?|and|to|/)\s*(\d{1,2}(?:\.\d)?)\s*(?:°c|℃|度)",
    re.IGNORECASE,
)
_NUMBER_UNIT_CO2_RE = re.compile(r"(\d{3,4})\s*ppm", re.IGNORECASE)
_PAIR_UNIT_CO2_RE = re.compile(
    r"(\d{3,4})\s*(?:和|与|及|到|~|-|vs\.?|and|to|/)\s*(\d{3,4})\s*ppm",
    re.IGNORECASE,
)
_NUMBER_UNIT_RH_RE = re.compile(r"(\d{2})\s*%")
_PAIR_UNIT_RH_RE = re.compile(
    r"(\d{2})\s*%?\s*(?:和|与|及|到|~|-|vs\.?|and|to|/)\s*(\d{2})\s*%",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedDesignState:
    """Cumulative experimental design information extracted from context and conversation."""

    claimed_chambers: tuple[str, ...]
    planned_chambers: tuple[str, ...]
    planned_count: int | None
    crop: GuidedCropSpec | None
    factors: tuple[FactorSpec, ...]
    duration_days: int | None
    awaiting_confirmation: bool
    already_delegated: bool
    user_confirmed: bool
    explicit_delegate_request: bool
    current_has_edits: bool
    is_gratitude_only: bool
    spectrum_focus: bool
    ppfd_values: tuple[int, ...]
    temp_values: tuple[float, ...]
    co2_values: tuple[int, ...]
    rh_values: tuple[int, ...]


def _ascii_token_present(token: str, text_lower: str) -> bool:
    """Match an ASCII keyword even when adjacent to CJK characters (where ``\\b`` fails)."""
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", text_lower))


def _sanitize_operator_text(text: str) -> str:
    """Strip internal identifiers or JSON fragments so operator-facing text stays leak-free."""
    cleaned = text
    # Strip nested/balanced JSON objects from innermost outward, then any truncated/unclosed JSON.
    for _ in range(4):
        next_cleaned = _LEAK_JSON_LEAF_RE.sub("", cleaned)
        if next_cleaned == cleaned:
            break
        cleaned = next_cleaned
    cleaned = _LEAK_JSON_UNCLOSED_RE.sub("", cleaned)
    cleaned = _LEAK_JSON_PREFIX_RE.sub("", cleaned)
    cleaned = _LEAK_UUID_RE.sub("", cleaned)
    cleaned = _LEAK_HEX_RE.sub("", cleaned)
    cleaned = _LEAK_EPOCH_RE.sub("", cleaned)
    cleaned = _LEAK_I18N_KEY_RE.sub(lambda m: m.group(0).replace(".", " "), cleaned)
    cleaned = _LEAK_SNAKE_RE.sub(lambda m: m.group(0).replace("_", " "), cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def _normalize_chamber_id(raw: str) -> str:
    digits = re.sub(r"\D+", "", raw)
    if not digits:
        return raw.upper()
    return f"CH-{int(digits):02d}"


def _format_chambers(chambers: Sequence[str], lang: str) -> str:
    ordered = list(dict.fromkeys(chambers))
    if not ordered:
        return "无" if lang == "zh" else "none"
    if len(ordered) >= 4 and ordered == list(DEFAULT_CHAMBER_IDS[: len(ordered)]):
        return f"{ordered[0]} ~ {ordered[-1]}"
    sep = "、" if lang == "zh" else ", "
    return sep.join(ordered)


def _detect_language(text: str, fallback: str = "en", *, ignore_text: bool = False) -> str:
    base = "zh" if str(fallback).lower().startswith("zh") else "en"
    if ignore_text or not text.strip():
        return base
    if _CJK_RE.search(text):
        return "zh"
    # Ignore pure chamber codes like "CH-01" when deciding language.
    stripped = _CHAMBER_ID_RE.sub("", text)
    if _LATIN_WORD_RE.search(stripped):
        return "en"
    return base


def _detect_role(system: str, tool_names: set[str]) -> str:
    low = system.lower()
    if tool_names == {"draft"}:
        return "guide_advisor"
    if "you are the orchestrator" in low or "you are the project chief" in low:
        return "orchestrator"
    if (
        "you are the planning agent" in low
        or "you are the experimental designer" in low
        or "save_plan_draft" in tool_names
    ):
        return "planner"
    if (
        "you are the research agent" in low
        or "you are the statistician" in low
        or "publish_research_report" in tool_names
    ):
        return "researcher"
    if "you are the audit agent" in low or "raise_audit_finding" in tool_names:
        return "auditor"
    if (
        "you are the climate and environment controller" in low
        or "propose_or_apply_sim_setpoint" in tool_names
    ):
        return "controller"
    if (
        "you are the phenotyping specialist" in low
        or "you are the phenotype analyst" in low
        or "request_phenotype_capture" in tool_names
    ):
        return "phenotyper"
    if "you are the cross-chamber coordinator" in low or "draft_chamber_allocation" in tool_names:
        return "coordinator"
    if "you are the literature agent" in low or "search_papers" in tool_names:
        return "literature"
    if "you are a dedicated per-chamber steward" in low or "chamber steward" in low:
        return "steward"
    return "orchestrator"


def _parse_task_record(messages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not messages:
        return {}
    first = messages[0].get("content", "")
    if not isinstance(first, str):
        return {}
    payload_str = first[len(INTRO) :] if first.startswith(INTRO) else first
    try:
        parsed = json.loads(payload_str)
    except ValueError:
        return {"goal": first}
    return parsed if isinstance(parsed, dict) else {}


def _latest_tool_results(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not messages:
        return []
    last = messages[-1]
    content = last.get("content")
    if last.get("role") != "user" or not isinstance(content, list):
        return []
    return [
        dict(block)
        for block in content
        if isinstance(block, Mapping) and block.get("type") == "tool_result"
    ]


def _coerce_crops(extra_crops: Sequence[Any] | None) -> tuple[GuidedCropSpec, ...]:
    if not extra_crops:
        return DEFAULT_GUIDED_CROPS
    by_key: dict[str, GuidedCropSpec] = {c.key: c for c in DEFAULT_GUIDED_CROPS}
    for item in extra_crops:
        if isinstance(item, GuidedCropSpec):
            by_key[item.key] = item
            continue
        key = str(getattr(item, "key", "")).strip().lower()
        if not key or key in by_key:
            continue
        label_en = str(getattr(item, "label_en", key.title()))
        label_zh = str(getattr(item, "label_zh", label_en))
        sci = str(getattr(item, "scientific_name", label_en))
        by_key[key] = GuidedCropSpec(
            key=key,
            label_en=label_en,
            label_zh=label_zh,
            scientific_name=sci,
            aliases=(key, label_en.lower(), label_zh),
            temp_day_c=22.0,
            temp_night_c=18.0,
            humidity_rh=62.0,
            vpd_kpa=0.92,
            co2_ppm=800,
            ppfd_umol=300,
            photoperiod_hours=16,
            default_days=21,
            endpoints_zh="地上部鲜重、干重与冠层叶面积",
            endpoints_en="shoot fresh weight, dry weight, and canopy leaf area",
        )
    return tuple(by_key.values())


def _match_crop(text: str, crops: Sequence[GuidedCropSpec]) -> GuidedCropSpec | None:
    low = text.lower()
    for crop in crops:
        for alias in crop.aliases:
            if alias.isascii():
                if _ascii_token_present(alias, low):
                    return crop
            elif alias in text:
                return crop
    return None


def _match_factors(text: str) -> list[FactorSpec]:
    low = text.lower()
    found: list[FactorSpec] = []
    for factor in FACTORS:
        for kw in factor.keywords:
            if kw.isascii():
                if _ascii_token_present(kw, low):
                    found.append(factor)
                    break
            elif kw in text or kw in low:
                found.append(factor)
                break
    return found


def _extract_duration_days(text: str) -> int | None:
    m_days = _DAYS_RE.search(text)
    if m_days:
        days = int(m_days.group(1))
        if 1 <= days <= 365:
            return days
    m_weeks = _WEEKS_RE.search(text)
    if m_weeks:
        weeks = int(m_weeks.group(1))
        if 1 <= weeks <= 52:
            return weeks * 7
    for phrase, days in _ZH_WEEKS_MAP.items():
        if phrase in text:
            return days
    return None


def _extract_planned_count(text: str) -> int | None:
    m = _CHAMBER_COUNT_RE.search(text)
    if m:
        val = int(m.group(1) or m.group(2))
        if 1 <= val <= 6:
            return val
    m_zh = _ZH_NUM_CHAMBER_RE.search(text)
    if m_zh:
        return _ZH_DIGIT_MAP.get(m_zh.group(1))
    m_en = _EN_WORD_CHAMBER_RE.search(text)
    if m_en:
        return _EN_DIGIT_MAP.get(m_en.group(1).lower())
    return None


def _is_confirmation(text: str) -> bool:
    low = text.strip().lower()
    if not low:
        return False
    if any(token in text for token in _CONFIRM_ZH):
        return True
    return any(
        _ascii_token_present(token, low) if token.isalpha() else token in low
        for token in _CONFIRM_EN
    )


def _is_explicit_delegate(text: str) -> bool:
    low = text.lower()
    return any(t in text for t in _DELEGATE_EXPLICIT_ZH) or any(
        _ascii_token_present(t, low) if t.isalpha() else t in low for t in _DELEGATE_EXPLICIT_EN
    )


def _has_edit_intent(text: str) -> bool:
    low = text.lower()
    if any(t in text for t in _EDIT_INTENT_ZH):
        return True
    return any(_ascii_token_present(t, low) for t in _EDIT_INTENT_EN)


def _is_gratitude(text: str) -> bool:
    low = text.lower()
    if any(t in text for t in _GRATITUDE_ZH):
        return True
    return any(_ascii_token_present(t, low) if t.isalpha() else t in low for t in _GRATITUDE_EN)


def _extract_utterance_numbers(
    utterance: str,
) -> tuple[list[int], list[float], list[int], list[int]]:
    u_ppfd: list[int] = []
    u_temp: list[float] = []
    u_co2: list[int] = []
    u_rh: list[int] = []
    for first_s, second_s in _PAIR_UNIT_PPFD_RE.findall(utterance):
        for val_s in (first_s, second_s):
            val = int(val_s)
            if 50 <= val <= 1200 and val not in u_ppfd:
                u_ppfd.append(val)
    for val_s in _NUMBER_UNIT_PPFD_RE.findall(utterance):
        val = int(val_s)
        if 50 <= val <= 1200 and val not in u_ppfd:
            u_ppfd.append(val)
    for first_s, second_s in _PAIR_UNIT_TEMP_RE.findall(utterance):
        for val_s in (first_s, second_s):
            val = float(val_s)
            if 8.0 <= val <= 40.0 and val not in u_temp:
                u_temp.append(val)
    for val_s in _NUMBER_UNIT_TEMP_RE.findall(utterance):
        val = float(val_s)
        if 8.0 <= val <= 40.0 and val not in u_temp:
            u_temp.append(val)
    for first_s, second_s in _PAIR_UNIT_CO2_RE.findall(utterance):
        for val_s in (first_s, second_s):
            val = int(val_s)
            if 350 <= val <= 2000 and val not in u_co2:
                u_co2.append(val)
    for val_s in _NUMBER_UNIT_CO2_RE.findall(utterance):
        val = int(val_s)
        if 350 <= val <= 2000 and val not in u_co2:
            u_co2.append(val)
    for first_s, second_s in _PAIR_UNIT_RH_RE.findall(utterance):
        for val_s in (first_s, second_s):
            val = int(val_s)
            if 30 <= val <= 90 and val not in u_rh:
                u_rh.append(val)
    for val_s in _NUMBER_UNIT_RH_RE.findall(utterance):
        val = int(val_s)
        if 30 <= val <= 90 and val not in u_rh:
            u_rh.append(val)
    return u_ppfd, u_temp, u_co2, u_rh


def _extract_design_state(
    record: Mapping[str, Any],
    crops: Sequence[GuidedCropSpec],
    free_chambers: Sequence[str],
) -> ParsedDesignState:
    context = record.get("context") if isinstance(record.get("context"), Mapping) else {}
    raw_claimed = context.get("chambers") if isinstance(context, Mapping) else None
    claimed = (
        tuple(dict.fromkeys(str(c) for c in raw_claimed if str(c).strip()))
        if isinstance(raw_claimed, Sequence) and not isinstance(raw_claimed, str)
        else ()
    )

    history = record.get("conversation") if isinstance(record.get("conversation"), list) else []
    current_goal = str(record.get("goal", "")).strip()

    user_texts: list[str] = []
    awaiting_confirmation = False
    already_delegated = False
    for entry in history:
        if not isinstance(entry, Mapping):
            continue
        role = str(entry.get("role", ""))
        text = str(entry.get("text", "")).strip()
        if not text:
            continue
        if role == "user":
            user_texts.append(text)
        elif role == "orchestrator":
            if _DRAFT_MARKER_ZH in text or _DRAFT_MARKER_EN in text:
                awaiting_confirmation = True
            if any(marker in text for marker in _DELEGATED_MARKERS):
                awaiting_confirmation = False
                already_delegated = True
        elif role == "planner":
            awaiting_confirmation = False
            already_delegated = True

    if current_goal and (not user_texts or user_texts[-1] != current_goal):
        user_texts.append(current_goal)

    crop: GuidedCropSpec | None = None
    factors_by_key: dict[str, FactorSpec] = {}
    duration_days: int | None = None
    planned_count: int | None = None
    explicit_chambers: list[str] = []
    spectrum_focus = False
    ppfd_values: list[int] = []
    temp_values: list[float] = []
    co2_values: list[int] = []
    rh_values: list[int] = []

    for utterance in user_texts:
        matched_crop = _match_crop(utterance, crops)
        if matched_crop is not None:
            crop = matched_crop
        u_factors = _match_factors(utterance)
        for factor in u_factors:
            factors_by_key[factor.key] = factor
        days = _extract_duration_days(utterance)
        if days is not None:
            duration_days = days
        count = _extract_planned_count(utterance)
        if count is not None:
            planned_count = count
        u_chambers: list[str] = []
        for ch_match in _CHAMBER_ID_RE.findall(utterance):
            norm = _normalize_chamber_id(ch_match)
            if norm not in u_chambers:
                u_chambers.append(norm)
        if u_chambers:
            explicit_chambers = u_chambers
        if any(
            k in utterance.lower()
            for k in ("光谱", "红蓝光", "红光", "蓝光", "远红光", "spectrum", "red", "blue")
        ):
            spectrum_focus = True
        u_ppfd, u_temp, u_co2, u_rh = _extract_utterance_numbers(utterance)
        # Latest-turn override: when the operator provides new values, replace prior ones.
        if u_ppfd:
            ppfd_values = u_ppfd
        if u_temp:
            temp_values = u_temp
        if u_co2:
            co2_values = u_co2
        if u_rh:
            rh_values = u_rh

    # Inspect the CURRENT utterance on its own to detect parameter modifications or gratitude.
    cur_ppfd, cur_temp, cur_co2, cur_rh = _extract_utterance_numbers(current_goal)
    cur_has_design_payload = bool(
        _match_crop(current_goal, crops) is not None
        or _match_factors(current_goal)
        or _extract_duration_days(current_goal) is not None
        or _extract_planned_count(current_goal) is not None
        or _CHAMBER_ID_RE.search(current_goal)
        or cur_ppfd
        or cur_temp
        or cur_co2
        or cur_rh
    )
    current_has_edits = _has_edit_intent(current_goal) or (
        cur_has_design_payload and (awaiting_confirmation or already_delegated)
    )
    explicit_delegate = _is_explicit_delegate(current_goal)
    gratitude_only = (
        _is_gratitude(current_goal) and not cur_has_design_payload and not explicit_delegate
    )
    user_confirmed = _is_confirmation(current_goal) and not current_has_edits and not gratitude_only

    planned_chambers: tuple[str, ...]
    if claimed:
        planned_chambers = claimed
    elif explicit_chambers:
        planned_chambers = tuple(explicit_chambers)
    elif planned_count is not None:
        pool = list(free_chambers) if free_chambers else list(DEFAULT_CHAMBER_IDS)
        planned_chambers = tuple(pool[:planned_count])
    else:
        planned_chambers = ()

    return ParsedDesignState(
        claimed_chambers=claimed,
        planned_chambers=planned_chambers,
        planned_count=planned_count,
        crop=crop,
        factors=tuple(factors_by_key.values()),
        duration_days=duration_days,
        awaiting_confirmation=awaiting_confirmation,
        already_delegated=already_delegated,
        user_confirmed=user_confirmed,
        explicit_delegate_request=explicit_delegate,
        current_has_edits=current_has_edits,
        is_gratitude_only=gratitude_only,
        spectrum_focus=spectrum_focus,
        ppfd_values=tuple(sorted(ppfd_values)),
        temp_values=tuple(sorted(temp_values)),
        co2_values=tuple(sorted(co2_values)),
        rh_values=tuple(sorted(rh_values)),
    )


def _group_rows(state: ParsedDesignState, lang: str) -> list[dict[str, str]]:
    """Build control vs treatment group rows based on chamber count, crop, and primary factor."""
    assert state.crop is not None
    crop = state.crop
    chambers = list(state.planned_chambers) if state.planned_chambers else ["CH-01", "CH-02"]
    primary = state.factors[0].key if state.factors else "light"

    # Split chambers into Control vs Treatment groups cleanly.
    if len(chambers) == 1:
        groups: list[tuple[str, str, list[str]]] = [
            ("control", "基线 / 对照" if lang == "zh" else "Baseline / Control", chambers),
        ]
    elif len(chambers) == 2:
        groups = [
            ("control", "对照组 (CK)" if lang == "zh" else "Control (CK)", [chambers[0]]),
            ("treat1", "处理组 (T1)" if lang == "zh" else "Treatment (T1)", [chambers[1]]),
        ]
    elif len(chambers) == 3:
        groups = [
            ("control", "对照组 (CK)" if lang == "zh" else "Control (CK)", [chambers[0]]),
            (
                "treat1",
                "中水平处理 (T1)" if lang == "zh" else "Medium Treatment (T1)",
                [chambers[1]],
            ),
            ("treat2", "高水平处理 (T2)" if lang == "zh" else "High Treatment (T2)", [chambers[2]]),
        ]
    else:
        mid = len(chambers) // 2
        groups = [
            (
                "control",
                f"对照组 (CK, {mid} 重复)" if lang == "zh" else f"Control (CK, {mid} reps)",
                chambers[:mid],
            ),
            (
                "treat1",
                f"处理组 (T1, {len(chambers) - mid} 重复)"
                if lang == "zh"
                else f"Treatment (T1, {len(chambers) - mid} reps)",
                chambers[mid:],
            ),
        ]

    base_temp = f"{crop.temp_day_c:g}/{crop.temp_night_c:g} °C"
    base_rh = f"{crop.humidity_rh:g}% (VPD ~{crop.vpd_kpa:.2f} kPa)"
    base_co2 = f"{crop.co2_ppm} ppm"
    base_light = f"{crop.ppfd_umol} μmol/m²/s ({crop.photoperiod_hours}h)"

    rows: list[dict[str, str]] = []
    for kind, label, assigned in groups:
        temp = base_temp
        rh = base_rh
        co2 = base_co2
        light = base_light
        focus = ""

        if primary == "light":
            if state.spectrum_focus:
                if kind == "control":
                    focus = (
                        f"常规白红蓝光 R:B 3:1 ({crop.ppfd_umol} μmol/m²/s)"
                        if lang == "zh"
                        else f"Standard R:B 3:1 ({crop.ppfd_umol} umol/m2/s)"
                    )
                elif kind == "treat1":
                    focus = (
                        f"高蓝光比例 R:B 1:1 ({crop.ppfd_umol} μmol/m²/s)"
                        if lang == "zh"
                        else f"High-blue R:B 1:1 ({crop.ppfd_umol} umol/m2/s)"
                    )
                else:
                    focus = (
                        f"高红光+远红光 R:B 4:1 ({crop.ppfd_umol} μmol/m²/s)"
                        if lang == "zh"
                        else f"High-red + far-red R:B 4:1 ({crop.ppfd_umol} umol/m2/s)"
                    )
                light = focus
            else:
                low_p = state.ppfd_values[0] if len(state.ppfd_values) >= 2 else crop.ppfd_umol
                high_p = (
                    state.ppfd_values[-1]
                    if len(state.ppfd_values) >= 2
                    else min(600, int(round(crop.ppfd_umol * 1.45 / 10) * 10))
                )
                mid_p = int(round((low_p + high_p) / 2 / 10) * 10)
                chosen_p = (
                    low_p
                    if kind == "control"
                    else (mid_p if kind == "treat1" and len(groups) == 3 else high_p)
                )
                light = f"{chosen_p} μmol/m²/s ({crop.photoperiod_hours}h)"
                focus = f"PPFD {chosen_p} μmol/m²/s"
        elif primary == "temperature":
            low_t = state.temp_values[0] if len(state.temp_values) >= 2 else crop.temp_day_c
            high_t = state.temp_values[-1] if len(state.temp_values) >= 2 else crop.temp_day_c + 4.0
            mid_t = round((low_t + high_t) / 2, 1)
            chosen_t = (
                low_t
                if kind == "control"
                else (mid_t if kind == "treat1" and len(groups) == 3 else high_t)
            )
            temp = f"{chosen_t:g}/{crop.temp_night_c:g} °C"
            focus = f"日间温度 {chosen_t:g} °C" if lang == "zh" else f"Day temp {chosen_t:g} °C"
        elif primary == "humidity":
            low_rh = state.rh_values[0] if len(state.rh_values) >= 2 else 50
            high_rh = state.rh_values[-1] if len(state.rh_values) >= 2 else 75
            if kind == "control":
                rh = f"{crop.humidity_rh:g}% (VPD ~{crop.vpd_kpa:.2f} kPa)"
                focus = (
                    f"常规湿度 {crop.humidity_rh:g}%"
                    if lang == "zh"
                    else f"Standard RH {crop.humidity_rh:g}%"
                )
            elif kind == "treat1":
                rh = (
                    f"{low_rh}% (高 VPD ~1.35 kPa)"
                    if lang == "zh"
                    else f"{low_rh}% (high VPD ~1.35 kPa)"
                )
                focus = (
                    f"低湿/高 VPD ({low_rh}%)" if lang == "zh" else f"Low RH / high VPD ({low_rh}%)"
                )
            else:
                rh = (
                    f"{high_rh}% (低 VPD ~0.60 kPa)"
                    if lang == "zh"
                    else f"{high_rh}% (low VPD ~0.60 kPa)"
                )
                focus = (
                    f"高湿/低 VPD ({high_rh}%)"
                    if lang == "zh"
                    else f"High RH / low VPD ({high_rh}%)"
                )
        elif primary == "co2":
            low_c = state.co2_values[0] if len(state.co2_values) >= 2 else 450
            high_c = state.co2_values[-1] if len(state.co2_values) >= 2 else 1000
            mid_c = int(round((low_c + high_c) / 2 / 50) * 50)
            chosen_c = (
                low_c
                if kind == "control"
                else (mid_c if kind == "treat1" and len(groups) == 3 else high_c)
            )
            co2 = f"{chosen_c} ppm"
            focus = f"CO2 {chosen_c} ppm"
        else:  # irrigation
            if kind == "control":
                focus = (
                    "充分灌溉（VWC 50% ± 3%）" if lang == "zh" else "Well-watered (VWC 50% ± 3%)"
                )
            elif kind == "treat1":
                focus = (
                    "中度控水（VWC 35% ± 3%）"
                    if lang == "zh"
                    else "Moderate deficit (VWC 35% ± 3%)"
                )
            else:
                focus = (
                    "重度控水（VWC 25% ± 3%）" if lang == "zh" else "Severe deficit (VWC 25% ± 3%)"
                )

        rows.append(
            {
                "group": label,
                "chambers": _format_chambers(assigned, lang),
                "focus": focus,
                "temp": temp,
                "rh": rh,
                "co2": co2,
                "light": light,
            }
        )
    return rows


def _render_step1(
    state: ParsedDesignState,
    free_chambers: Sequence[str],
    lang: str,
) -> str:
    has_free = len(free_chambers) > 0
    free_text = _format_chambers(free_chambers, lang) if has_free else ""
    if lang == "zh":
        ack_parts: list[str] = []
        if state.crop is not None:
            ack_parts.append(f"作物 **{state.crop.label_zh}**（{state.crop.scientific_name}）")
        if state.factors:
            ack_parts.append("研究变量 **" + "、".join(f.label_zh for f in state.factors) + "**")
        if state.duration_days is not None:
            ack_parts.append(f"周期 **{state.duration_days} 天**")
        ack = (
            f"已记录你提到的{'、'.join(ack_parts)}。\n\n"
            if ack_parts
            else "你好！我是实验设计协调助手，可以一步步带你完成多培养箱实验设计。\n\n"
        )
        if not has_free:
            return (
                f"{ack}"
                "**第一步：选择培养箱**\n"
                "当前全部培养箱均已被占用，暂无空闲培养箱可认领。\n\n"
                "你可以：\n"
                "- 等待其他实验释放培养箱，或联系管理员协调释放；\n"
                "- 也可以先告诉我计划使用的培养箱数量、作物与研究目标，"
                "我先为你起草实验设计方案草稿。\n\n"
                "> 示例回复：「先按 2 台培养箱帮我起草生菜光照强度对比方案，周期 21 天」"
            )
        return (
            f"{ack}"
            "**第一步：选择培养箱**\n"
            f"当前项目尚未认领培养箱，系统中有空闲培养箱：**{free_text}**。\n\n"
            "你可以用以下任一方式继续：\n"
            "- 直接在左侧「培养箱」列表中点击 **「认领」** 选择要使用的箱子；\n"
            "- 或先在这里告诉我打算使用几台培养箱（以及想做的作物和变量）。\n\n"
            "> 示例回复：「我打算用 2 台培养箱做生菜光照强度对比实验，周期 21 天」"
        )

    ack_parts = []
    if state.crop is not None:
        ack_parts.append(f"crop **{state.crop.label_en}** ({state.crop.scientific_name})")
    if state.factors:
        ack_parts.append("factor **" + ", ".join(f.label_en for f in state.factors) + "**")
    if state.duration_days is not None:
        ack_parts.append(f"duration **{state.duration_days} days**")
    ack = (
        f"Got it — I noted your {', '.join(ack_parts)}.\n\n"
        if ack_parts
        else "Hello! I am your experimental design Orchestrator and can guide you step by step.\n\n"
    )
    if not has_free:
        return (
            f"{ack}"
            "**Step 1: Select Growth Chambers**\n"
            "All growth chambers are currently occupied (0 free chambers available).\n\n"
            "You can either:\n"
            "- Wait for another experiment to release a chamber or coordinate with an admin, or\n"
            "- Tell me how many chambers you plan to use along with your crop and factor "
            "so I can pre-draft your experimental design.\n\n"
            '> Example reply: "Draft a 2-chamber, 21-day lettuce light intensity comparison."'
        )
    return (
        f"{ack}"
        "**Step 1: Select Growth Chambers**\n"
        f"You have not claimed any chambers yet. Currently free chambers: **{free_text}**.\n\n"
        "To continue, you can either:\n"
        "- Click **Claim** next to the chambers you want in the left Chamber Picker rail, or\n"
        "- Reply with how many chambers you plan to use "
        "(along with your crop and target factor).\n\n"
        '> Example reply: "I plan to use 2 chambers for a 21-day lettuce '
        'light intensity comparison."'
    )


def _render_step2(state: ParsedDesignState, lang: str) -> str:
    chamber_str = _format_chambers(state.planned_chambers, lang)
    n_ch = len(state.planned_chambers)
    is_claimed = bool(state.claimed_chambers)

    if lang == "zh":
        chamber_line = (
            f"已确认当前认领培养箱：**{chamber_str}**（共 {n_ch} 台）。"
            if is_claimed
            else (
                f"已按计划暂定使用 **{n_ch} 台培养箱（{chamber_str}）**"
                "（启动前记得在左栏点击「认领」锁定）。"
            )
        )
        if state.crop is None and not state.factors:
            return (
                f"{chamber_line}\n\n"
                "**第二步：确定作物与研究目标**\n"
                "请补充以下 2 项核心信息，我就能为你生成完整对照方案：\n"
                "1. **实验作物**：例如生菜、番茄、罗勒、拟南芥、梯牧草等；\n"
                "2. **核心研究变量与预期周期**：例如光照强度/光谱、温度、"
                "湿度/VPD、CO2 或灌溉策略，以及计划天数。\n\n"
                "> 示例回复：「生菜，对比光照强度 220 和 380 μmol/m²/s，周期 21 天」"
            )
        if state.crop is not None and not state.factors:
            return (
                f"{chamber_line}\n"
                f"已确认作物：**{state.crop.label_zh}**（{state.crop.scientific_name}）。\n\n"
                "**第二步：确定研究变量与周期**\n"
                "本次实验主要想对比哪项环境因子？\n"
                "- 光照强度 / 红蓝光谱（PPFD）\n"
                "- 温度 / 昼夜温差\n"
                "- 相对湿度 / VPD\n"
                "- CO2 浓度或灌溉水分策略\n\n"
                "> 示例回复：「对比光照强度（220 vs 380 μmol/m²/s），"
                f"周期 {state.crop.default_days} 天」"
            )
        # Factor(s) known, crop missing
        factor_text = "、".join(f.label_zh for f in state.factors)
        return (
            f"{chamber_line}\n"
            f"已确认研究变量：**{factor_text}**。\n\n"
            "**第二步：确定实验作物与周期**\n"
            "请问本次实验种植什么作物？"
            "（常见支持：生菜、番茄、罗勒、拟南芥、梯牧草、黄瓜、辣椒、草莓、菠菜）"
            "如果有期望周期（天/周）也可以一并告诉我。\n\n"
            "> 示例回复：「用生菜，实验周期 21 天」"
        )

    # English
    chamber_line = (
        f"Confirmed claimed chambers: **{chamber_str}** ({n_ch} total)."
        if is_claimed
        else (
            f"Planning with **{n_ch} chambers ({chamber_str})** — "
            "remember to click **Claim** in the left rail before starting."
        )
    )
    if state.crop is None and not state.factors:
        return (
            f"{chamber_line}\n\n"
            "**Step 2: Define Crop & Research Goal**\n"
            "Please share two details so I can draft your experimental design:\n"
            "1. **Crop**: e.g., lettuce, tomato, basil, arabidopsis, or timothy grass;\n"
            "2. **Primary factor & duration**: e.g., light PPFD/spectrum, temperature, "
            "humidity/VPD, CO2, or irrigation, plus expected days.\n\n"
            '> Example reply: "Lettuce comparing 220 vs 380 umol/m2/s PPFD for 21 days."'
        )
    if state.crop is not None and not state.factors:
        return (
            f"{chamber_line}\n"
            f"Confirmed crop: **{state.crop.label_en}** ({state.crop.scientific_name}).\n\n"
            "**Step 2: Choose Research Factor & Duration**\n"
            "Which environmental factor would you like to compare across chambers?\n"
            "- Light intensity or red/blue spectrum (PPFD)\n"
            "- Temperature / day-night DIF\n"
            "- Relative humidity / VPD\n"
            "- CO2 enrichment or irrigation regime\n\n"
            '> Example reply: "Compare light intensity (220 vs 380 umol/m2/s) '
            f'for {state.crop.default_days} days."'
        )
    factor_text = ", ".join(f.label_en for f in state.factors)
    return (
        f"{chamber_line}\n"
        f"Confirmed factor: **{factor_text}**.\n\n"
        "**Step 2: Choose Crop & Duration**\n"
        "Which crop will you grow? (Common options: lettuce, tomato, basil, "
        "arabidopsis, timothy grass, cucumber, pepper, strawberry, spinach.)\n\n"
        '> Example reply: "Lettuce for 21 days."'
    )


def _render_step3_draft(state: ParsedDesignState, lang: str) -> str:
    assert state.crop is not None
    crop = state.crop
    days = state.duration_days or crop.default_days
    rows = _group_rows(state, lang)
    chamber_str = _format_chambers(state.planned_chambers, lang)
    claim_note_zh = (
        ""
        if state.claimed_chambers
        else "\n> 提示：以上箱号尚未锁定，请在左栏点击「认领」后再进入正式运行。"
    )
    claim_note_en = (
        ""
        if state.claimed_chambers
        else (
            "\n> Note: These chambers are tentative — please click **Claim** "
            "in the left rail before launching."
        )
    )
    single_note_zh = (
        "\n> 提示：当前仅分配 1 台培养箱，建议再认领 1 台箱子实现同步对照，或采用多轮次序贯对照。"
        if len(state.planned_chambers) == 1
        else ""
    )
    single_note_en = (
        "\n> Note: Only 1 chamber is assigned; consider claiming a 2nd chamber "
        "for a parallel control or running sequential rounds."
        if len(state.planned_chambers) == 1
        else ""
    )

    if lang == "zh":
        factor_text = "、".join(f.label_zh for f in state.factors)
        table_lines = [
            "| 组别 | 培养箱 | 核心处理 | 温度（昼/夜） | 湿度 / VPD | CO2 | 光照（光周期） |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for row in rows:
            table_lines.append(
                f"| {row['group']} | {row['chambers']} | {row['focus']} | "
                f"{row['temp']} | {row['rh']} | {row['co2']} | {row['light']} |"
            )
        return (
            f"### {_DRAFT_MARKER_ZH}\n\n"
            f"- **实验作物**：{crop.label_zh}（{crop.scientific_name}）\n"
            f"- **研究变量**：{factor_text}\n"
            f"- **培养箱分配**：{chamber_str}（共 {len(state.planned_chambers)} 台）\n"
            f"- **预期周期**：{days} 天\n\n" + "\n".join(table_lines) + "\n\n"
            "**监测指标与采样安排**\n"
            "- 环境传感器连续采集：温度、相对湿度、VPD、CO2、PPFD、基质含水率（每 20 秒记录）。\n"
            f"- 作物表型与终点指标：{crop.endpoints_zh}"
            f"（建议第 0 / 7 / 14 / {days} 天定期测量与成像）。"
            f"{claim_note_zh}{single_note_zh}\n\n"
            "**下一步**\n"
            "如需调整参数请直接告诉我；如果对方案满意，回复 **「确认方案，交给规划助手」**，"
            "我会委派规划助手（Planner）整理正式实验草案"
            "（注：对话确认仅用于生成草案，实际启动仍需你在工作台人工审核批准）。"
        )

    factor_text = ", ".join(f.label_en for f in state.factors)
    table_lines = [
        "| Group | Chambers | Treatment Factor | Temp (Day/Night) | "
        "RH / VPD | CO2 | Light (Photoperiod) |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        table_lines.append(
            f"| {row['group']} | {row['chambers']} | {row['focus']} | "
            f"{row['temp']} | {row['rh']} | {row['co2']} | {row['light']} |"
        )
    return (
        f"### {_DRAFT_MARKER_EN}\n\n"
        f"- **Crop**: {crop.label_en} ({crop.scientific_name})\n"
        f"- **Research factor**: {factor_text}\n"
        f"- **Chambers**: {chamber_str} ({len(state.planned_chambers)} total)\n"
        f"- **Expected duration**: {days} days\n\n" + "\n".join(table_lines) + "\n\n"
        "**Monitoring & Measurements**\n"
        "- Continuous telemetry: temperature, relative humidity, VPD, CO2, "
        "PPFD, and substrate moisture.\n"
        f"- Crop endpoints: {crop.endpoints_en} (recommended on days 0, 7, 14, and {days})."
        f"{claim_note_en}{single_note_en}\n\n"
        "**Next Step**\n"
        "Tell me if you want to tweak any setpoint. When ready, reply "
        '**"Confirm and delegate to planner"** '
        "so I can hand this brief to the Planner bot to prepare a formal draft "
        "(chat confirmation only drafts the plan; hardware runs still require "
        "operator approval in the workbench)."
    )


def _planner_brief(state: ParsedDesignState, lang: str) -> str:
    assert state.crop is not None
    crop = state.crop
    days = state.duration_days or crop.default_days
    chambers = _format_chambers(state.planned_chambers, lang)
    rows = _group_rows(state, lang)
    group_bits = "; ".join(f"{r['group']} [{r['chambers']}]: {r['focus']}" for r in rows)
    if lang == "zh":
        factor_text = "、".join(f.label_zh for f in state.factors)
        return (
            f"请为 {crop.label_zh}（{crop.scientific_name}）的"
            f"「{factor_text}」对比实验整理结构化设计草案。"
            f"培养箱分配：{chambers}；周期：{days} 天；分组设置：{group_bits}；"
            f"核心终点：{crop.endpoints_zh}。请输出清晰可执行的参数摘要与人工审核检查清单。"
        )
    factor_text = ", ".join(f.label_en for f in state.factors)
    return (
        f"Prepare a structured experimental design draft for {crop.label_en} "
        f"({crop.scientific_name}) testing {factor_text}. "
        f"Chambers: {chambers}; Duration: {days} days; Groups: {group_bits}; "
        f"Endpoints: {crop.endpoints_en}. "
        "Summarize target setpoints, monitoring cadence, and operator review checkpoints."
    )


def _render_planner_summary(
    record: Mapping[str, Any],
    crops: Sequence[GuidedCropSpec],
    lang: str,
) -> str:
    goal = str(record.get("goal", "")).strip()
    state = _extract_design_state(record, crops, DEFAULT_CHAMBER_IDS)
    crop = state.crop
    days = state.duration_days or (crop.default_days if crop else 21)
    chambers = state.planned_chambers or ("CH-01", "CH-02")
    chamber_str = _format_chambers(chambers, lang)

    if crop is not None and state.factors:
        rows = _group_rows(
            ParsedDesignState(
                claimed_chambers=state.claimed_chambers,
                planned_chambers=chambers,
                planned_count=len(chambers),
                crop=crop,
                factors=state.factors,
                duration_days=days,
                awaiting_confirmation=False,
                already_delegated=False,
                user_confirmed=False,
                explicit_delegate_request=False,
                current_has_edits=False,
                is_gratitude_only=False,
                spectrum_focus=state.spectrum_focus,
                ppfd_values=state.ppfd_values,
                temp_values=state.temp_values,
                co2_values=state.co2_values,
                rh_values=state.rh_values,
            ),
            lang,
        )
    else:
        rows = []

    if lang == "zh":
        crop_line = f"{crop.label_zh}（{crop.scientific_name}）" if crop else "按任务描述指定作物"
        factor_line = (
            "、".join(f.label_zh for f in state.factors) if state.factors else "环境控制因子对比"
        )
        endpoints_line = crop.endpoints_zh if crop else "地上部生物量、冠层叶面积与健康度"
        group_lines = (
            "\n".join(
                f"- **{r['group']}（{r['chambers']}）**：{r['focus']}"
                f"｜温度 {r['temp']}｜湿度 {r['rh']}｜CO2 {r['co2']}"
                for r in rows
            )
            if rows
            else f"- **实验分组**：使用 {chamber_str} 设立对照组与处理组"
        )
        return _sanitize_operator_text(
            "### 规划助手（Planner）实验设计草案总结\n\n"
            f"- **作物**：{crop_line}\n"
            f"- **核心变量**：{factor_line}\n"
            f"- **培养箱与周期**：{chamber_str}，预计 {days} 天\n\n"
            "**分组参数摘要**\n"
            f"{group_lines}\n\n"
            "**质量与安全检查要点**\n"
            "- 连续环境传感记录每 20 秒采样，开启异常断流与超限保护。\n"
            f"- 表型与人工测量（{endpoints_line}）建议按周记录并同步多模态成像。\n"
            "- 下一步：请在工作台保存协议并开启第 1 轮次后，"
            "由规划助手提交正式运行单供你人工审核与批准。"
        )

    crop_line = f"{crop.label_en} ({crop.scientific_name})" if crop else "Crop specified in brief"
    factor_line = (
        ", ".join(f.label_en for f in state.factors)
        if state.factors
        else "Environmental factor comparison"
    )
    endpoints_line = crop.endpoints_en if crop else "shoot biomass, canopy leaf area, and vigor"
    group_lines = (
        "\n".join(
            f"- **{r['group']} ({r['chambers']})**: {r['focus']} "
            f"| Temp {r['temp']} | RH {r['rh']} | CO2 {r['co2']}"
            for r in rows
        )
        if rows
        else f"- **Groups**: Control vs treatment across {chamber_str}"
    )
    brief_note = (
        "" if crop is not None else f"\n- **Brief focus**: {_sanitize_operator_text(goal[:160])}"
    )
    return _sanitize_operator_text(
        "### Experimental Design Draft Summary (Planner)\n\n"
        f"- **Crop**: {crop_line}\n"
        f"- **Primary factor**: {factor_line}\n"
        f"- **Chambers & cycle**: {chamber_str}, {days} days{brief_note}\n\n"
        "**Group Setpoint Summary**\n"
        f"{group_lines}\n\n"
        "**Quality & Safety Checkpoints**\n"
        "- Continuous 20-second telemetry logging with out-of-bounds protection active.\n"
        f"- Phenotyping & manual measurements ({endpoints_line}) "
        "scheduled weekly alongside canopy imaging.\n"
        "- Next step: Save the protocol and open Round 1 in the workbench so Planner "
        "can file a formal run sheet for your review and approval."
    )


def _extract_followup_outcome(goal: str) -> str:
    marker = "\nOutcome: "
    idx = goal.find(marker)
    if idx < 0:
        return ""
    body = goal[idx + len(marker) :]
    end_marker = "\nTell the user"
    end_idx = body.find(end_marker)
    if end_idx >= 0:
        body = body[:end_idx]
    for prefix in (
        "ended without saving a run sheet draft: ",
        "ended without saving a run sheet draft:",
    ):
        if body.startswith(prefix):
            body = body[len(prefix) :]
    return _sanitize_operator_text(body)


def _render_followup_reply(goal: str, lang: str) -> str:
    outcome = _extract_followup_outcome(goal)
    # Keep a concise digest of the planner's summary without duplicating headers verbatim.
    digest_lines = [
        line.strip()
        for line in outcome.splitlines()
        if line.strip() and not line.strip().startswith("###")
    ][:6]
    digest = "\n".join(digest_lines)

    if lang == "zh":
        summary_block = f"\n\n{digest}\n" if digest else "\n"
        return _sanitize_operator_text(
            "规划助手（Planner）已完成实验设计草案整理，关键内容如下："
            f"{summary_block}\n"
            "**下一步建议**：\n"
            "1. 检查上方培养箱分配与目标参数，如有微调可以直接在对话里告诉我；\n"
            "2. 确认无误后在工作台保存实验协议并创建第 1 轮次，审核通过运行单后再启动实验。"
        )
    summary_block = f"\n\n{digest}\n" if digest else "\n"
    return _sanitize_operator_text(
        "The Planner bot has finished preparing your experimental design draft. Key highlights:"
        f"{summary_block}\n"
        "**Next steps**:\n"
        "1. Review the chamber assignments and target setpoints above — "
        "tell me if you want any adjustments.\n"
        "2. When ready, save the protocol and open Round 1 in the workbench, "
        "then review and approve the run sheet before starting."
    )


class GuidedDesignModelClient:
    """Offline interactive ``ModelClient`` guiding multi-chamber experimental design.

    Implements ``ModelClient.create(...) -> ModelReply`` and operates strictly inside DiAGRI's
    real ``Dispatcher`` / ``BuiltinToolLoopHarness`` / ``ToolGateway`` boundary.
    """

    def __init__(
        self,
        *,
        free_chambers_provider: FreeChambersProvider | None = None,
        crops: Sequence[Any] | None = None,
    ) -> None:
        self._free_chambers_provider: FreeChambersProvider = (
            free_chambers_provider
            if free_chambers_provider is not None
            else (lambda: DEFAULT_CHAMBER_IDS)
        )
        self._crops = _coerce_crops(crops)
        self._call_counter = 0

    def _free_chambers(self) -> tuple[str, ...]:
        try:
            raw = self._free_chambers_provider()
            return tuple(dict.fromkeys(str(c) for c in raw if str(c).strip()))
        except Exception:
            return DEFAULT_CHAMBER_IDS

    def _next_call_id(self, prefix: str) -> str:
        self._call_counter += 1
        return f"{prefix}_{self._call_counter}"

    async def create(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[dict],
        tools: Sequence[dict],
        max_tokens: int,
        effort: str,
    ) -> ModelReply:
        del model, max_tokens, effort
        tool_names = {str(t.get("name", "")) for t in tools if isinstance(t, Mapping)}
        role = _detect_role(system, tool_names)
        record = _parse_task_record(messages)
        tool_results = _latest_tool_results(messages)

        trigger = str(record.get("trigger_event_id", ""))
        is_followup = trigger.startswith("followup:")
        goal = str(record.get("goal", "")).strip()
        record_lang = str(record.get("language", "en"))

        # Pick response language: follow user's latest message language except for English system
        # follow-up wrappers, where we check record_lang and prior user messages.
        if is_followup:
            history = (
                record.get("conversation") if isinstance(record.get("conversation"), list) else []
            )
            last_user_msg = next(
                (
                    str(item.get("text", ""))
                    for item in reversed(history)
                    if isinstance(item, Mapping) and item.get("role") == "user"
                ),
                "",
            )
            lang = _detect_language(last_user_msg, fallback=record_lang)
        else:
            lang = _detect_language(goal, fallback=record_lang)

        if role == "guide_advisor":
            return self._handle_guide_advisor(goal, lang)
        if role == "planner":
            return self._handle_planner(record, tool_names, tool_results, lang)
        if role != "orchestrator":
            return self._handle_other_role(role, lang)
        return self._handle_orchestrator(record, tool_names, tool_results, is_followup, lang)

    def _handle_guide_advisor(self, prompt: str, lang: str) -> ModelReply:
        """Fulfill the Protocol Guide ``draft`` tool contract if invoked directly."""
        crop = _match_crop(prompt, self._crops) or self._crops[0]
        hypothesis = (
            f"调整环境处理条件将显著影响 {crop.label_zh} 的冠层生长与生物量积累。"
            if lang == "zh"
            else (
                f"Adjusting the target environmental treatment will measurably affect "
                f"{crop.label_en} canopy growth and biomass accumulation."
            )
        )
        call = ToolCall(
            id=self._next_call_id("call_draft"),
            name="draft",
            input={
                "hypothesis": hypothesis,
                "crop": {
                    "scientific_names": [crop.scientific_name],
                    "reason": (
                        f"基于问题内容匹配作物 {crop.label_zh}。"
                        if lang == "zh"
                        else f"Matched crop {crop.label_en} from the experiment question."
                    ),
                },
                "treatments": None,
                "measures": None,
                "analysis": {
                    "method": "paired_block",
                    "target_effect": 0.15,
                    "exclusion_rules": [],
                    "reason": (
                        "采用配对区组比较控制批次间变异。"
                        if lang == "zh"
                        else "Use paired blocks to control batch-to-batch variation."
                    ),
                },
                "scale": {
                    "layout": "tents",
                    "unit_count": 2,
                    "stages": ["vegetative"],
                    "sd": None,
                    "sd_basis": None,
                    "reason": (
                        "先以两箱试运行规模验证效应量与离散度。"
                        if lang == "zh"
                        else "Start with a 2-chamber pilot to estimate effect size and variance."
                    ),
                },
            },
        )
        return ModelReply(
            stop_reason="tool_use",
            text="",
            tool_calls=(call,),
            content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}],
            input_tokens=110,
            output_tokens=120,
        )

    def _handle_planner(
        self,
        record: Mapping[str, Any],
        tool_names: set[str],
        tool_results: Sequence[Mapping[str, Any]],
        lang: str,
    ) -> ModelReply:
        # Turn 1: optionally run one real read-only tool through ToolGateway before summarizing.
        if not tool_results and "list_project_rounds" in tool_names:
            call = ToolCall(
                id=self._next_call_id("call_rounds"),
                name="list_project_rounds",
                input={},
            )
            aside = (
                "正在查看当前项目的轮次记录并整理实验设计草案…"
                if lang == "zh"
                else "Checking existing project rounds before preparing the experimental draft..."
            )
            return ModelReply(
                stop_reason="tool_use",
                text=aside,
                tool_calls=(call,),
                content=[
                    {"type": "text", "text": aside},
                    {"type": "tool_use", "id": call.id, "name": call.name, "input": call.input},
                ],
                input_tokens=90,
                output_tokens=45,
            )

        summary = _render_planner_summary(record, self._crops, lang)
        return ModelReply(
            stop_reason="end_turn",
            text=summary,
            content=[{"type": "text", "text": summary}],
            input_tokens=140,
            output_tokens=180,
        )

    def _handle_other_role(self, role: str, lang: str) -> ModelReply:
        role_display = role.replace("_", " ")
        text = (
            f"本地引导模式已收到来自 {role_display} 的任务，"
            "当前无需自动执行设备写入，请在工作台查看详情。"
            if lang == "zh"
            else (
                f"Local guided mode received a {role_display} task; "
                "no automated hardware write is required. Please review details in the workbench."
            )
        )
        safe = _sanitize_operator_text(text)
        return ModelReply(
            stop_reason="end_turn",
            text=safe,
            content=[{"type": "text", "text": safe}],
            input_tokens=60,
            output_tokens=40,
        )

    def _handle_orchestrator(
        self,
        record: Mapping[str, Any],
        tool_names: set[str],
        tool_results: Sequence[Mapping[str, Any]],
        is_followup: bool,
        lang: str,
    ) -> ModelReply:
        goal = str(record.get("goal", "")).strip()

        # Turn 2 after calling delegate_task
        if tool_results:
            had_error = any(bool(r.get("is_error")) for r in tool_results)
            if not had_error:
                reply_text = (
                    "已将确认后的实验方案正式委派给规划助手（Planner），"
                    "稍后规划草案总结将自动返回到本对话中。"
                    if lang == "zh"
                    else (
                        "Your confirmed experimental brief has been delegated to the "
                        "Planner bot. Its draft summary will appear here shortly."
                    )
                )
            else:
                reply_text = (
                    "暂时无法自动委派给规划助手，但上方实验设计草案已可直接参考；"
                    "你可以先在工作台保存协议或稍后再试。"
                    if lang == "zh"
                    else (
                        "I could not delegate to the Planner bot right now, "
                        "but the structured draft above is ready to use directly in the workbench."
                    )
                )
            safe = _sanitize_operator_text(reply_text)
            return ModelReply(
                stop_reason="end_turn",
                text=safe,
                content=[{"type": "text", "text": safe}],
                input_tokens=100,
                output_tokens=60,
            )

        # Post-delegation follow-up from Dispatcher
        if is_followup:
            reply_text = _render_followup_reply(goal, lang)
            return ModelReply(
                stop_reason="end_turn",
                text=reply_text,
                content=[{"type": "text", "text": reply_text}],
                input_tokens=120,
                output_tokens=110,
            )

        free_chambers = self._free_chambers()
        state = _extract_design_state(record, self._crops, free_chambers)

        # Polite acknowledgement after delegation already completed -> concise reply, no duplicate
        if state.already_delegated and state.is_gratitude_only and not state.current_has_edits:
            ack_text = (
                "不客气！规划草案已整理好，随时告诉我需要调整的参数或新的实验想法。"
                if lang == "zh"
                else (
                    "You are welcome! Your design draft is ready — let me know anytime "
                    "if you want to tweak parameters or start another trial."
                )
            )
            safe = _sanitize_operator_text(ack_text)
            return ModelReply(
                stop_reason="end_turn",
                text=safe,
                content=[{"type": "text", "text": safe}],
                input_tokens=60,
                output_tokens=40,
            )

        # Step 3b: Operator confirmed pending draft (without parameter edits) -> delegate_task
        ready_for_draft = (
            bool(state.planned_chambers) and state.crop is not None and bool(state.factors)
        )
        should_delegate = (
            ready_for_draft
            and "delegate_task" in tool_names
            and not state.current_has_edits
            and (
                (state.awaiting_confirmation and state.user_confirmed)
                or state.explicit_delegate_request
            )
        )
        if should_delegate:
            project_id = str(record.get("project_id", ""))
            task_id = str(record.get("task_id", ""))
            correlation_id = str(record.get("correlation_id", "") or task_id)
            if project_id and task_id:
                brief = _planner_brief(state, lang)
                call = ToolCall(
                    id=self._next_call_id("call_delegate"),
                    name="delegate_task",
                    input={
                        "project_id": project_id,
                        "to_role": "planner",
                        "goal": brief,
                        "budget": {"max_calls": 6, "max_cost": 1.0},
                        "trigger_event_id": f"guided-plan-{task_id}",
                        "correlation_id": correlation_id,
                        "constraints": [
                            "Keep operator-facing text clear and free of internal IDs or raw JSON.",
                            "Include control vs treatment targets and operator review checkpoints.",
                        ],
                        "expected_artifacts": ["Experimental design draft summary"],
                        "parent_task_id": task_id,
                    },
                )
                aside = (
                    "收到确认！正在将实验设计方案委派给规划助手（Planner）整理正式草案…"
                    if lang == "zh"
                    else (
                        "Confirmed! Delegating your experimental design brief to the Planner bot..."
                    )
                )
                return ModelReply(
                    stop_reason="tool_use",
                    text=aside,
                    tool_calls=(call,),
                    content=[
                        {"type": "text", "text": aside},
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": call.input,
                        },
                    ],
                    input_tokens=110,
                    output_tokens=75,
                )

        # Step 1: No claimed chambers AND no planned chamber count/list yet
        if not state.planned_chambers:
            text = _sanitize_operator_text(_render_step1(state, free_chambers, lang))
            return ModelReply(
                stop_reason="end_turn",
                text=text,
                content=[{"type": "text", "text": text}],
                input_tokens=90,
                output_tokens=110,
            )

        # Step 2: Chambers known, crop or factor still missing
        if state.crop is None or not state.factors:
            text = _sanitize_operator_text(_render_step2(state, lang))
            return ModelReply(
                stop_reason="end_turn",
                text=text,
                content=[{"type": "text", "text": text}],
                input_tokens=100,
                output_tokens=120,
            )

        # Step 3a: All core inputs present -> output structured experimental design draft
        text = _sanitize_operator_text(_render_step3_draft(state, lang))
        return ModelReply(
            stop_reason="end_turn",
            text=text,
            content=[{"type": "text", "text": text}],
            input_tokens=130,
            output_tokens=220,
        )


__all__ = [
    "DEFAULT_GUIDED_CROPS",
    "FACTORS",
    "FactorSpec",
    "FreeChambersProvider",
    "GuidedCropSpec",
    "GuidedDesignModelClient",
]
