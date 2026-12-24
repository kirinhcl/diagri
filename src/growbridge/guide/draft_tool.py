"""The one ``draft`` tool the guide offers a model, and the reading of what it sends back.

The model proposes a whole setup at once; each step's block is checked on its own by the rules
the step-by-step route applies (``parse_answer``, ``answer_problems``), so one bad block never
costs the others. Fields the model must not give (a taxon id, a seed, allocations) are not read.
Nothing here calls a model, the network or the database."""

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from growbridge.archive.models import Channel, Model
from growbridge.guide.ncbi import MAX_NAME_LENGTH, MAX_NAMES, ScientificName
from growbridge.guide.options import DEFAULT_ANALYSIS, DEFAULT_EXPERIMENTAL_UNIT
from growbridge.guide.steps import (
    MAX_BLOCKS,
    MAX_ROUNDS,
    MAX_UNITS,
    PILOT_COUNT,
    StepId,
    answer_problems,
    parse_answer,
)
from growbridge.planning.design import estimate_sample_size
from growbridge.vocab.catalog import MEASURES, QUANTITIES, Catalog
from growbridge.vocab.proposal_checks import ENTRY_FIELDS, proposal_problems

TOOL_NAME = "draft"
GAP_CHARS = 200
REASON_CHARS = 500
DROPPED_CHARS = 500
DROPPED_ID_CHARS = 64  # what is kept of a dropped entry's id (a valid id is shorter)
RAW_CHARS = 4000  # what is kept of the model's own input, for tracing a failure
LEFT_OUT = "the draft left this block out"
NO_HYPOTHESIS = "the draft has no hypothesis"
BLANK_GAP = "the draft gave a gap without saying what is missing"

MAX_DRAFTED_ENTRIES = 3
EntryKind = Literal["manual", "factor"]
_TEXT_ENTRY_FIELDS = ("id", "label_en", "label_zh", "quantity", "unit", "method")
_NUMBER_ENTRY_FIELDS = ("min", "max")

DRAFTED: tuple[StepId, ...] = ("question", "treatments", "measures", "analysis", "scale")

_NULLABLE_REASON = {"type": "string", "description": "One or two sentences on why."}
_GAP = {
    "type": "object",
    "description": "Use instead of an answer when the catalog cannot express what is wanted.",
    "properties": {
        "gap": {
            "type": "object",
            "properties": {"wanted": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["wanted", "reason"],
        }
    },
    "required": ["gap"],
}


# the pump is left out: a run sheet may not start it automatically (planning/validate.py
# ``pump_action``), so a pump factor could never be applied
_APPLIES_CHANNELS = [c.value for c in Channel if c is not Channel.PUMP]
_APPLIES_PROPERTIES = {
    "applies_channel": {"type": "string", "enum": _APPLIES_CHANNELS},
    "applies_measure": {"type": "string", "enum": list(MEASURES)},
}


def _entry_gap(description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "description": "Use instead of an answer when the catalog cannot express what is wanted.",
        "properties": {
            "gap": {
                "type": "object",
                "properties": {
                    "wanted": {"type": "string"},
                    "reason": {"type": "string"},
                    "entries": {
                        "type": "array",
                        "maxItems": MAX_DRAFTED_ENTRIES,
                        "description": description,
                        "items": {
                            "type": "object",
                            "properties": properties,
                            "required": required,
                        },
                    },
                },
                "required": ["wanted", "reason"],
            }
        },
        "required": ["gap"],
    }


_ENTRY_PROPERTIES = {
    "id": {"type": "string"},
    "label_en": {"type": "string"},
    "label_zh": {"type": "string"},
    "quantity": {"type": "string", "enum": sorted(QUANTITIES)},
    "unit": {"type": "string"},
    "method": {"type": "string"},
    "min": {"type": ["number", "null"]},
    "max": {"type": ["number", "null"]},
}
_MEASURES_GAP = _entry_gap(
    "Drafts of the missing manual variables.", _ENTRY_PROPERTIES, list(_TEXT_ENTRY_FIELDS)
)
_TREATMENTS_GAP = _entry_gap(
    "Drafts of the missing treatment factors, each with the device channel and measure that "
    "apply it.",
    {**_ENTRY_PROPERTIES, **_APPLIES_PROPERTIES},
    [name for name in (*_TEXT_ENTRY_FIELDS, *_APPLIES_PROPERTIES) if name != "method"],
)


def _block(description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "description": description,
        "anyOf": [
            {"type": "object", "properties": properties, "required": required},
            {"type": "null"},
        ],
    }


def _with_gap(block: dict[str, Any], gap: dict[str, Any] = _GAP) -> dict[str, Any]:
    return {
        "description": block["description"],
        "anyOf": [*block["anyOf"][:1], gap, {"type": "null"}],
    }


_TREATMENTS = _block(
    "Two or more treatments, each a combination of catalog factors, and which one is the control.",
    {
        "treatments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "factors": {
                        "type": "object",
                        "description": "Catalog factor id (see context) to a number.",
                        "additionalProperties": {"type": "number"},
                    },
                },
                "required": ["id", "name", "factors"],
            },
        },
        "control_treatment_id": {"type": "string"},
        "reason": _NULLABLE_REASON,
    },
    ["treatments", "control_treatment_id", "reason"],
)
_MEASURES = _block(
    "Variables from the catalog given in the context, and which one is the primary endpoint.",
    {
        "variables": {"type": "array", "items": {"type": "string"}},
        "primary_endpoint": {"type": "string"},
        "reason": _NULLABLE_REASON,
    },
    ["variables", "primary_endpoint", "reason"],
)

DRAFT_TOOL: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Propose a draft of the whole experiment setup for the researcher to review. "
        "Give every block you can; use null for a block you cannot propose."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "hypothesis": {"type": "string"},
            "crop": _block(
                "The crop, by scientific name only.",
                {
                    "scientific_names": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": MAX_NAME_LENGTH},
                        "minItems": 1,
                        "maxItems": MAX_NAMES,
                    },
                    "cultivar": {"type": "string"},
                    "batch": {"type": "string"},
                    "reason": _NULLABLE_REASON,
                },
                ["scientific_names"],
            ),
            "treatments": _with_gap(_TREATMENTS, _TREATMENTS_GAP),
            "measures": _with_gap(_MEASURES, _MEASURES_GAP),
            "analysis": _block(
                "How the treatments are compared.",
                {
                    "method": {"type": "string", "enum": ["paired_block", "two_group"]},
                    "target_effect": {"type": "number"},
                    "exclusion_rules": {"type": "array", "items": {"type": "string"}},
                    "reason": _NULLABLE_REASON,
                },
                ["method", "target_effect", "reason"],
            ),
            "scale": _block(
                "The size of the experiment. Units are named and the blocks or rounds counted by "
                "the program: from `sd` and the analysis's target effect, or as a pilot when "
                "`sd` is null.",
                {
                    "layout": {"type": "string", "enum": ["series", "tents"]},
                    "unit_count": {
                        "type": ["integer", "null"],
                        "minimum": 1,
                        "maximum": MAX_UNITS,
                    },
                    "stages": {"type": "array", "items": {"type": "string"}},
                    "sd": {
                        "type": ["number", "null"],
                        "exclusiveMinimum": 0,
                        "description": (
                            "Your estimate of a standard deviation of the primary endpoint, in "
                            "its unit. In `series`: for `paired_block`, of the difference between "
                            "two treatments within a block; for `two_group`, of the values of "
                            "whole rounds under the same treatment. In `tents`, from round to "
                            "round: for `paired_block`, of the difference between one tent of "
                            "each of two treatments in the same round (null when you only know "
                            "how much whole rounds differ); for `two_group`, of the value of one "
                            "tent under the same treatment. Always for one tent per treatment, "
                            "never smaller because `unit_count` is larger; never between plants "
                            "inside one tent. Null when you cannot estimate it."
                        ),
                    },
                    "sd_basis": {
                        "type": ["string", "null"],
                        "description": "One sentence on where the estimate comes from.",
                    },
                    "reason": _NULLABLE_REASON,
                },
                ["layout", "stages", "sd", "reason"],
            ),
        },
        "required": ["hypothesis"],
    },
}


class ScaleSizing(Model):
    """How the program sized a drafted scale: from the standard deviation the model estimated and
    the analysis's target effect by ``scale_estimate``, or as a pilot when either is missing.
    ``sd`` is the model's own value; ``count`` is the blocks of a series or the rounds of tents."""

    sd: float | None = None
    sd_basis: str = ""
    effect: float | None = None
    design: Literal["paired_block", "two_group"] | None = None
    count: int
    pilot: bool


class DraftBlock(Model):
    answer: dict[str, Any] | None = None
    reason: str = ""
    gap: str | None = None
    dropped: str | None = None
    unverified: tuple[str, ...] = ()
    kept: bool = False
    option_ids: tuple[str, ...] = ()
    raw: Any = None  # a dropped block: what the model sent for it, bounded (``bounded_raw``)
    entries: tuple[dict[str, Any], ...] = ()  # a measures gap: checked catalog entry drafts
    entries_dropped: tuple[dict[str, str], ...] = ()  # each {"id", "problem"}
    sizing: ScaleSizing | None = None  # a drafted scale only


class CropDraft(Model):
    """The crop a draft names: each name within the bound a lookup by hand has, since names
    NCBI cannot confirm are recorded as they are (``DraftBlock.unverified``)."""

    scientific_names: tuple[ScientificName, ...] = Field(min_length=1, max_length=MAX_NAMES)
    cultivar: str = ""
    batch: str = ""
    reason: str = ""


class _Raw(BaseModel):
    """What the model sends; anything it adds beyond these fields is dropped."""

    model_config = ConfigDict(frozen=True, extra="ignore")


class _Gap(_Raw):
    wanted: str
    reason: str = ""
    entries: Any = ()  # read item by item in ``_gap_block``; one bad entry drops only itself


class _RawCrop(_Raw):
    scientific_names: tuple[ScientificName, ...] = Field(min_length=1, max_length=MAX_NAMES)
    cultivar: str = ""
    batch: str = ""
    reason: str = ""


class _RawTreatment(_Raw):
    id: str
    name: str
    description: str = ""
    factors: dict[str, float] = Field(default_factory=dict)


class _RawTreatments(_Raw):
    treatments: tuple[_RawTreatment, ...] = ()
    control_treatment_id: str = ""
    reason: str = ""
    gap: _Gap | None = None


class _RawMeasures(_Raw):
    variables: tuple[str, ...] = ()
    primary_endpoint: str = ""
    reason: str = ""
    gap: _Gap | None = None


class _RawAnalysis(_Raw):
    method: Literal["paired_block", "two_group"]
    target_effect: float
    exclusion_rules: tuple[str, ...] = ()
    reason: str = ""


class _RawScale(_Raw):
    """Counts the model gives are not read: the program sizes the scale (``_sizing``)."""

    layout: Literal["series", "tents"]
    unit_count: int | None = None
    stages: tuple[str, ...] = ()
    sd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    sd_basis: str | None = None
    reason: str = ""


def _cut(text: str, limit: int) -> str:
    return text[:limit]


def bounded_raw(value: Any) -> Any:
    """What the model sent, kept to trace a failure: as it came while its JSON text is at most
    ``RAW_CHARS`` long, else that text cut to ``RAW_CHARS``."""
    text = json.dumps(value, ensure_ascii=False)
    return value if len(text) <= RAW_CHARS else text[:RAW_CHARS]


def with_raw(block: DraftBlock, raw: Any) -> DraftBlock:
    """A dropped block with what the model sent for it, bounded, to trace why it was dropped;
    any other block as it is."""
    if block.dropped is None or raw is None:
        return block
    return block.model_copy(update={"raw": bounded_raw(raw)})


def _checked(
    step: StepId, answer: dict[str, Any], reason: str, catalog: Catalog, declared: frozenset[str]
) -> DraftBlock:
    """The answer through the step's own parse and problems; a failure drops only this block."""
    try:
        parsed = parse_answer(step, answer)
        problems = answer_problems(step, parsed, catalog, declared)
    except ValueError as exc:
        return DraftBlock(dropped=_cut(str(exc), DROPPED_CHARS))
    if problems:
        return DraftBlock(dropped=_cut("; ".join(problems), DROPPED_CHARS))
    return DraftBlock(answer=parsed.model_dump(mode="json"), reason=_cut(reason, REASON_CHARS))


def _entry_type_problem(item: Any) -> str | None:
    """The first wrong type in a drafted entry, as ``field: code``, or None."""
    if not isinstance(item, dict):
        return "entry: not_an_object"
    for name in _TEXT_ENTRY_FIELDS:
        if name in item and not isinstance(item[name], str):
            return f"{name}: wrong_type"
    for name in _NUMBER_ENTRY_FIELDS:
        value = item.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int | float)):
            return f"{name}: wrong_type"
    return None


def _kind_problem(item: dict[str, Any], kind: EntryKind) -> str | None:
    """A drafted entry may leave out its kind or give the one its gap drafts; a factor in a
    measures gap is dropped with the code ``proposal_problems`` uses, any other kind as not
    allowed."""
    given = item.get("kind")
    given = given.strip() if isinstance(given, str) else given
    if given is None or given == kind:
        return None
    return "kind: factor_deferred" if given == "factor" else "kind: kind_not_allowed"


def _own_fields(item: dict[str, Any], kind: EntryKind) -> dict[str, Any]:
    """The entry without fields its gap's schema does not define: manual entries have no
    ``applies_*``."""
    if kind == "factor":
        return dict(item)
    return {k: v for k, v in item.items() if k not in _APPLIES_PROPERTIES}


def _read_entries(
    raw: Any, catalog: Catalog, kind: EntryKind
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, str], ...]]:
    """The entries of a measures (manual) or treatments (factor) gap that pass the proposal
    checks, and why each other was dropped."""
    if raw is None or (isinstance(raw, tuple) and not raw):
        return (), ()
    if not isinstance(raw, list | tuple):
        return (), ({"id": "", "problem": "entries: not_a_list"},)
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        entry_id = item.get("id", "") if isinstance(item, dict) else ""
        entry_id = _cut(entry_id.strip(), DROPPED_ID_CHARS) if isinstance(entry_id, str) else ""
        problem = _entry_type_problem(item)
        if problem is None and len(kept) >= MAX_DRAFTED_ENTRIES:
            problem = "too_many"
        if problem is None and entry_id in seen:
            problem = "id: duplicate"
        if problem is None:
            problem = _kind_problem(item, kind)
        if problem is None:
            fields = {**_own_fields(item, kind), "kind": kind}
            found = proposal_problems(fields, catalog)
            if found:
                problem = f"{found[0].field}: {found[0].code}"
        if problem is not None:
            dropped.append({"id": entry_id, "problem": problem})
            continue
        seen.add(entry_id)
        kept.append(
            {
                name: fields[name].strip()
                if isinstance(fields.get(name), str)
                else fields.get(name)
                for name in ENTRY_FIELDS
                if name in fields
            }
        )
    return tuple(kept), tuple(dropped)


def _gap_block(gap: _Gap, catalog: Catalog | None = None, kind: EntryKind = "manual") -> DraftBlock:
    """A gap says what the catalog lacks; one that does not would leave a silently empty block.
    Given a ``catalog`` (measures and treatments only), it also keeps the entry drafts that pass."""
    if not gap.wanted.strip():
        return DraftBlock(dropped=BLANK_GAP)
    entries, dropped = (
        _read_entries(gap.entries, catalog, kind) if catalog is not None else ((), ())
    )
    return DraftBlock(
        gap=_cut(gap.wanted, GAP_CHARS),
        reason=_cut(gap.reason, REASON_CHARS),
        entries=entries,
        entries_dropped=dropped,
    )


def _treatments(raw: Any, catalog: Catalog, declared: frozenset[str]) -> DraftBlock:
    read = _RawTreatments.model_validate(raw)
    if read.gap is not None:
        return _gap_block(read.gap, catalog, "factor")
    answer = {
        "treatments": [t.model_dump() for t in read.treatments],
        "control_treatment_id": read.control_treatment_id,
    }
    return _checked("treatments", answer, read.reason, catalog, declared)


def _catalog_order(ids: Sequence[str], catalog: Catalog) -> tuple[str, ...]:
    """``ids`` once each, in the catalog's order, as the measures card posts its ticked boxes, so
    a drafted answer confirmed unchanged equals what the card sends. Ids the catalog lacks follow
    in their own order; the step's checks refuse them."""
    rank = {variable.id: n for n, variable in enumerate(catalog.variables)}
    return tuple(sorted(dict.fromkeys(ids), key=lambda i: rank.get(i, len(rank))))


def _measures(raw: Any, catalog: Catalog, declared: frozenset[str]) -> DraftBlock:
    read = _RawMeasures.model_validate(raw)
    if read.gap is not None:
        return _gap_block(read.gap, catalog)
    variables = _catalog_order(read.variables, catalog)
    answer = {"variables": variables, "primary_endpoint": read.primary_endpoint}
    return _checked("measures", answer, read.reason, catalog, declared)


def _analysis(raw: Any, catalog: Catalog, declared: frozenset[str]) -> DraftBlock:
    read = _RawAnalysis.model_validate(raw)
    answer = {
        "method": read.method,
        "target_effect": read.target_effect,
        "exclusion_rules": read.exclusion_rules,
        **DEFAULT_ANALYSIS,
    }
    return _checked("analysis", answer, read.reason, catalog, declared)


def _units(layout: str, unit_count: int | None) -> tuple[str, ...]:
    if layout == "series":
        return ("tent-1",)
    count = 1 if unit_count is None else unit_count
    if not 1 <= count <= MAX_UNITS:
        raise ValueError(f"unit_count must be at least 1 and at most {MAX_UNITS}")
    return tuple(f"tent-{n}" for n in range(1, count + 1))


def scale_estimate(
    layout: Literal["series", "tents"],
    effect: float,
    sd: float,
    design: Literal["paired_block", "two_group"],
) -> tuple[int, int]:
    """The blocks of a series or the rounds of tents, and the most the guide composes. Both count
    the same way; the layout decides only the limit. The draft and the scale editor's helper both
    count here, so they give the same number."""
    limit = MAX_ROUNDS if layout == "tents" else MAX_BLOCKS
    return estimate_sample_size(effect, sd, design=design), limit


def _sizing(read: _RawScale, analysis: Mapping[str, Any] | None) -> ScaleSizing:
    """The blocks (series) or rounds (tents) of a drafted scale, counted by the program from the
    model's standard deviation and the analysis's target effect (``scale_estimate``), or a pilot
    when either is missing. ``ValueError`` when the numbers give no estimate or one larger than
    the guide composes."""
    effect = None if analysis is None else analysis.get("target_effect")
    design = None if analysis is None else analysis.get("method")
    known = {"sd": read.sd, "sd_basis": _cut(read.sd_basis or "", REASON_CHARS)}
    known.update(effect=effect, design=design)
    if read.sd is None or effect is None or design is None:
        return ScaleSizing(**known, count=PILOT_COUNT, pilot=True)
    try:
        # The estimate is two-sided, so the direction of the effect does not change it.
        count, most = scale_estimate(read.layout, abs(effect), read.sd, design)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"no sample size for these numbers: {exc}") from None
    if count > most:
        name = "blocks" if read.layout == "series" else "rounds"
        raise ValueError(
            f"the estimate is {count} {name}, more than the guide allows ({most}): check that "
            "the target effect and the standard deviation are in the same unit"
        )
    return ScaleSizing(**known, count=count, pilot=False)


def _even_tents(units: tuple[str, ...], treatments: int | None) -> None:
    """``ValueError`` when tents side by side cannot hold every treatment equally often in a
    round, the check the sheet makes when it is saved (``randomize_tents``). Not checked without
    a count."""
    if treatments and len(units) % treatments != 0:
        raise ValueError(
            f"tents side by side must be a multiple of the {treatments} treatments, not "
            f"{len(units)}; with one tent, run the treatments in series"
        )


def _scale(
    raw: Any,
    catalog: Catalog,
    declared: frozenset[str],
    analysis: Mapping[str, Any] | None,
    treatments: int | None = None,
) -> DraftBlock:
    read = _RawScale.model_validate(raw)
    sizing = _sizing(read, analysis)
    series = read.layout == "series"
    units = _units(read.layout, read.unit_count)
    if not series:
        _even_tents(units, treatments)
    answer = {
        "layout": read.layout,
        "units": units,
        "blocks": sizing.count if series else None,
        "rounds": None if series else sizing.count,
        "stages": read.stages,
        "experimental_unit": DEFAULT_EXPERIMENTAL_UNIT,
    }
    block = _checked("scale", answer, read.reason, catalog, declared)
    return block if block.answer is None else block.model_copy(update={"sizing": sizing})


_READERS: Mapping[StepId, Callable[[Any, Catalog, frozenset[str]], DraftBlock]] = {
    "treatments": _treatments,
    "measures": _measures,
    "analysis": _analysis,
}


def _read_block(
    step: StepId,
    raw: Any,
    catalog: Catalog,
    declared: frozenset[str],
    analysis: Mapping[str, Any] | None = None,
    treatments: int | None = None,
) -> DraftBlock:
    """One drafted block; ``analysis`` is the answer the scale is sized from and ``treatments``
    the number of treatments its tents are checked against."""
    if raw is None:
        return DraftBlock(dropped=LEFT_OUT)
    try:
        if step == "scale":
            return _scale(raw, catalog, declared, analysis, treatments)
        return _READERS[step](raw, catalog, declared)
    except ValueError as exc:
        return DraftBlock(dropped=_cut(str(exc), DROPPED_CHARS))


def _question(raw: Mapping[str, Any], question: str, hypothesis: str, kept: bool) -> DraftBlock:
    if kept or hypothesis.strip():
        return DraftBlock(kept=True)
    text = raw.get("hypothesis")
    if not isinstance(text, str) or not text.strip():
        return DraftBlock(dropped=NO_HYPOTHESIS)
    answer = {"question": question, "hypothesis": text}
    try:
        parsed = parse_answer("question", answer)
    except ValueError as exc:
        return DraftBlock(dropped=_cut(str(exc), DROPPED_CHARS))
    return DraftBlock(answer=parsed.model_dump(mode="json"))


def _read_crop(raw: Any) -> CropDraft | None:
    try:
        read = _RawCrop.model_validate(raw)
    except ValueError:
        return None
    return CropDraft(
        scientific_names=read.scientific_names,
        cultivar=read.cultivar,
        batch=read.batch,
        reason=_cut(read.reason, REASON_CHARS),
    )


def _sized_from(
    blocks: Mapping[StepId, DraftBlock],
    kept: frozenset[StepId],
    kept_analysis: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """The analysis a drafted scale is sized from: the kept one, else the drafted one when it
    passed its checks. ``DRAFTED`` reads the analysis before the scale."""
    if "analysis" in kept:
        return kept_analysis
    return blocks["analysis"].answer


def _treatment_count(
    blocks: Mapping[StepId, DraftBlock],
    kept: frozenset[StepId],
    kept_treatments: Mapping[str, Any] | None,
) -> int | None:
    """The number of treatments a drafted scale's tents are checked against: the kept ones, else
    the drafted ones when they passed their checks; ``None`` when neither is known. ``DRAFTED``
    reads the treatments before the scale."""
    answer = kept_treatments if "treatments" in kept else blocks["treatments"].answer
    treatments = (answer or {}).get("treatments")
    return len(treatments) if treatments else None


def read_draft(
    raw: Mapping[str, Any],
    *,
    question: str,
    hypothesis: str,
    kept: frozenset[StepId],
    catalog: Catalog,
    declared_before: frozenset[str],
    kept_analysis: Mapping[str, Any] | None = None,
    kept_treatments: Mapping[str, Any] | None = None,
) -> tuple[dict[StepId, DraftBlock], CropDraft | None]:
    """One checked block per drafted step, and the crop the model proposed (``None`` when it
    gave none or an unreadable one). A dropped block keeps what the model sent for it. The scale
    is sized from ``kept_analysis`` when the analysis is kept, else from the drafted analysis,
    and its tents are checked against ``kept_treatments`` when the treatments are kept, else
    against the drafted treatments. ``ValueError`` when ``raw`` is not an object."""
    if not isinstance(raw, Mapping):
        raise ValueError("a draft is an object")
    blocks: dict[StepId, DraftBlock] = {}
    for step in DRAFTED:
        if step == "question":
            read = _question(raw, question, hypothesis, step in kept)
            blocks[step] = with_raw(read, raw.get("hypothesis"))
        elif step in kept:
            blocks[step] = DraftBlock(kept=True)
        else:
            scale = step == "scale"
            analysis = _sized_from(blocks, kept, kept_analysis) if scale else None
            count = _treatment_count(blocks, kept, kept_treatments) if scale else None
            read = _read_block(step, raw.get(step), catalog, declared_before, analysis, count)
            blocks[step] = with_raw(read, raw.get(step))
    return blocks, _read_crop(raw.get("crop"))
