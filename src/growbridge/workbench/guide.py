"""The routes of the guided protocol setup, under ``/wb/guide``.

A session belongs to the operator who started it and to that operator's project: others get the
answer for a session that does not exist, and only the owner may change it. Nothing here asks a
model (the draft route in ``guide_draft`` does, and only drafts); every option comes from the
system and every answer is checked by the rules the save route applies. The protocol itself is
still saved by ``POST /wb/protocols``: the ``saved`` route only records which saved version the
session ended in and what the researcher changed on the way.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NamedTuple

from fastapi import APIRouter, Depends, Query
from pydantic import Field

from growbridge.archive.models import ResearchProtocol, non_finite_paths
from growbridge.guide.compose import (
    compose,
    edited_fields,
    new_protocol_id,
    next_version,
    review,
)
from growbridge.guide.crops import CROPS
from growbridge.guide.draft import (
    Chosen,
    carried_answers,
    latest_chosen,
    lookup_hits,
    step_states,
)
from growbridge.guide.draft_tool import scale_estimate
from growbridge.guide.options import (
    StepOptions,
    crop_label,
    option_in_answer,
    options_for,
    taxon_option,
)
from growbridge.guide.services import GuideServices
from growbridge.guide.sheet import latest_draft, shown_answers, shown_blocks
from growbridge.guide.steps import (
    ANSWERED,
    StepId,
    answer_problems,
    parse_answer,
)
from growbridge.guide.store import EventKind, GuideEvent, GuideSession
from growbridge.ports import Actor, Denied
from growbridge.workbench.catalog import proposal_view
from growbridge.workbench.common import Body, rejected
from growbridge.workbench.guide_draft import add_guide_draft_routes
from growbridge.workbench.rounds import Ident, PathId
from growbridge.workbench.scope import project_read, project_write
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.service import WorkflowService

Dependency = Callable[..., Awaitable[Actor]]
MESSAGE_CHARS = 500


class GuideStartIn(Body):
    project_id: Ident
    lang: Literal["en", "zh"] = "zh"


class DraftRef(Body):
    draft: Ident
    seq: int = Field(ge=1)


class ChooseIn(Body):
    answer: dict[str, Any]
    option_ids: tuple[str, ...] = ()
    suggestion: DraftRef | None = None


class SavedIn(Body):
    protocol_id: Ident
    version: int = Field(ge=1)


class _Base(NamedTuple):
    """The protocol a session's draft becomes a version of."""

    protocol_id: str
    version: int
    declared_before: frozenset[str]


def _invalid(step: str, message: str):
    return rejected(message[:MESSAGE_CHARS], reason="guide_answer_invalid", params={"step": step})


def _refuse_non_finite(step: str, value: dict[str, Any]) -> None:
    spoiled = non_finite_paths(value)
    if spoiled:
        raise _invalid(step, f"numbers must be finite; not at {', '.join(spoiled)}")


def _still_drafted(prior: Chosen | None, answer: dict[str, Any]) -> dict[str, Any] | None:
    """The suggestion of the step's last choice, narrowed to the fields ``answer`` leaves as they
    were: a drafted value chosen again from its block (which sends no draft) stays the draft's."""
    if prior is None or not prior.suggestion:
        return None
    fields = [
        field
        for field in prior.suggestion.get("fields", ())
        if field in answer and prior.answer.get(field) == answer[field]
    ]
    return {**prior.suggestion, "fields": fields} if fields else None


class _Guide:
    def __init__(self, workflow: WorkflowService, services: GuideServices, access: Access | None):
        self.workflow, self.services, self.access = workflow, services, access
        self.guide = services.store
        # Sessions whose draft call is under way in this process. Kept in memory on purpose: a
        # restart ends every call, so nothing can be left drafting by one. It holds because the
        # workbench is served by one process (``growbridge serve`` runs one uvicorn worker); more
        # workers would each keep their own set and could each make a call for one session.
        self.drafting: set[str] = set()

    # --- who may see and change a session ------------------------------------------------------

    def session(self, session_id: str, actor: Actor, *, write: bool) -> GuideSession:
        unknown = denials.unknown("guide_session", session_id)
        found = self.guide.session(session_id)
        if found is None:
            raise unknown
        check = project_write if write else project_read
        check(self.access, actor, found.project_id, lambda: unknown)
        if write and found.operator != actor.id:
            raise Denied("state", "another operator started this guide", reason="guide_not_owner")
        return found

    # --- the protocol a session builds ---------------------------------------------------------

    def base(self, session: GuideSession, events: tuple[GuideEvent, ...]) -> _Base:
        rows = self.workflow.store.project_protocols(session.project_id)
        protocol_id = self._known_id(events)
        if protocol_id is None:
            taken = tuple(dict.fromkeys(row[0] for row in rows))  # as the web form counts them
            protocol_id = new_protocol_id(session.project_id, taken, len(taken))
        version = next_version([v for pid, v in rows if pid == protocol_id])
        before = self.workflow.store.protocol_variables_before(protocol_id, version)
        return _Base(protocol_id, version, before)

    @staticmethod
    def _known_id(events: tuple[GuideEvent, ...]) -> str | None:
        for event in reversed(events):
            if event.kind == "saved":
                return event.payload["protocol_id"]
        for event in events:
            origin = event.payload.get("carried_from")
            if event.kind == "chosen" and origin:
                return origin["protocol_id"]
        return None

    def edited(
        self, session: GuideSession, events: tuple[GuideEvent, ...], saved: ResearchProtocol
    ) -> list[str] | None:
        """What differs between the saved version and what the choices make; ``None`` when the
        choices no longer make a protocol, so no comparison was possible."""
        try:
            composed = compose(
                latest_chosen(events),
                project_id=session.project_id,
                protocol_id=saved.id,
                version=saved.version,
                seed=session.seed,
            )
        except ValueError:
            return None
        return list(edited_fields(composed, saved))

    # --- what the routes answer ----------------------------------------------------------------

    def view(self, session: GuideSession, actor: Actor) -> dict[str, Any]:
        events = self.guide.events(session.session_id)
        return {
            "session": session.model_dump(mode="json"),
            "steps": [state.model_dump(mode="json") for state in step_states(events)],
            # ``seq`` tells the page whether anything was chosen after a save.
            "saved": [
                {
                    **{
                        key: e.payload[key]
                        for key in ("protocol_id", "version", "digest", "edited")
                    },
                    "seq": e.seq,
                }
                for e in events
                if e.kind == "saved"
            ],
            "sheet": self._sheet(session, events, actor),
        }

    def _sheet(
        self, session: GuideSession, events: tuple[GuideEvent, ...], actor: Actor
    ) -> dict[str, Any]:
        """The one-page draft: whether a model and NCBI are on, whether a draft is being made,
        the latest draft call, and what each block shows."""
        draft = latest_draft(events)
        return {
            "model": self.services.advisor is not None,
            "lookup": self.services.taxonomy is not None,
            "drafting": session.session_id in self.drafting,
            "draft": None if draft is None else draft.model_dump(mode="json"),
            "blocks": [shown.model_dump(mode="json") for shown in shown_blocks(events)],
            "proposals": self._proposals(session.session_id, actor),
        }

    def _proposals(self, session_id: str, actor: Actor) -> list[dict[str, Any]]:
        """The catalog proposals made from this session, as the actor sees them."""
        desk = self.workflow.catalog_desk
        merge = desk.merged()
        return [
            proposal_view(r, merge, actor, self.access)
            for r in desk.proposals.records()
            if r.proposal.origin.guide_session_id == session_id
        ]

    def start(self, project_id: str, lang: Literal["en", "zh"], actor: Actor) -> str:
        unknown = denials.unknown("project", project_id)
        if not self.workflow.store.has_project(project_id):
            raise unknown
        project_write(self.access, actor, project_id, lambda: unknown)
        rows = self.workflow.store.project_protocols(project_id)
        carried = self._carried(*rows[-1]) if rows else []
        # The session and what it carries are written together: never a session without them.
        with self.guide.db.transaction():
            session = self.guide.start(project_id, actor.id, lang)
            if carried:
                self.guide.append_many(session.session_id, carried, actor.id)
        return session.session_id

    def _carried(
        self, protocol_id: str, version: int
    ) -> list[tuple[str, EventKind, dict[str, Any]]]:
        """The ``chosen`` events that carry a saved version into a new session."""
        protocol = self.workflow.store.protocol(protocol_id, version)
        if protocol is None:
            raise LookupError(f"protocol {protocol_id} v{version} is listed but cannot be read")
        origin = {"protocol_id": protocol_id, "version": version}
        return [
            (
                step,
                "chosen",
                {"answer": answer, "source": "carried", "option_ids": [], "carried_from": origin},
            )
            for step, answer in carried_answers(protocol).items()
        ]

    def offered(
        self, session: GuideSession, step: StepId, events: tuple[GuideEvent, ...]
    ) -> StepOptions:
        """The options of a step: for the crop step also the taxa NCBI returned in this session."""
        crops = CROPS + self.guide.added_crops()
        found = options_for(step, self.workflow.catalog, session.seed, crops)
        if step != "crop":
            return found
        # A taxon the table has is offered once, as the table's crop, under whatever name it
        # was looked up (a synonym, another spelling).
        have = {crop.taxon for crop in crops}
        extra = tuple(
            taxon_option(hit) for hit, _ in lookup_hits(events).values() if hit.curie not in have
        )
        return found.model_copy(update={"options": found.options + extra})

    def choose(
        self, session: GuideSession, step: StepId, body: ChooseIn, actor: Actor
    ) -> dict[str, Any]:
        events = self.guide.events(session.session_id)
        offered = self.offered(session, step, events)
        if step not in ANSWERED or not set(body.option_ids) <= {o.id for o in offered.options}:
            raise _invalid(step, "that choice was not offered for this step")
        declared = self.base(session, events).declared_before
        answer = self._checked(step, body.answer, declared)
        picked = [o for o in offered.options if o.id in body.option_ids]
        if not all(option_in_answer(step, option, answer) for option in picked):
            raise _invalid(step, "a chosen option is not in the answer")
        chosen = {"answer": answer, "source": "own", "option_ids": list(body.option_ids)}
        chosen.update(self._provenance(step, answer, body.suggestion, events))
        if chosen["source"] == "own" and body.option_ids:
            chosen["source"] = "system"
        offer = {"options": [o.model_dump(mode="json") for o in offered.options]}
        rows = [(step, "offered", offer), (step, "chosen", chosen)]
        with self.guide.db.transaction():
            self.guide.append_many(session.session_id, rows, actor.id)
            if step == "crop":
                self._keep_lookups(body.option_ids, events, actor)
        return self.view(session, actor)

    @staticmethod
    def _provenance(
        step: StepId, answer: dict[str, Any], ref: DraftRef | None, events: tuple[GuideEvent, ...]
    ) -> dict[str, Any]:
        """Where an answer came from: the draft its card was opened on, or else the step's last
        choice, naming the fields still as drafted. A drafted value chosen unchanged stays the
        model's, also when chosen again from its block after an accept (no draft is sent then);
        the question itself is always the researcher's."""
        if ref is not None:
            drafted = _Guide._drafted(step, ref, events)
            fields = sorted(k for k in answer if k != "question" and drafted.get(k) == answer[k])
            found: dict[str, Any] = {"suggestion": {**ref.model_dump(), "fields": fields}}
            unchanged = answer == drafted
        else:
            prior = latest_chosen(events).get(step)
            carried = _still_drafted(prior, answer)
            found = {} if carried is None else {"suggestion": carried}
            unchanged = prior is not None and prior.source == "model" and answer == prior.answer
        if step != "question" and unchanged:
            found["source"] = "model"
        return found

    @staticmethod
    def _drafted(step: StepId, ref: DraftRef, events: tuple[GuideEvent, ...]) -> dict[str, Any]:
        for event in events:
            block = event.payload.get("block") or {}
            if (
                event.seq == ref.seq
                and event.kind == "suggested"
                and event.step == step
                and event.payload.get("draft") == ref.draft
                and block.get("answer")
            ):
                return block["answer"]
        raise _invalid(step, "that draft was not made for this step")

    def _keep_lookups(
        self, option_ids: tuple[str, ...], events: tuple[GuideEvent, ...], actor: Actor
    ) -> None:
        """A crop chosen from a lookup joins the deployment's crop table, with the day NCBI was
        asked. A taxon the table has already is never added again, whatever its option is called."""
        have = {c.taxon for c in CROPS + self.guide.added_crops()}
        for key, (hit, at) in lookup_hits(events).items():
            if key in option_ids and hit.curie not in have:
                self.guide.add_crop(
                    taxon=hit.curie,
                    scientific_name=hit.scientific_name,
                    label=crop_label(hit),
                    rank=hit.rank,
                    checked_on=datetime.fromtimestamp(at, UTC).date().isoformat(),
                    actor=actor.id,
                )

    def _checked(self, step: StepId, raw: dict[str, Any], declared: frozenset[str]):
        _refuse_non_finite(step, raw)
        try:
            answer = parse_answer(step, raw)
        except ValueError as exc:
            raise _invalid(step, str(exc)) from None
        # Pydantic also reads "nan" and "Infinity" spelled as text, so the parsed answer is checked.
        _refuse_non_finite(step, answer.model_dump())
        problems = answer_problems(step, answer, self.workflow.catalog, declared)
        if problems:
            raise _invalid(step, "; ".join(problems))
        return answer.model_dump(mode="json")

    def review(self, session: GuideSession) -> dict[str, Any]:
        events = self.guide.events(session.session_id)
        base = self.base(session, events)
        found = review(
            shown_answers(events),  # what the page shows: a draft not yet accepted counts
            project_id=session.project_id,
            protocol_id=base.protocol_id,
            version=base.version,
            seed=session.seed,
            catalog=self.workflow.catalog,
            declared_before=base.declared_before,
        )
        return {
            **found.model_dump(mode="json"),
            "protocol_id": base.protocol_id,
            "version": base.version,
        }

    def saved(self, session: GuideSession, body: SavedIn, actor: Actor) -> dict[str, Any]:
        """Record the version this session ended in. One of another project, or one saved before
        the session started (so not by it), is answered as unknown."""
        store = self.workflow.store
        protocol = store.protocol(body.protocol_id, body.version)
        saved_at = store.protocol_saved_at(body.protocol_id, body.version)
        if protocol is None or protocol.project_id != session.project_id:
            raise denials.unknown("protocol", body.protocol_id)
        if saved_at is None or saved_at < session.started_at:
            raise denials.unknown("protocol", body.protocol_id)
        events = self.guide.events(session.session_id)
        payload = {
            "protocol_id": protocol.id,
            "version": protocol.version,
            "digest": protocol.digest(),
            "edited": self.edited(session, events, protocol),
        }
        self.guide.append(session.session_id, "review", "saved", payload, actor.id)
        return self.view(session, actor)


def add_guide_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    services: GuideServices,
    access: Access | None = None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    run = _Guide(workflow, services, access)
    guide = services.store

    @router.post("/guide/sessions")
    async def start_session(body: GuideStartIn, actor: Operator):
        return {"session_id": run.start(body.project_id, body.lang, actor)}

    @router.get("/guide/sessions/{session_id}")
    async def read_session(session_id: PathId, actor: Operator):
        return run.view(run.session(session_id, actor, write=False), actor)

    @router.get("/guide/sessions/{session_id}/steps/{step}")
    async def step_options(session_id: PathId, step: StepId, actor: Operator):
        found = run.session(session_id, actor, write=False)
        events = guide.events(session_id)
        return run.offered(found, step, events).model_dump(mode="json")

    @router.post("/guide/sessions/{session_id}/steps/{step}/choose")
    async def choose_step(session_id: PathId, step: StepId, body: ChooseIn, actor: Operator):
        return run.choose(run.session(session_id, actor, write=True), step, body, actor)

    @router.post("/guide/sessions/{session_id}/steps/{step}/reopen")
    async def reopen_step(session_id: PathId, step: StepId, actor: Operator):
        found = run.session(session_id, actor, write=True)
        guide.append(session_id, step, "reopened", {}, actor.id)
        return run.view(found, actor)

    @router.get("/guide/sessions/{session_id}/review")
    async def review_session(session_id: PathId, actor: Operator):
        return run.review(run.session(session_id, actor, write=False))

    @router.get("/guide/sample-size")
    async def sample_size(
        actor: Operator,
        effect: Annotated[float, Query(gt=0, allow_inf_nan=False)],
        sd: Annotated[float, Query(gt=0, allow_inf_nan=False)],
        design: Literal["paired_block", "two_group"],
        layout: Literal["series", "tents"] = "series",
    ):
        try:
            n, limit = scale_estimate(layout, effect, sd, design)
        except (OverflowError, ValueError) as exc:
            raise _invalid("scale", f"no sample size for these numbers: {exc}") from None
        return {"n": n, "design": design, "over_limit": n > limit, "limit": limit}

    @router.post("/guide/sessions/{session_id}/saved")
    async def record_saved(session_id: PathId, body: SavedIn, actor: Operator):
        return run.saved(run.session(session_id, actor, write=True), body, actor)

    add_guide_draft_routes(router, operator, run)
