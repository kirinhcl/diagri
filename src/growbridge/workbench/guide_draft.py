"""The guide's draft route: one model call drafts every block from the research question.

The model only drafts: what it sends is read block by block against the catalog and recorded as
``suggested`` events, and it never writes ``chosen``. ``accept`` writes ``chosen`` as the
operator, only for blocks still shown from the draft and only when each checks as drafted. A
crop's id comes from the deployment's crop table or from NCBI, never from the model: the
scientific names it gives are only looked up. Blocks the researcher chose are sent to the model
as kept and come back marked kept, not redrafted.
"""

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any

import httpx
from fastapi import APIRouter, Depends
from pydantic import Field

from growbridge.archive.db import when_free, write_once
from growbridge.guide.advisor import REASON_INVALID, Asked
from growbridge.guide.crops import CROPS, Crop
from growbridge.guide.draft import Chosen, latest_chosen
from growbridge.guide.draft_prompt import draft_message
from growbridge.guide.draft_tool import (
    DRAFT_TOOL,
    DROPPED_CHARS,
    CropDraft,
    DraftBlock,
    bounded_raw,
    read_draft,
    with_raw,
)
from growbridge.guide.ncbi import (
    MAX_NAME_LENGTH,
    MAX_NAMES,
    DroppedTaxon,
    Lookup,
    NcbiTaxonomy,
    ScientificName,
    TaxonomyUnavailable,
    is_scientific_name,
)
from growbridge.guide.options import crop_label, crop_of_taxon, hit_options, option_in_answer
from growbridge.guide.sheet import (
    DraftHead,
    Shown,
    draft_events,
    kept_steps,
    new_head,
    shown_blocks,
)
from growbridge.guide.steps import StepId, answer_problems, parse_answer
from growbridge.guide.store import EventKind, GuideEvent, GuideSession
from growbridge.ports import Actor, Denied
from growbridge.vocab.catalog import Catalog
from growbridge.workbench.common import Body, rejected
from growbridge.workbench.rounds import PathId

if TYPE_CHECKING:
    from growbridge.workbench.guide import Dependency, _Guide

ERROR_CHARS = 500
NO_CROP = "the draft has no crop"
UNREADABLE_CROP = (
    f"the draft's crop could not be read: it needs 1 to {MAX_NAMES} scientific names, "
    f"each at most {MAX_NAME_LENGTH} characters"
)
NOTHING_DRAFTED = "the reply drafted no block: no answer, gap or species name in any of them"
NO_MODEL = "this deployment has no model for the guide"
NO_QUESTION = "write the research question first"
NO_LOOKUP = "this deployment does not look species up"
RUNNING = "a draft is already being made for this guide; wait for it"
NOT_OFFERED = "that choice was not offered for this step"
CHANGED = "the drafted value no longer checks as drafted"
NOT_IN_ANSWER = "a chosen option is not in the answer"

Rows = list[tuple[str, EventKind, dict[str, Any]]]
Offer = dict[str, Any]


# --- the crop: the table first, then NCBI ----------------------------------------------------


def _in_table(names: Sequence[str], crops: Sequence[Crop]) -> Crop | None:
    """The first crop of the table named by one of ``names``, in their order, ignoring case."""
    for name in names:
        for crop in crops:
            if crop.scientific_name.casefold() == name.casefold():
                return crop
    return None


def _crop_block(draft: CropDraft, crop: str, taxon: str, option_id: str) -> DraftBlock:
    answer = {"crop": crop, "crop_taxon": taxon, "cultivar": draft.cultivar, "batch": draft.batch}
    return DraftBlock(answer=answer, reason=draft.reason, option_ids=(option_id,))


def _lookup_offer(found: Lookup, asked_at: float, crops: Sequence[Crop]) -> Offer:
    """The crop step's ``offered`` payload for an answered lookup, as ``lookup_hits`` reads it:
    the hits as NCBI gave them, offered as options (the table's crop for a taxon it has)."""
    return {
        "options": [o.model_dump(mode="json") for o in hit_options(found.hits, crops)],
        "lookup": {
            "terms": list(found.terms),
            "asked_at": asked_at,
            "hits": [hit.model_dump(mode="json") for hit in found.hits],
            "dropped": [item.model_dump(mode="json") for item in found.dropped],
        },
    }


def _unreachable_offer(terms: Sequence[str], asked_at: float) -> Offer:
    names = [term for term in terms if is_scientific_name(term)]  # nothing else is recorded
    lookup = {"terms": names, "asked_at": asked_at, "error": "unavailable"}
    return {"options": [], "lookup": lookup}


async def resolve_crop(
    draft: CropDraft | None,
    *,
    crops: Sequence[Crop],
    taxonomy: NcbiTaxonomy | None,
    asked_at: float,
) -> tuple[DraftBlock, Offer | None]:
    """The crop block for the crop the model named, and the ``offered`` payload to record when
    NCBI was asked (``None`` when it was not). The id comes from ``crops`` first, then from the
    first hit NCBI returns (the table's crop when that hit is a taxon of the table); names
    neither knows are left unverified."""
    if draft is None:
        return DraftBlock(dropped=NO_CROP), None
    names = draft.scientific_names
    known = _in_table(names, crops)
    if known is not None:
        return _crop_block(draft, known.label_en, known.taxon, known.key), None
    unverified = DraftBlock(unverified=names)
    if taxonomy is None:
        return unverified, None
    try:
        found = await taxonomy.lookup(names)
    except (TaxonomyUnavailable, httpx.HTTPError):
        return unverified, _unreachable_offer(names, asked_at)
    offer = _lookup_offer(found, asked_at, crops)
    if not found.hits:
        return unverified, offer
    hit = found.hits[0]
    # A name the table spells otherwise (a synonym, a variant) is still the table's crop: draft
    # that, so accepting it adds no second entry for the same taxon.
    same = crop_of_taxon(hit.curie, crops)
    if same is not None:
        return _crop_block(draft, same.label_en, same.taxon, same.key), offer
    return _crop_block(draft, crop_label(hit), hit.curie, f"ncbi-{hit.taxid}"), offer


def _checked_crop(block: DraftBlock, catalog: Catalog) -> DraftBlock:
    """The crop answer through the crop step's own rules; one that fails is dropped."""
    if block.answer is None:
        return block
    try:
        parsed = parse_answer("crop", block.answer)
    except ValueError as exc:
        return DraftBlock(dropped=str(exc)[:DROPPED_CHARS])
    problems = answer_problems("crop", parsed, catalog)
    if problems:
        return DraftBlock(dropped="; ".join(problems)[:DROPPED_CHARS])
    return block.model_copy(update={"answer": parsed.model_dump(mode="json")})


async def _crop(
    run: "_Guide",
    drafted: CropDraft | None,
    kept: frozenset[StepId],
    sent: Any,
    taxonomy: NcbiTaxonomy | None,
) -> tuple[DraftBlock, Offer | None]:
    """The crop block; ``sent`` is what the model gave for it, so a crop it gave that could not
    be read (a name over the bound, say) is told apart from none at all."""
    if "crop" in kept:
        return DraftBlock(kept=True), None
    if drafted is None and sent is not None:
        return DraftBlock(dropped=UNREADABLE_CROP), None
    block, offer = await resolve_crop(
        drafted,
        crops=CROPS + run.guide.added_crops(),
        taxonomy=taxonomy,
        asked_at=run.guide.clock.now(),
    )
    return _checked_crop(block, run.workflow.catalog), offer


# --- one draft -------------------------------------------------------------------------------


def _call(asked: Asked) -> dict[str, Any]:
    """The record of one model call: what it cost and how it ended, not the draft itself. A
    failed call that still sent a draft (one cut at the token limit) keeps it, bounded."""
    record = asked.model_dump(mode="json", exclude={"tool_input"})
    failed_with_input = not asked.ok and asked.tool_input is not None
    raw = bounded_raw(asked.tool_input) if failed_with_input else None
    return {**record, "superseded": False, "raw": raw, "error": None}


def _invalid(call: Mapping[str, Any], raw: Any, error: str) -> dict[str, Any]:
    """The record of a call whose reply could not be used, with what the model sent."""
    failed = {"ok": False, "reason": REASON_INVALID, "raw": bounded_raw(raw)}
    return {**call, **failed, "error": error[:ERROR_CHARS]}


def _drafts_something(blocks: Mapping[StepId, DraftBlock]) -> bool:
    """Whether a block the draft was asked for came back as an answer, a gap or names to verify.
    A reply with none of these drafted nothing; a draft with every block kept asked for nothing."""
    asked = [block for block in blocks.values() if not block.kept]
    found = [b for b in asked if b.answer is not None or b.gap is not None or b.unverified]
    return not asked or bool(found)


def _saved_after(events: Sequence[GuideEvent], seq: int) -> bool:
    return any(event.kind == "saved" and event.seq > seq for event in events)


async def _rows(
    run: "_Guide",
    session: GuideSession,
    head: DraftHead,
    asked: Asked,
    kept: frozenset[StepId],
    hypothesis: str,
    kept_analysis: Mapping[str, Any] | None,
    kept_treatments: Mapping[str, Any] | None = None,
    *,
    taxonomy: NcbiTaxonomy | None,
) -> Rows:
    """What one call comes to: only its record when it failed, drafted nothing or a save landed
    while it ran; otherwise the NCBI lookup (if one was made), the record and one event per
    block. A failed record has no blocks, so the page keeps showing the last good draft.
    ``kept_analysis`` sizes the drafted scale when the analysis is kept, and the drafted tents
    are checked against ``kept_treatments`` when the treatments are kept. Only ``taxonomy`` is
    awaited: without one this runs to its end at once, and a crop not in the table stays
    unverified."""
    events = run.guide.events(session.session_id)
    call = _call(asked)
    if _saved_after(events, head.based_on):
        return draft_events(head, {**call, "superseded": True}, {})
    if not asked.ok:
        return draft_events(head, call, {})
    sent = asked.tool_input or {}  # an ok call always carries an object
    try:
        drafted, crop = read_draft(
            sent,
            question=head.question,
            hypothesis=hypothesis,
            kept=kept,
            catalog=run.workflow.catalog,
            declared_before=run.base(session, events).declared_before,
            kept_analysis=kept_analysis,
            kept_treatments=kept_treatments,
        )
    except ValueError as exc:
        return draft_events(head, _invalid(call, sent, str(exc)), {})
    crop_block, offer = await _crop(run, crop, kept, sent.get("crop"), taxonomy)
    if _saved_after(run.guide.events(session.session_id), head.based_on):  # during the lookup
        return draft_events(head, {**call, "superseded": True}, {})
    blocks = {**drafted, "crop": with_raw(crop_block, sent.get("crop"))}
    lookup: Rows = [] if offer is None else [("crop", "offered", offer)]
    if not _drafts_something(blocks):
        return lookup + draft_events(head, _invalid(call, sent, NOTHING_DRAFTED), {})
    return lookup + draft_events(head, call, blocks)


def _own_hypothesis(picked: Chosen) -> str:
    """The hypothesis the researcher wrote. One still as the draft gave it is not theirs, so it is
    neither sent as filled nor kept: the model drafts it again."""
    drafted = "hypothesis" in ((picked.suggestion or {}).get("fields") or ())
    return "" if drafted else picked.answer.get("hypothesis", "")


def _message(
    run: "_Guide", session: GuideSession, question: str, hypothesis: str, kept: Mapping[StepId, Any]
) -> str:
    return draft_message(
        question=question,
        hypothesis=hypothesis,
        lang=session.lang,
        catalog=run.workflow.catalog,
        crops=CROPS + run.guide.added_crops(),
        kept=kept,
    )


async def _draft(run: "_Guide", session: GuideSession, actor: Actor) -> dict[str, Any]:
    advisor = run.services.advisor
    if advisor is None:
        raise Denied("state", NO_MODEL, reason="guide_model_off")
    events = run.guide.events(session.session_id)
    chosen = latest_chosen(events)
    if "question" not in chosen:
        raise rejected(NO_QUESTION, reason="guide_answer_invalid", params={"step": "question"})
    head = new_head(events, chosen["question"].answer["question"])
    hypothesis = _own_hypothesis(chosen["question"])
    kept = kept_steps(events)
    answers = {step: chosen[step].answer for step in kept}
    user = _message(run, session, head.question, hypothesis, answers)
    # One paid call at a time per session, whichever tab asks: nothing above awaits, so the check
    # and the claim cannot be split by another request.
    if session.session_id in run.drafting:
        raise Denied("state", RUNNING, reason="guide_draft_running")
    with run.guide.db.transaction():  # refused now if another program holds the draft's database:
        pass  # nothing has been paid for yet
    run.drafting.add(session.session_id)
    try:
        asked = await advisor.ask(session.project_id, user, DRAFT_TOOL)
        facts = (run, session, head, asked, kept, hypothesis)
        chosen_too = (answers.get("analysis"), answers.get("treatments"))
        what = f"the draft of guide session {session.session_id} (cost {asked.cost:g})"

        def store(rows: Rows) -> None:
            _store(run, session, head, asked, rows, actor)

        # Paid for from here on. A lock is waited out, and meanwhile the session shows as being
        # drafted; a stop stores what there is, without the species lookup it interrupted.
        try:
            rows = await _rows(*facts, *chosen_too, taxonomy=run.services.taxonomy)
        except asyncio.CancelledError:
            bare = await _rows(*facts, *chosen_too, taxonomy=None)  # with no lookup: no wait
            write_once(run.guide.db, lambda: store(bare), what)
            raise
        await when_free(run.guide.db, lambda: store(rows), what)
    finally:
        run.drafting.discard(session.session_id)
    return run.view(session, actor)


def _store(
    run: "_Guide", session: GuideSession, head: DraftHead, asked: Asked, rows: Rows, actor: Actor
) -> None:
    """Record the draft, in the caller's transaction. A save that landed while it waited for the
    database supersedes it, like one that landed during the call."""
    if _saved_after(run.guide.events(session.session_id), head.based_on):
        rows = draft_events(head, {**_call(asked), "superseded": True}, {})
    run.guide.append_many(session.session_id, rows, actor.id)


# --- accepting the draft ---------------------------------------------------------------------


def _refused(step: str, message: str):
    return rejected(message, reason="guide_answer_invalid", params={"step": step})


def _chosen(
    run: "_Guide",
    session: GuideSession,
    block: Shown,
    events: Sequence[GuideEvent],
    declared: frozenset[str],
) -> dict[str, Any]:
    """The ``chosen`` payload for one drafted block, after the checks ``choose`` makes."""
    step, answer = block.step, block.answer or {}
    options = run.offered(session, step, tuple(events)).options
    if not set(block.option_ids) <= {o.id for o in options}:
        raise _refused(step, NOT_OFFERED)
    checked = run._checked(step, answer, declared)
    if checked != answer:
        raise _refused(step, CHANGED)
    picked = [o for o in options if o.id in block.option_ids]
    if not all(option_in_answer(step, o, checked) for o in picked):
        raise _refused(step, NOT_IN_ANSWER)
    return {
        "answer": checked,
        "source": block.source,
        "option_ids": list(block.option_ids),
        "suggestion": block.suggestion,
    }


def _accept(run: "_Guide", session: GuideSession, actor: Actor) -> dict[str, Any]:
    """Record every block still shown from the draft as the researcher's choice, or none."""
    events = run.guide.events(session.session_id)
    blocks = [b for b in shown_blocks(events) if b.origin == "draft"]
    if any(b.stale for b in blocks):
        raise Denied("state", "the draft is for an older question", reason="guide_draft_stale")
    declared = run.base(session, events).declared_before
    rows: Rows = [(b.step, "chosen", _chosen(run, session, b, events, declared)) for b in blocks]
    if rows:
        crop_ids = tuple(i for b in blocks if b.step == "crop" for i in b.option_ids)
        with run.guide.db.transaction():
            run.guide.append_many(session.session_id, rows, actor.id)
            run._keep_lookups(crop_ids, tuple(events), actor)
    return run.view(session, actor)


# --- the lookup the researcher asks for ------------------------------------------------------


class LookupIn(Body):
    names: tuple[ScientificName, ...] = Field(min_length=1, max_length=MAX_NAMES)


async def _lookup(
    run: "_Guide", session: GuideSession, body: LookupIn, actor: Actor
) -> dict[str, Any]:
    """Ask NCBI for scientific names and record the answer as an offer of the crop step."""
    taxonomy = run.services.taxonomy
    if taxonomy is None:
        raise Denied("state", NO_LOOKUP, reason="guide_lookup_off")
    asked_at = run.guide.clock.now()
    error: str | None = None
    try:
        found = await taxonomy.lookup(body.names)
    except (TaxonomyUnavailable, httpx.HTTPError):
        offer, error = _unreachable_offer(body.names, asked_at), "guide_lookup_unavailable"
        refused = [DroppedTaxon(term=n, reason="bad_name") for n in body.names]
        dropped = [d.model_dump(mode="json") for d in refused if not is_scientific_name(d.term)]
    else:
        offer = _lookup_offer(found, asked_at, CROPS + run.guide.added_crops())
        dropped = offer["lookup"]["dropped"]
    event = run.guide.append(session.session_id, "crop", "offered", offer, actor.id)
    return {"seq": event.seq, "options": offer["options"], "dropped": dropped, "error": error}


def add_guide_draft_routes(router: APIRouter, operator: "Dependency", run: "_Guide") -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.post("/guide/sessions/{session_id}/draft")
    async def draft_session(session_id: PathId, actor: Operator):
        return await _draft(run, run.session(session_id, actor, write=True), actor)

    @router.post("/guide/sessions/{session_id}/accept")
    async def accept_draft(session_id: PathId, actor: Operator):
        return _accept(run, run.session(session_id, actor, write=True), actor)

    @router.post("/guide/sessions/{session_id}/lookup")
    async def look_up(session_id: PathId, body: LookupIn, actor: Operator):
        return await _lookup(run, run.session(session_id, actor, write=True), body, actor)
