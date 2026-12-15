"""What each block of the one-page draft shows, worked out from the guide's events. A draft is a
``suggested`` call record plus one ``suggested`` event per block; a block shows the draft's answer
unless the operator chose it after the draft read the session. Nothing here is stored."""

import secrets
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from growbridge.archive.models import Model
from growbridge.guide.draft import Chosen, Source, latest_chosen, step_states
from growbridge.guide.draft_tool import DraftBlock, ScaleSizing
from growbridge.guide.steps import ANSWERED, DEPENDS_ON, StepId
from growbridge.guide.store import EventKind, GuideEvent


class DraftHead(Model):
    draft_id: str
    based_on: int
    question: str


class DraftInfo(Model):
    draft_id: str
    based_on: int
    question: str
    seq: int
    at: float
    ok: bool
    reason: str | None
    superseded: bool
    stale: bool


class Shown(Model):
    step: StepId
    answer: dict[str, Any] | None = None
    source: Source | None = None
    origin: Literal["draft", "chosen"] | None = None
    seq: int | None = None
    option_ids: tuple[str, ...] = ()
    reason: str = ""
    gap: str | None = None
    dropped: str | None = None
    entries: tuple[dict[str, Any], ...] = ()
    entries_dropped: tuple[dict[str, str], ...] = ()
    draft: str | None = None
    unverified: tuple[str, ...] = ()
    stale: bool = False
    needs_review: bool = False
    suggestion: dict[str, Any] | None = None
    sizing: ScaleSizing | None = None  # how a drafted scale was sized; the page names its sd


def new_head(events: Sequence[GuideEvent], question: str) -> DraftHead:
    based_on = events[-1].seq if events else 0
    return DraftHead(draft_id="d-" + secrets.token_hex(6), based_on=based_on, question=question)


def draft_events(
    head: DraftHead, call: Mapping[str, Any], blocks: Mapping[StepId, DraftBlock]
) -> list[tuple[str, EventKind, dict[str, Any]]]:
    """The call record on the ``question`` step, then one event per block in step order."""
    base = {"draft": head.draft_id, "based_on": head.based_on, "question": head.question}
    out: list[tuple[str, EventKind, dict[str, Any]]] = [
        ("question", "suggested", {**base, "call": dict(call)})
    ]
    for step in ANSWERED:
        if step in blocks:
            out.append((step, "suggested", {**base, "block": blocks[step].model_dump(mode="json")}))
    return out


def _question_text(events: Sequence[GuideEvent]) -> str | None:
    picked = latest_chosen(events).get("question")
    return None if picked is None else picked.answer.get("question")


def _calls(events: Sequence[GuideEvent]) -> list[DraftInfo]:
    """The call records not superseded, each judged stale against the current question."""
    current = _question_text(events)
    found = []
    for event in events:
        call = event.payload.get("call")
        if event.kind != "suggested" or call is None or call.get("superseded"):
            continue
        asked = event.payload["question"]
        found.append(
            DraftInfo(
                draft_id=event.payload["draft"],
                based_on=event.payload["based_on"],
                question=asked,
                seq=event.seq,
                at=event.at,
                ok=bool(call.get("ok")),
                reason=call.get("reason"),
                superseded=False,
                stale=current is not None and current != asked,
            )
        )
    return found


def _newest(calls: Sequence[DraftInfo]) -> DraftInfo | None:
    return max(calls, key=lambda c: (c.based_on, c.seq), default=None)


def latest_draft(events: Sequence[GuideEvent]) -> DraftInfo | None:
    """The newest call that was not superseded, failed or not; for the page's status line."""
    return _newest(_calls(events))


def _draft_blocks(events: Sequence[GuideEvent], draft_id: str) -> dict[str, tuple[int, DraftBlock]]:
    found: dict[str, tuple[int, DraftBlock]] = {}
    for event in events:
        block = event.payload.get("block")
        if event.kind == "suggested" and block is not None and event.payload["draft"] == draft_id:
            if event.step not in found or found[event.step][0] < event.seq:
                found[event.step] = (event.seq, DraftBlock(**block))
    return found


def _drafted(step: StepId, info: DraftInfo, block: DraftBlock, seq: int, picked: Chosen | None):
    """The draft's answer for ``step`` when the operator did not choose after it started."""
    if block.answer is None or (picked is not None and picked.seq > info.based_on):
        return None
    answer = dict(block.answer)
    fields = sorted(answer)
    source: Source = "model"
    if step == "question":
        text = picked.answer["question"] if picked else info.question
        answer = {"question": text, "hypothesis": answer.get("hypothesis", "")}
        fields, source = ["hypothesis"], "own"
    return Shown(
        step=step,
        answer=answer,
        source=source,
        origin="draft",
        seq=seq,
        option_ids=block.option_ids,
        reason=block.reason,
        stale=info.stale,
        suggestion={"draft": info.draft_id, "seq": seq, "fields": fields},
        sizing=block.sizing,
    )


def _needs_review(step: StepId, info: DraftInfo, chosen: Mapping[StepId, Chosen]) -> bool:
    return any(
        dep in chosen and chosen[dep].seq > info.based_on for dep in DEPENDS_ON.get(step, ())
    )


def shown_blocks(events: Sequence[GuideEvent]) -> tuple[Shown, ...]:
    chosen = latest_chosen(events)
    reviewing = {s.step: s.status == "needs_review" for s in step_states(events)}
    info = _newest([c for c in _calls(events) if c.ok])
    drafted = _draft_blocks(events, info.draft_id) if info else {}
    out = []
    for step in ANSWERED:
        picked = chosen.get(step)
        seq, block = drafted.get(step, (0, None))
        shown = _drafted(step, info, block, seq, picked) if info and block else None
        if shown is not None:
            out.append(shown.model_copy(update={"needs_review": _needs_review(step, info, chosen)}))
            continue
        base = Shown(step=step, needs_review=reviewing[step])
        if picked is not None:
            base = base.model_copy(
                update={
                    "answer": picked.answer,
                    "source": picked.source,
                    "origin": "chosen",
                    "seq": picked.seq,
                    "option_ids": picked.option_ids,
                    # which fields of the choice are still as drafted, e.g. a confirmed hypothesis
                    "suggestion": picked.suggestion,
                }
            )
        if block is not None:
            base = base.model_copy(
                update={
                    "gap": block.gap or None,
                    "dropped": block.dropped,
                    "entries": block.entries,
                    "entries_dropped": block.entries_dropped,
                    "draft": info.draft_id,
                    "unverified": block.unverified,
                }
            )
        out.append(base)
    return tuple(out)


def shown_answers(events: Sequence[GuideEvent]) -> dict[StepId, Chosen]:
    return {
        s.step: Chosen(
            step=s.step,
            answer=s.answer,
            source=s.source,  # type: ignore[arg-type]
            option_ids=s.option_ids,
            seq=s.seq,  # type: ignore[arg-type]
        )
        for s in shown_blocks(events)
        if s.answer is not None
    }


def kept_steps(events: Sequence[GuideEvent]) -> frozenset[StepId]:
    return frozenset(
        step
        for step, picked in latest_chosen(events).items()
        if step != "question" and picked.source in ("own", "system")
    )
