"""The evidence tools shared by the roles (architecture doc §6.4; design 2026-12-10, §6.2, §6.8).

Every role that reads evidence cards holds the one ``query_evidence`` tool built here; the planner
holds only that one. Proposing is the literature agent's work: its cards are checked against the
sources it archived (``literature_cards``), and the relation tool below is its too, since only a
role that read the sources has grounds to say that one card supersedes, contradicts or retracts
another. A relation stays pending until an operator confirms it. The relation tool is ``writes``
without ``quarantined_write``: a run that read web content loses it for the rest of the run, so
it is used, if at all, before the run's first search or fetch returns.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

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
from growbridge.archive.models import ResearchTask
from growbridge.ports import Denied

ROLE = "literature"
LITERATURE_SOURCE = "model:literature"  # cards and relations the literature agent proposed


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


def literature_task_of(deps: Deps, task_id: str, what: str) -> ResearchTask:
    """The running task, named by the model as ``task_id``; it must be a literature task.
    ``what`` completes "only a literature task may ..."."""
    task = require_bound(deps, task_id)
    if task.owner_role != ROLE:
        raise Denied(
            "scope",
            f"only a literature task may {what}",
            reason="wrong_task_kind",
            params={"task_kind": None},
        )
    return task


def propose_evidence_relation(deps: Deps, data: ProposeRelationInput) -> dict:
    task = literature_task_of(deps, data.task_id, "propose evidence relations")
    request = RelationRequest(
        kind=data.kind, card_id=data.card_id, other_card_id=data.other_card_id, reason=data.reason
    )
    try:
        record = propose_relation(
            deps.archive, request, task.id, task.project_id, source=LITERATURE_SOURCE
        )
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


def relation_tool(deps: Deps) -> Tool:
    """The literature agent's relation proposal; reading web content takes it away."""
    return Tool(
        "propose_evidence_relation",
        "Propose that card_id supersedes other_card_id (card_id is the newer card), that "
        "the two contradict each other, or that card_id be retracted, with a reason grounded "
        "in the sources, never a guess. It stays pending until an operator confirms it; "
        "nothing changes before. Offered only until the run's first search or fetch returns. "
        "Pass the "
        "literature task_id you are working on.",
        ProposeRelationInput,
        lambda d: propose_evidence_relation(deps, d),
        writes=True,
    )


def build_evidence_tools(deps: Deps) -> list[Tool]:
    """The planner's evidence tools: it reads cards and cites them, and proposes none."""
    return [query_evidence_tool(deps)]
