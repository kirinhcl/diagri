"""The planner's evidence tools (architecture doc §6.4): query the cards, propose a new one.

A model never produces a verified card. ``propose_evidence_card`` stores what the planner read as
an unverified card, whatever the input says (the input has no verification field, and unknown
fields are rejected), with the planner and the bound task as its source. The card id is made by
the server. An operator verifies a card later through the workbench; that is a record of its own.
A planner that read web content loses this write tool for the rest of the run (it is ``writes``),
so propose a card before searching.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from growbridge.agents.evidence_query import (
    QUERY_EVIDENCE_DESCRIPTION,
    EvidenceInput,
    query_cards,
)
from growbridge.agents.handlers_common import Deps, ToolInput, require_bound
from growbridge.agents.tools import Tool
from growbridge.archive.evidence_relations import (
    Reason,
    RelationRefused,
    RelationRequest,
    as_denied,
    propose_relation,
)
from growbridge.archive.ids import new_id
from growbridge.archive.models import EvidenceCard, ResearchTask
from growbridge.ports import Denied
from growbridge.vocab.card_checks import (
    CardUnit,
    Conditions,
    ConditionsNote,
    CropTaxon,
    Cultivar,
    GrowthStage,
    VariableId,
    checked_card,
)

ROLE = "planner"
SOURCE = "model:planner"
MAX_PROPOSALS_PER_TASK = 20
# The same limits as the operator's entry in the workbench (workbench/evidence.py).
CITATION_MAX = 500
CLAIM_MAX = 1000

Citation = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=CITATION_MAX)
]
Claim = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=CLAIM_MAX)]


class ProposeCardInput(ToolInput):
    task_id: str  # compared with the task the dispatcher is running
    source_class: Literal["handbook", "paper", "local"]
    citation: Citation
    claim: Claim
    value: float | None = Field(default=None, allow_inf_nan=False)
    unit: CardUnit | None = None
    # Bounded like the operator's entry (vocab/card_checks.py); the rest is ``checked_card``'s.
    variable: VariableId | None = None  # a catalog variable by its standard ID
    conditions: Conditions = ()
    crop_taxon: CropTaxon = ""
    cultivar: Cultivar = ""
    growth_stage: GrowthStage = ""
    conditions_note: ConditionsNote = ""
    # No ``calibrated`` here: a model cannot vouch for calibration. A proposed card is stored
    # uncalibrated, and an operator attests it when verifying.


class ProposeRelationInput(ToolInput):
    task_id: str  # compared with the task the dispatcher is running
    kind: Literal["supersedes", "contradicts", "retracts"]
    card_id: str = Field(
        description=(
            "supersedes: the newer card, the one that replaces the other. retracts: the card "
            "to take back. contradicts: one of the two cards."
        )
    )
    other_card_id: str | None = Field(
        default=None,
        description=(
            "supersedes: the older card, the one replaced. contradicts: the other card. "
            "Leave it out for retracts."
        ),
    )
    reason: Reason  # stripped, 1-500 characters, the limit of the operator's own entry


def _planner_task(deps: Deps, task_id: str, what: str) -> ResearchTask:
    task = require_bound(deps, task_id)
    if task.owner_role != ROLE:
        raise Denied(
            "scope",
            f"only a planner task may propose {what}",
            reason="wrong_task_kind",
            params={"task_kind": None},
        )
    return task


def _check_may_propose(deps: Deps, data: ProposeCardInput) -> ResearchTask:
    task = _planner_task(deps, data.task_id, "evidence cards")
    if data.source_class == "local":
        # A model cannot have taken a local measurement; such a card would also look trusted.
        raise Denied(
            "param",
            "only an operator can record a local measurement as evidence; "
            "propose a handbook or paper card",
            reason="operator_only_evidence",
            params={},
        )
    if deps.archive.evidence_count_from(task.id) >= MAX_PROPOSALS_PER_TASK:
        raise Denied(
            "quota",
            f"a task may propose at most {MAX_PROPOSALS_PER_TASK} cards",
            reason="quota_proposal_limit",
            params={"max_proposals": MAX_PROPOSALS_PER_TASK},
        )
    return task


def _unverified_card(data: ProposeCardInput) -> EvidenceCard:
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
        verified=False,
        calibrated=False,
    )


def propose_card(deps: Deps, data: ProposeCardInput) -> dict:
    task = _check_may_propose(deps, data)
    card = checked_card(_unverified_card(data), deps.workflow.catalog)
    deps.archive.add_evidence(card, source=SOURCE, task_id=task.id)
    return {
        "card_id": card.id,
        "verified": False,
        "calibrated": False,
        "note": (
            "stored unverified and uncalibrated; an operator must verify it, and attest its "
            "calibration, before it counts as verified or calibrated"
        ),
    }


def propose_evidence_relation(deps: Deps, data: ProposeRelationInput) -> dict:
    task = _planner_task(deps, data.task_id, "evidence relations")
    request = RelationRequest(
        kind=data.kind, card_id=data.card_id, other_card_id=data.other_card_id, reason=data.reason
    )
    try:
        record = propose_relation(deps.archive, request, task.id, task.project_id)
    except RelationRefused as error:
        raise as_denied(error) from error
    return {
        "relation_id": record.relation.id,
        "state": "pending",
        "note": "an operator must confirm it before it changes any card",
    }


def query_evidence_tool(deps: Deps) -> Tool:
    """The one query_evidence tool every role that reads evidence cards holds."""
    return Tool(
        "query_evidence",
        QUERY_EVIDENCE_DESCRIPTION,
        EvidenceInput,
        lambda d: query_cards(deps, d),
    )


def build_evidence_tools(deps: Deps) -> list[Tool]:
    return [
        query_evidence_tool(deps),
        Tool(
            "propose_evidence_card",
            "Store a source you read as an UNVERIFIED evidence card and get its id to cite in a "
            "run sheet. You cannot verify a card or claim it is calibrated; an operator does "
            "both. A local measurement cannot be proposed (only an operator records one): use "
            "source_class handbook or paper. Pass the planner task_id you are working on.",
            ProposeCardInput,
            lambda d: propose_card(deps, d),
            writes=True,
        ),
        Tool(
            "propose_evidence_relation",
            "Propose that card_id supersedes other_card_id (card_id is the newer card), that "
            "the two contradict each other, or that card_id be retracted, with a reason grounded "
            "in what you read, never a guess. It stays pending until an operator confirms it; "
            "nothing changes before. Pass the planner task_id you are working on.",
            ProposeRelationInput,
            lambda d: propose_evidence_relation(deps, d),
            writes=True,
        ),
    ]
