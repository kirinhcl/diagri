"""The evidence query tool, shared by every role that reads evidence cards.

Cards are read from the bound task's project only (public cards plus that project's round
cards) and each carries its status there. A superseded, retracted or dependency-invalid card is
not listed by a text or variable search (only counted); asked for by id it comes back without its
claim or value, so it cannot be cited by accident, and says what replaces it.

A card the literature agent proposed holds text it copied from web pages, and the roles that read
cards hold write tools. Until an operator verified such a card, every role sees only its
structured fields and checks (design 2026-12-10, §6.5): none of ``FREE_TEXT_FIELDS``, no source
address (a server chose it), no DOI (a registrant chose it, and any DOI spelling admits words:
``has_doi`` and the ``doi_matches`` check say what the model may know of it), and a unit only when
the catalog knows it. Verified, it reads like any other card, with its quote and DOI. A card
holding a field only the literature tools fill is treated so too, whatever the archive says
proposed it.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import Field

from growbridge.agents.handlers_common import (
    MAX_ITEMS,
    Deps,
    ToolInput,
    bound_task,
    clip,
)
from growbridge.archive.evidence_book import card_statuses, visible_cards
from growbridge.archive.evidence_ledger import EvidenceOrigin
from growbridge.archive.evidence_status import CardStatus
from growbridge.archive.models import EvidenceCard, EvidenceCheck
from growbridge.vocab import Catalog

LITERATURE_SOURCE = "model:literature"  # cards and relations the literature agent proposed
# What an unverified literature card does not show: text a page may have chosen.
FREE_TEXT_FIELDS = ("citation", "claim", "quote", "conditions_note", "cultivar")
# What it shows of the newer fields: catalog ids, numbers, a NCBITaxon id, a listed stage.
STRUCTURED_FIELDS = ("variable", "conditions", "crop_taxon", "growth_stage", "label", "quote_from")
CHECKS = ("quote_found", "value_in_quote", "doi_matches")
# Fields only the literature tools fill: a card that has one is treated as theirs.
WEB_FIELDS = ("source_url", "source_sha256", "quote")

QUERY_EVIDENCE_DESCRIPTION = (
    "Search the evidence cards your task's project can see, by ids, text or catalog "
    "variable. Each card says whether it is verified and gives its status (active, "
    "superseded, retracted or dependency_invalid). A search lists active cards only and "
    "counts the others in hidden_inactive; asked for by id, an inactive card comes back "
    "without its claim or value and names its replacement: cite that, not this one. A card "
    "the literature agent proposed shows no citation, claim, quote, conditions note, cultivar, "
    "source address or DOI until an operator verifies it (free_text_hidden; has_doi says "
    "whether it gives a DOI). Its unit is shown only when the catalog knows it, and its checks "
    "say whether its quote was found in the archived source and whether its DOI matched a "
    "paper the run found."
)


class EvidenceInput(ToolInput):
    ids: tuple[str, ...] = ()
    text: str = ""
    variable: str = ""  # a catalog variable, by standard ID or alias
    limit: int = Field(default=MAX_ITEMS, ge=1, le=MAX_ITEMS)


def _variable_key(name: str, catalog: Catalog) -> str:
    current = catalog.current(name)
    return current.id if current is not None else name


def _matches(card: EvidenceCard, data: EvidenceInput, catalog: Catalog) -> bool:
    if data.text and data.text.casefold() not in f"{card.claim} {card.citation}".casefold():
        return False
    if not data.variable:
        return True
    if card.variable is None:
        return False
    return _variable_key(card.variable, catalog) == _variable_key(data.variable, catalog)


def _status_fields(status: CardStatus) -> dict:
    replacement = status.current_replacement
    return {
        "status": status.validity,
        "superseded_by": status.superseded_by,
        "current_replacement": None if replacement is None else replacement.model_dump(),
    }


def _inactive_view(card: EvidenceCard, status: CardStatus, hidden: bool) -> dict:
    text = {"free_text_hidden": True} if hidden else {"citation": clip(card.citation, 300)}
    return {"id": card.id, "source_class": card.source_class, **text, **_status_fields(status)}


def _new_fields(card: EvidenceCard, label: str | None) -> dict:
    extra: dict = {
        "variable": card.variable,
        "conditions": [c.model_dump() for c in card.conditions],
        "crop_taxon": card.crop_taxon,
        "cultivar": card.cultivar,
        "growth_stage": card.growth_stage,
        "conditions_note": card.conditions_note,
        "label": label,
        # a literature card's source and quote; empty on every other card
        "source_url": card.source_url,
        "doi": card.doi,
        "quote": card.quote,
        "quote_from": card.quote_from,
    }
    return {key: value for key, value in extra.items() if value}


def _active_view(card: EvidenceCard, status: CardStatus, label: str | None) -> dict:
    return {
        "id": card.id,
        "source_class": card.source_class,
        "citation": clip(card.citation, 300),
        "claim": clip(card.claim, 300),
        "value": card.value,
        "unit": card.unit,
        "verified": card.verified,
        "calibrated": card.calibrated,
        **_status_fields(status),
        "contested_with": list(status.contested_with),
        "pending": list(status.pending),
        **_new_fields(card, label),
    }


def _catalog_unit(unit: str | None, catalog: Catalog) -> str | None:
    """``unit`` when the catalog spells a variable's unit so (or lists it as an alias)."""
    known = {variable.unit for variable in catalog.variables} | set(catalog.unit_aliases)
    return unit if unit in known else None


def _checks(check: EvidenceCheck | None) -> dict:
    return {name: None if check is None else getattr(check, name) for name in CHECKS}


def _unverified_literature_view(
    card: EvidenceCard,
    status: CardStatus,
    label: str | None,
    check: EvidenceCheck | None,
    catalog: Catalog,
) -> dict:
    structured = _new_fields(card, label)
    return {
        "id": card.id,
        "source_class": card.source_class,
        "value": card.value,
        "unit": _catalog_unit(card.unit, catalog),
        "verified": card.verified,
        "calibrated": card.calibrated,
        **_status_fields(status),
        "contested_with": list(status.contested_with),
        "pending": list(status.pending),
        **{key: structured[key] for key in STRUCTURED_FIELDS if key in structured},
        # whether it gives a DOI, never the DOI: a registrant's text (checks.doi_matches says
        # whether it is the DOI of a paper the run found)
        "has_doi": bool(card.doi),
        "has_archived_source": bool(card.source_sha256),
        "checks": _checks(check),
        "free_text_hidden": True,
    }


def _from_the_web(card: EvidenceCard, source: str | None) -> bool:
    """Whether ``card`` shows its free text only once verified. Fail closed: a card the
    literature agent proposed, and any card with a field only its tools fill, even when the
    archive has no source row for it."""
    if card.verified:
        return False
    return source == LITERATURE_SOURCE or any(getattr(card, name) for name in WEB_FIELDS)


def _view(
    deps: Deps,
    card: EvidenceCard,
    status: CardStatus,
    source: str | None,
    origins: Mapping[str, EvidenceOrigin],
) -> dict:
    hidden = _from_the_web(card, source)
    if status.blocks:
        return _inactive_view(card, status, hidden)
    origin = origins.get(card.id)
    label = None if origin is None else origin.label
    if not hidden:
        return _active_view(card, status, label)
    check = deps.archive.evidence_check(card.id)
    return _unverified_literature_view(card, status, label, check, deps.workflow.catalog)


def query_cards(deps: Deps, data: EvidenceInput) -> dict:
    """Search the evidence cards of the bound task's project."""
    project_id = bound_task(deps).project_id
    pool = visible_cards(deps.archive, project_id)
    cards = [pool[i] for i in data.ids if i in pool] if data.ids else list(pool.values())
    cards = [c for c in cards if _matches(c, data, deps.workflow.catalog)]
    statuses = card_statuses(deps.archive, [c.id for c in cards], project_id)
    listed = [c for c in cards if data.ids or not statuses[c.id].blocks]
    shown = listed[: data.limit]
    sources = deps.archive.evidence_source_of([c.id for c in shown])
    origins = deps.archive.ledger.origins()
    views = [_view(deps, c, statuses[c.id], sources.get(c.id), origins) for c in shown]
    return {"cards": views, "hidden_inactive": len(cards) - len(listed)}
