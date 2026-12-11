"""The literature role's write tools: a card checked against its source, and "found nothing"
(design 2026-12-10, §6.1, §6.4, §6.5).

A card cites a source this run read (the run ledger): its quote must be in that source's archived
text, or the card is refused. Its source address, access date and quote origin are taken from the
ledger, never from the model. Whether the value is in the quote and whether the DOI is the one of
a paper this run found are stored as warnings for the operator. A card is stored unverified and
uncalibrated, like every model's card.

``report_no_sources`` records that searching found nothing usable on some topics; it finishes the
task as a card does. A run without a successful search in an earlier turn (its ledger learns at
the end of each turn) cannot report it. Its report, with the run's search queries, is archived
under ``sources/``, where no other role's artifact reader reaches; the artifact names only the
topics.

Both tools stay offered after a web read (``quarantined_write``), so none of their refusals or
results repeats text a page or the model chose: they name fields, catalog entries and our ids.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints

from growbridge.agents.handlers_common import Deps, ToolInput, unavailable
from growbridge.agents.handlers_evidence import LITERATURE_SOURCE, literature_task_of
from growbridge.agents.run_ledger import SeenSource, current_ledger
from growbridge.agents.tools import Tool
from growbridge.archive.ids import canonical_json, new_id
from growbridge.archive.models import Artifact, EvidenceCard, EvidenceCheck, ResearchTask
from growbridge.literature.quotes import (
    MAX_QUOTE_CHARS,
    MIN_QUOTE_CHARS,
    doi_key,
    normalize,
    quote_in_text,
    title_in_citation,
    value_in_quote,
)
from growbridge.literature.store import SourceMissing, SourceStore
from growbridge.ports import Denied
from growbridge.vocab.card_checks import (
    CardUnit,
    Conditions,
    ConditionsNote,
    CropTaxon,
    Cultivar,
    VariableId,
    checked_card,
)
from growbridge.vocab.catalog import Catalog
from growbridge.vocab.curie import taxon_problems

MAX_PROPOSALS_PER_TASK = 20
# The same limits as the operator's entry in the workbench (workbench/evidence.py).
CITATION_MAX = 500
CLAIM_MAX = 1000
DOI_MAX = 200
# A DOI, bare or written as a doi.org address or with "doi:" in front.
DOI_PATTERN = (  # letters spelled out: a tool schema's pattern is ECMA-262, without inline flags
    r"^$|^(?:[Hh][Tt][Tt][Pp][Ss]?://(?:[Dd][Xx]\.)?[Dd][Oo][Ii]\.[Oo][Rr][Gg]/|[Dd][Oo][Ii]:)?"
    r"10\.[0-9]+/\S+$"
)
MAX_TOPICS = 10
NO_SOURCES_KIND = "no_sources_report"  # the artifact kind of a no-sources report

Citation = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=CITATION_MAX)
]
Claim = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=CLAIM_MAX)]
LiteratureStage = Literal[
    "germination", "seedling", "vegetative", "flowering", "fruiting", "whole_cycle"
]
LITERATURE_STAGES: tuple[str, ...] = get_args(LiteratureStage)
NoSourceTopicName = Literal[
    "growth_cycle",
    "temperature",
    "humidity",
    "light",
    "photoperiod",
    "co2",
    "irrigation",
    "nutrition",
    "spacing",
    "other",
]
NO_SOURCE_TOPICS: tuple[str, ...] = get_args(NoSourceTopicName)

CARD_NOTE = (
    "stored unverified and uncalibrated; an operator checks it against its source before it "
    "counts. A false check is a warning the operator sees."
)


class LiteratureCardInput(ToolInput):
    task_id: str  # compared with the task the dispatcher is running
    source_class: Literal["paper", "handbook"]
    citation: Citation
    claim: Claim
    value: float | None = Field(default=None, allow_inf_nan=False)
    unit: CardUnit | None = None
    # Bounded like the operator's entry (vocab/card_checks.py); the rest is ``checked_card``'s.
    variable: VariableId | None = None  # a catalog variable by its standard ID
    conditions: Conditions = ()
    crop_taxon: CropTaxon = ""
    cultivar: Cultivar = ""
    growth_stage: LiteratureStage | Literal[""] = ""
    conditions_note: ConditionsNote = ""
    source_id: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="the source_id search_papers or fetch_source gave for the source quoted",
    )
    quote: str = Field(
        min_length=MIN_QUOTE_CHARS,
        max_length=MAX_QUOTE_CHARS,
        description="the sentence the claim rests on, word for word from that source",
    )
    doi: str = Field("", max_length=DOI_MAX, pattern=DOI_PATTERN)
    # No source_url, accessed_at or quote_from: they come from the run ledger. No calibrated:
    # a model cannot vouch for calibration.


class NoSourceTopic(ToolInput):
    topic: NoSourceTopicName
    variable: VariableId | None = None  # a catalog variable by its standard ID
    crop_taxon: CropTaxon = ""
    growth_stage: LiteratureStage | Literal[""] = ""


class NoSourcesInput(ToolInput):
    task_id: str  # compared with the task the dispatcher is running
    topics: tuple[NoSourceTopic, ...] = Field(min_length=1, max_length=MAX_TOPICS)


# --- refusals that name no text the model or a page chose -----------------------------------------


def _variable_problems(what: str, name: str, catalog: Catalog) -> list[str]:
    if catalog.get(name) is not None:
        return []
    found = catalog.resolve(name)
    if found is not None:
        return [f"{what} is an alias: use the standard ID {found.id}"]
    return [f"{what} is not a variable ID of the catalog"]


def _taxon_problems(what: str, crop_taxon: str) -> list[str]:
    if crop_taxon and taxon_problems(crop_taxon, ""):
        return [f"{what} is not NCBITaxon:<number>"]
    return []


def _unit_problems(data: LiteratureCardInput, catalog: Catalog) -> list[str]:
    """A unit given with a catalog variable is its catalog unit, with a value or without: a
    planner's validation names a card's unit back to it (``evidence_unit_mismatch``)."""
    entry = catalog.get(data.variable or "")
    if entry is None or not data.unit:
        return []
    if catalog.unit_aliases.get(data.unit, data.unit) != entry.unit:
        return [f"unit is not the catalog unit {entry.unit} of {entry.id}"]
    return []


def _card_text_problems(data: LiteratureCardInput, catalog: Catalog) -> list[str]:
    """What ``checked_card`` would refuse while naming the model's own text, said without it.
    Once these pass, every name in its messages is the catalog's."""
    problems: list[str] = []
    if data.variable is not None:
        problems.extend(_variable_problems("variable", data.variable, catalog))
    problems.extend(_unit_problems(data, catalog))
    for number, condition in enumerate(data.conditions, start=1):
        what = f"condition {number}'s variable"
        problems.extend(_variable_problems(what, condition.variable, catalog))
    problems.extend(_taxon_problems("crop_taxon", data.crop_taxon))
    return problems


def _topic_problems(number: int, topic: NoSourceTopic, catalog: Catalog) -> list[str]:
    problems: list[str] = []
    if topic.variable is not None:
        problems.extend(_variable_problems(f"topic {number}'s variable", topic.variable, catalog))
    problems.extend(_taxon_problems(f"topic {number}'s crop_taxon", topic.crop_taxon))
    return problems


def _refuse_invalid(problems: list[str]) -> None:
    if problems:
        raise Denied("param", "; ".join(problems), reason="evidence_card_invalid", params={})


# --- propose_evidence_card ------------------------------------------------------------------------


def _may_propose(deps: Deps, task_id: str) -> ResearchTask:
    task = literature_task_of(deps, task_id, "propose evidence cards")
    if deps.archive.evidence_count_from(task.id) >= MAX_PROPOSALS_PER_TASK:
        raise Denied(
            "quota",
            f"a task may propose at most {MAX_PROPOSALS_PER_TASK} cards",
            reason="quota_proposal_limit",
            params={"max_proposals": MAX_PROPOSALS_PER_TASK},
        )
    if deps.sources is None:
        unavailable("source store")
    return task


def _seen_source(source_id: str) -> SeenSource:
    seen = current_ledger().seen(source_id)
    if seen is None:
        raise Denied(
            "scope",
            "this run did not fetch or find that source: cite only what this run read",
            reason="source_not_read_in_run",
            params={"source_id": source_id},
        )
    return seen


def _missing_text(error: SourceMissing) -> Denied:
    return Denied(
        "unavailable",
        f"the archived text {error.sha256} is missing or damaged",
        reason="source_file_missing",
        params={"sha256": error.sha256},
    )


async def archived_text(deps: Deps, text_id: str) -> str:
    """The archived text ``text_id``, or ``source_file_missing`` when it is gone or damaged."""
    try:
        raw = await asyncio.to_thread(deps.sources.get, text_id)
    except SourceMissing as error:
        raise _missing_text(error) from error
    return raw.decode("utf-8", errors="replace")


def _match_archived(sources: SourceStore, text_id: str, quote: str) -> bool:
    raw = sources.get(text_id)
    return quote_in_text(quote, raw.decode("utf-8", errors="replace"))


async def _quote_is_archived(deps: Deps, text_id: str, quote: str) -> bool:
    """Whether ``quote`` is in the archived text. The read, the decode and the normalising match
    (long texts take a while) all run in one worker thread, never on the event loop."""
    try:
        return await asyncio.to_thread(_match_archived, deps.sources, text_id, quote)
    except SourceMissing as error:
        raise _missing_text(error) from error


def _card(data: LiteratureCardInput, seen: SeenSource) -> EvidenceCard:
    return EvidenceCard(
        id=new_id("evidence"),
        source_class=data.source_class,
        citation=data.citation,
        claim=data.claim,
        value=data.value,
        unit=data.unit or None,
        variable=data.variable,
        conditions=data.conditions,
        crop_taxon=data.crop_taxon,
        cultivar=data.cultivar,
        growth_stage=data.growth_stage,
        conditions_note=data.conditions_note,
        source_url=seen.url,
        doi=doi_key(data.doi) or doi_key(seen.doi),
        source_sha256=seen.source_id,
        quote=data.quote,
        quote_from="abstract" if seen.kind == "openalex" else "full_text",
        accessed_at=seen.accessed_at[:10],
        verified=False,
        calibrated=False,
    )


def _doi_matches(card: EvidenceCard) -> bool | None:
    """Whether a paper this run found has the card's DOI and its title is in the citation."""
    if not card.doi:
        return None
    return any(
        doi_key(record.doi) == card.doi and title_in_citation(record.title, card.citation)
        for record in current_ledger().openalex_records()
    )


def _check_quote_length(quote: str) -> None:
    """The input bounds count raw characters; padding (spaces, line breaks, zero-width marks)
    would let a word or a bare number pass the quote check. Count what is matched instead."""
    if len(normalize(quote)) < MIN_QUOTE_CHARS:
        raise Denied(
            "param",
            f"the quote is shorter than {MIN_QUOTE_CHARS} characters once its spacing is made "
            "uniform: quote the whole sentence",
            reason="quote_too_short",
            params={"min_chars": MIN_QUOTE_CHARS},
        )


async def propose_literature_card(deps: Deps, data: LiteratureCardInput) -> dict:
    task = _may_propose(deps, data.task_id)
    _check_quote_length(data.quote)
    seen = _seen_source(data.source_id)
    if not await _quote_is_archived(deps, seen.text_id, data.quote):
        raise Denied(
            "param",
            "the quote is not in the source's archived text: copy the sentence word for word",
            reason="quote_not_in_source",
            params={},
        )
    _refuse_invalid(_card_text_problems(data, deps.workflow.catalog))
    card = checked_card(_card(data, seen), deps.workflow.catalog)
    checks = {
        "quote_found": True,
        "value_in_quote": None if card.value is None else value_in_quote(card.value, card.quote),
        "doi_matches": _doi_matches(card),
    }
    check = EvidenceCheck(card_id=card.id, at=deps.clock.now(), source_kind=seen.kind, **checks)
    deps.archive.add_evidence(card, source=LITERATURE_SOURCE, task_id=task.id, check=check)
    return {"card_id": card.id, "verified": False, "checks": checks, "note": CARD_NOTE}


# --- report_no_sources ----------------------------------------------------------------------------


async def report_no_sources(deps: Deps, data: NoSourcesInput) -> dict:
    task = literature_task_of(deps, data.task_id, "report that no sources were found")
    if deps.sources is None:
        unavailable("source store")
    queries = list(current_ledger().queries)
    if not queries:
        # "Searched and found nothing" is a result; "did not search" is not (ruling R18).
        raise Denied(
            "param",
            "no search of this run has returned yet: report after a search in an earlier turn",
            reason="no_search_in_run",
            params={},
        )
    catalog = deps.workflow.catalog
    _refuse_invalid(
        [
            p
            for n, topic in enumerate(data.topics, start=1)
            for p in _topic_problems(n, topic, catalog)
        ]
    )
    report = {
        "topics": [topic.model_dump(mode="json") for topic in data.topics],
        "queries": queries,
    }
    sha = await asyncio.to_thread(deps.sources.put, canonical_json(report).encode())
    artifact = Artifact(
        id=new_id("nosources"),
        task_id=task.id,
        kind=NO_SOURCES_KIND,
        path=str(deps.sources.path(sha)),
        sha256=sha,
        label="descriptive",
        parameters={"topics": list(dict.fromkeys(topic.topic for topic in data.topics))},
    )
    deps.archive.add_artifact(artifact)
    return {"report_id": artifact.id, "topics": len(data.topics), "queries": len(queries)}


PROPOSE_CARD_DESCRIPTION = (
    "Propose an evidence card from a source this run read: source_id is the one search_papers "
    "or fetch_source gave, and quote is the sentence the claim rests on, copied word for word "
    "(an abstract counts). Write the value as the quote writes it; explain any conversion in "
    "conditions_note. growth_stage is one of the listed stages or empty. The source address and "
    "access date are recorded for you. The card is stored unverified until an operator checks "
    "it. Pass the literature task_id you are working on."
)
REPORT_NO_SOURCES_DESCRIPTION = (
    "Report that searching found no usable source on these topics (each a listed topic, with a "
    "catalog variable, crop taxon and growth stage where they apply). Only after a search in an "
    "earlier turn of this run. It finishes the task as a card does; the run's search queries are "
    "archived with "
    "it. Pass the literature task_id."
)


def literature_write_tools(deps: Deps) -> list[Tool]:
    """The two write tools a web read does not take away (§6.5)."""
    return [
        Tool(
            "propose_evidence_card",
            PROPOSE_CARD_DESCRIPTION,
            LiteratureCardInput,
            lambda d: propose_literature_card(deps, d),
            writes=True,
            quarantined_write=True,
        ),
        Tool(
            "report_no_sources",
            REPORT_NO_SOURCES_DESCRIPTION,
            NoSourcesInput,
            lambda d: report_no_sources(deps, d),
            writes=True,
            quarantined_write=True,
        ),
    ]
