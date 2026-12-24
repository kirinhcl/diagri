"""What the guide tells a model when it asks for a whole draft: the fixed instructions and the
one user message that carries the catalog. Nothing here calls a model or the network."""

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from growbridge.guide.crops import Crop
from growbridge.guide.draft_tool import TOOL_NAME
from growbridge.guide.options import DEFAULT_ANALYSIS, DEFAULT_EXPERIMENTAL_UNIT, options_for
from growbridge.guide.steps import (
    MAX_BLOCKS,
    MAX_ROUNDS,
    MAX_STAGES,
    MAX_TREATMENTS,
    MAX_UNITS,
    StepId,
)
from growbridge.vocab.catalog import Catalog, Variable

SYSTEM_PROMPT = f"""You draft a research protocol for a greenhouse experiment. Call the \
`{TOOL_NAME}` tool exactly once and write nothing else.

Rules:
- For factors and measured variables use only the ids given in the message. If none means what \
the research needs, give a `gap` for that block saying what is missing. Never fill a block with \
an entry that means something different: for example, never use `light` for the concentration \
of a nutrient solution (EC); give a `gap` for the treatments instead.
- When the measures block is a gap, also draft each missing manual variable under the gap's \
`entries` (at most 3): an `id` of lower-case letters, digits and underscores; `label_en` and \
`label_zh`; a `quantity` from the list; a `unit` written in UCUM (for example `cm`, `g`, `1`, \
`[ppm]`); a `method` precise enough for another person to repeat; `min` and `max` when the value \
has bounds. Never draft a treatment factor there.
- When the treatments block is a gap, also draft each missing treatment factor under the gap's \
`entries` (at most 3), with the same fields and `applies_channel` and `applies_measure` naming \
the device channel and measure that apply it. Day length uses `daily_hours`, quantity \
`duration`, unit `h/d`, range 0 to 24; a setting level uses `level`, quantity `level`, unit \
`%`. A factor no device can apply (for example the EC of a nutrient solution) gets only the gap, \
no draft entry.
- The primary endpoint must be a manual variable (kind "manual").
- Name the crop by scientific name only, spelled as NCBI Taxonomy spells it, at most 3 species. \
Give no identifiers, no random seed and no allocation of units to treatments.
- For the scale, estimate `sd`: a standard deviation of the primary endpoint in its unit, from \
published work or similar experiments, and say in `sd_basis` where it comes from. Which one \
depends on the `layout` and the analysis `method`:
  - `series` with `paired_block`: of the difference between two treatments within a block;
  - `series` with `two_group`: of the values of whole rounds under the same treatment;
  - `tents` with `paired_block`: of the difference between one tent of each of two treatments in \
the same round, from round to round;
  - `tents` with `two_group`: of the value of one tent under the same treatment, from round to \
round.
- For `tents`, estimate `sd` always for one tent per treatment; never make it smaller because \
`unit_count` is larger. If you only know how much whole rounds differ, not how much tents in \
the same round differ, give null for `paired_block`.
- `sd` is never how much plants inside one tent differ. If you only know the spread between \
plants, give null. Give null when you cannot estimate it. Do not count the experiment's blocks \
or rounds: the program computes them from `sd` and the target effect, or sizes a pilot.
- For the scale's `layout`: `series` runs the treatments in turn in one tent; `tents` runs them \
side by side in the same rounds and needs `unit_count` a multiple of the number of treatments, \
so that every round holds each treatment equally often. With one tent, use `series`.
- Blocks under `kept` were chosen by the researcher. Draft the other blocks around them and do \
not change them.
- Give each block one sentence of reason. Write each reason, each gap's `wanted` and `sd_basis` in \
the language named by `lang`.
"""


def _variable(v: Variable) -> dict[str, Any]:
    return {
        "id": v.id,
        "label_en": v.label_en,
        "label_zh": v.label_zh,
        "kind": v.kind,
        "quantity": v.quantity,
        "unit": v.unit,
        "method": v.method,
        "min": v.min,
        "max": v.max,
    }


def _current(catalog: Catalog, *kinds: str) -> list[dict[str, Any]]:
    return [_variable(v) for v in catalog.variables if v.kind in kinds and not v.deprecated]


def _choices(step: StepId, catalog: Catalog) -> list[dict[str, str]]:
    return [
        {"id": o.id, "label_en": o.label_en, "label_zh": o.label_zh}
        for o in options_for(step, catalog, 0).options
    ]


def draft_message(
    *,
    question: str,
    hypothesis: str,
    lang: Literal["en", "zh"],
    catalog: Catalog,
    crops: Sequence[Crop],
    kept: Mapping[StepId, dict[str, Any]],
) -> str:
    body = {
        "question": question,
        "hypothesis": hypothesis,
        "lang": lang,
        "factors": _current(catalog, "factor"),
        "measures": _current(catalog, "manual", "sensor"),
        "crops": [
            {"label_en": c.label_en, "label_zh": c.label_zh, "scientific_name": c.scientific_name}
            for c in crops
        ],
        "methods": _choices("analysis", catalog),
        "layouts": _choices("scale", catalog),
        "defaults": {**DEFAULT_ANALYSIS, "experimental_unit": DEFAULT_EXPERIMENTAL_UNIT},
        "limits": {
            "blocks": MAX_BLOCKS,
            "rounds": MAX_ROUNDS,
            "units": MAX_UNITS,
            "treatments": MAX_TREATMENTS,
            "stages": MAX_STAGES,
        },
        "kept": dict(kept),
    }
    return json.dumps(body, ensure_ascii=False, sort_keys=True)
