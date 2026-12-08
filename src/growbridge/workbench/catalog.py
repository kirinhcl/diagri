"""Workbench routes of the variable catalog: list it, and propose, review and withdraw entries.

Any operator may propose a manual-measurement or treatment-factor entry; only an administrator
(or the one operator of a single-user bench) confirms or rejects it, after a fresh sign-in. A proposer may withdraw their
own proposal, anyone else needs an administrator. A confirmed entry takes effect at once. The guide
session and project a proposal came from are shown only to the proposer and administrators.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import field_validator

from growbridge.archive.evidence_relations import Note, Reason
from growbridge.denial_codes import DENIAL_CODES
from growbridge.guide.steps import StepId
from growbridge.guide.store import GuideStore
from growbridge.ports import Actor, Denied
from growbridge.vocab import QUANTITIES
from growbridge.vocab.desk import CatalogDesk, ProposalRefused
from growbridge.vocab.merge import MergeResult
from growbridge.vocab.proposal_checks import ENTRY_FIELDS
from growbridge.vocab.proposals import ProposalOrigin, ProposalRecord
from growbridge.workbench.common import Body
from growbridge.workbench.rounds import Ident, PathId
from growbridge.workbench.scope import admin_only
from growbridge.workflow import denials
from growbridge.workflow.access import Access, guard_project
from growbridge.workflow.service import WorkflowService

Dependency = Callable[..., Awaitable[Actor]]
DRAFTED_BY = "model:guide"
_OPEN = ("min", "max")  # these two may be sent as null
_CONFLICT_KEYS = {"clash", "local_digest", "packaged_digest", "detail"}


class ProposalIn(Body):
    id: str | None = None
    kind: str = "manual"
    label_en: str | None = None
    label_zh: str | None = None
    quantity: str | None = None
    unit: str | None = None
    method: str | None = None
    min: float | None = None
    max: float | None = None
    applies_channel: str | None = None
    applies_measure: str | None = None
    from_draft: bool = False
    guide_session_id: Ident | None = None
    draft_id: Ident | None = None

    @field_validator("kind")
    @classmethod
    def _stripped(cls, value: str) -> str:
        """The kind the checks read (they strip it), so the draft gate reads the same one."""
        return value.strip()

    def fields(self) -> dict[str, Any]:
        """The entry fields as sent: a field left out stays out, so the checks report it."""
        sent = self.model_dump(include=set(ENTRY_FIELDS), exclude_unset=True)
        return {"kind": "manual", **{k: v for k, v in sent.items() if v is not None or k in _OPEN}}


class ReviewIn(Body):
    decision: Literal["confirmed", "rejected"]
    note: Note = ""


class WithdrawIn(Body):
    reason: Reason


def as_denied(error: ProposalRefused) -> Denied:
    """The refusal as a ``Denied`` with the coarse code its reason is registered under."""
    return Denied(
        DENIAL_CODES[error.reason].of, error.message, reason=error.reason, params=error.params
    )


def recorded_as(actor: Actor) -> str:
    """How the ledger names an operator, as the evidence ledger does: ``operator:<id>``."""
    return f"operator:{actor.id}"


def _sees_origin(record: ProposalRecord, actor: Actor, access: Access | None) -> bool:
    mine = record.proposal.proposed_by == recorded_as(actor)
    return access is None or Access.is_admin(actor) or mine


def _conflict(record: ProposalRecord, merge: MergeResult) -> dict | None:
    """How a conflicting entry clashes, with both definition digests (None when it does not)."""
    found = CatalogDesk.conflict_of(record, merge)
    if found is None:
        return None
    return found.model_dump(mode="json", include=_CONFLICT_KEYS)


def proposal_view(
    record: ProposalRecord, merge: MergeResult, actor: Actor, access: Access | None
) -> dict:
    """The proposal as ``actor`` sees it (the session and project only for those who may).
    A confirmed entry shows as released, in conflict or confirmed against ``merge``; a conflict
    carries how it clashes and both definition digests."""
    proposal = record.proposal
    state = CatalogDesk.shown_state(record, merge)
    pending = state == "pending"
    admin = access is None or Access.is_admin(actor)
    mine = proposal.proposed_by == recorded_as(actor)
    shown = _sees_origin(record, actor, access)
    return {
        "id": proposal.id,
        "entry": proposal.entry.model_dump(mode="json"),
        "proposed_by": proposal.proposed_by,
        "drafted_by": proposal.origin.drafted_by,
        "at": proposal.at,
        "state": state,
        "conflict": _conflict(record, merge) if state == "conflict" else None,
        "review": None if record.review is None else record.review.model_dump(mode="json"),
        "withdrawal": (
            None if record.withdrawal is None else record.withdrawal.model_dump(mode="json")
        ),
        "can_review": pending and admin,
        "can_withdraw": pending and (mine or admin),
        "guide_session_id": proposal.origin.guide_session_id if shown else None,
        "project_id": proposal.origin.project_id if shown else None,
    }


class CatalogRoutes:
    def __init__(
        self,
        workflow: WorkflowService,
        guide: GuideStore | None,
        access: Access | None = None,
    ):
        self.workflow = workflow
        self.guide = guide
        self.access = access

    @property
    def desk(self) -> CatalogDesk:
        return self.workflow.catalog_desk

    def _view(self, record: ProposalRecord, actor: Actor) -> dict:
        return proposal_view(record, self.desk.merged(), actor, self.access)

    def listing(self, actor: Actor) -> dict:
        merge = self.desk.merged()
        newest = sorted(self.desk.proposals.records(), key=lambda r: -r.proposal.seq)
        views = [proposal_view(r, merge, actor, self.access) for r in newest]
        views.sort(key=lambda view: view["state"] != "pending")  # stable: the waiting ones first
        return {
            "packaged": [v.model_dump(mode="json") for v in self.workflow.base_catalog.variables],
            "quantities": sorted(QUANTITIES),
            "proposals": views,
        }

    def _origin(self, body: ProposalIn, actor: Actor) -> ProposalOrigin:
        """The origin a proposal may claim: a draft must be one of the named session's."""
        draft = body.draft_id
        if body.guide_session_id is None:
            if draft is not None or body.from_draft:
                raise denials.unknown("guide_draft", draft or "")
            return ProposalOrigin()
        unknown = denials.unknown("guide_session", body.guide_session_id)
        session = None if self.guide is None else self.guide.session(body.guide_session_id)
        if session is None:
            raise unknown
        guard_project(self.access, actor, session.project_id, lambda: unknown)
        if body.from_draft and draft is None:
            raise denials.unknown("guide_draft", "")
        gap_step = (
            ("treatments" if body.kind == "factor" else "measures") if body.from_draft else None
        )
        if draft is not None and not self._has_draft(session.session_id, draft, gap_step=gap_step):
            raise denials.unknown("guide_draft", draft)
        return ProposalOrigin(
            drafted_by=DRAFTED_BY if body.from_draft else None,
            guide_session_id=session.session_id,
            draft_id=draft,
            project_id=session.project_id,
        )

    def _has_draft(self, session_id: str, draft_id: str, *, gap_step: StepId | None = None) -> bool:
        """The session has this draft; with ``gap_step``, that step's block is also a gap: the
        treatments block drafts factors, the measures block manual entries."""
        events = () if self.guide is None else self.guide.events(session_id)
        return any(
            e.kind == "suggested"
            and e.payload.get("draft") == draft_id
            and (
                gap_step is None
                or (e.step == gap_step and (e.payload.get("block") or {}).get("gap"))
            )
            for e in events
        )

    def propose(self, body: ProposalIn, actor: Actor) -> dict:
        origin = self._origin(body, actor)
        try:
            record = self.desk.propose(
                body.fields(), recorded_as(actor), origin, self.workflow.catalog
            )
        except ProposalRefused as error:
            raise as_denied(error) from None
        return self._view(record, actor)

    def review(self, proposal_id: str, body: ReviewIn, actor: Actor) -> dict:
        admin_only(self.access, actor)
        act = self.desk.confirm if body.decision == "confirmed" else self.desk.reject
        try:
            record = act(proposal_id, recorded_as(actor), body.note)
        except ProposalRefused as error:
            raise as_denied(error) from None
        return self._view(record, actor)

    def withdraw(self, proposal_id: str, body: WithdrawIn, actor: Actor) -> dict:
        found = self.desk.proposals.record(proposal_id)
        if found is not None and found.proposal.proposed_by != recorded_as(actor):
            admin_only(self.access, actor)
        try:
            record = self.desk.withdraw(proposal_id, recorded_as(actor), body.reason)
        except ProposalRefused as error:
            raise as_denied(error) from None
        return self._view(record, actor)


def add_catalog_routes(
    router: APIRouter,
    operator: Dependency,
    fresh: Dependency,
    workflow: WorkflowService,
    guide: GuideStore | None,
    access: Access | None = None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806
    routes = CatalogRoutes(workflow, guide, access)

    @router.get("/catalog")
    async def read_catalog(actor: Operator):
        return routes.listing(actor)

    @router.post("/catalog/proposals")
    async def propose(body: ProposalIn, actor: Operator):
        return routes.propose(body, actor)

    @router.post("/catalog/proposals/{proposal_id}/review")
    async def review(proposal_id: PathId, body: ReviewIn, actor: Fresh):
        return routes.review(proposal_id, body, actor)

    @router.post("/catalog/proposals/{proposal_id}/withdraw")
    async def withdraw(proposal_id: PathId, body: WithdrawIn, actor: Operator):
        return routes.withdraw(proposal_id, body, actor)
