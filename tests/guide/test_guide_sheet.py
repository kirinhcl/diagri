from growbridge.guide.draft_tool import DraftBlock
from growbridge.guide.sheet import (
    draft_events,
    kept_steps,
    latest_draft,
    new_head,
    shown_answers,
    shown_blocks,
)
from growbridge.guide.store import GuideEvent

MEASURES = {"variables": ["height"], "primary_endpoint": "height"}
OTHER_MEASURES = {"variables": ["leaf_area"], "primary_endpoint": "leaf_area"}
SCALE = {"layout": "series", "units": ["t1"], "blocks": 2, "stages": ["veg"]}
OK = {"ok": True, "reason": None, "superseded": False}


def ev(seq, step, kind, payload, actor="alice"):
    return GuideEvent(
        session_id="s", seq=seq, step=step, kind=kind, payload=payload, actor=actor, at=float(seq)
    )


def chosen(seq, step, answer, source="own"):
    return ev(seq, step, "chosen", {"answer": answer, "source": source, "option_ids": []})


def draft(seq, based_on, blocks, question="Q?", call=None, draft_id="d-1"):
    """A call record at ``seq`` followed by one event per block."""
    base = {"draft": draft_id, "based_on": based_on, "question": question}
    out = [ev(seq, "question", "suggested", {**base, "call": call or OK}, "model")]
    for i, (step, block) in enumerate(blocks.items(), start=1):
        out.append(
            ev(
                seq + i,
                step,
                "suggested",
                {**base, "block": block.model_dump(mode="json")},
                "model",
            )
        )
    return out


def block(answer=None, **kw):
    return DraftBlock(answer=answer, **kw)


def by_step(events):
    return {s.step: s for s in shown_blocks(events)}


Q = chosen(1, "question", {"question": "Q?", "hypothesis": ""})


def test_a_draft_shows_over_a_choice_made_before_it_started():
    events = [
        Q,
        chosen(2, "measures", MEASURES, "carried"),
        *draft(3, 2, {"measures": block(OTHER_MEASURES)}),
    ]
    shown = by_step(events)["measures"]
    assert shown.answer == OTHER_MEASURES and shown.origin == "draft" and shown.source == "model"
    assert shown.suggestion == {
        "draft": "d-1",
        "seq": 4,
        "fields": ["primary_endpoint", "variables"],
    }


def test_a_choice_made_while_drafting_is_not_covered():
    events = [
        Q,
        chosen(2, "measures", MEASURES, "carried"),
        chosen(4, "measures", MEASURES),
        *draft(5, 2, {"measures": block(OTHER_MEASURES)}),
    ]
    shown = by_step(events)["measures"]
    assert shown.answer == MEASURES and shown.origin == "chosen"


def test_a_changed_question_makes_the_draft_stale():
    events = [
        Q,
        *draft(2, 1, {"measures": block(MEASURES)}),
        chosen(5, "question", {"question": "New?", "hypothesis": ""}),
    ]
    assert latest_draft(events).stale
    assert by_step(events)["measures"].stale


def test_a_changed_hypothesis_alone_is_not_stale():
    events = [
        Q,
        *draft(2, 1, {"measures": block(MEASURES)}),
        chosen(5, "question", {"question": "Q?", "hypothesis": "H"}),
    ]
    assert not latest_draft(events).stale


def test_the_newest_of_two_overlapping_drafts_wins():
    new = draft(5, 3, {"measures": block(OTHER_MEASURES)}, draft_id="d-new")
    old = draft(7, 2, {"measures": block(MEASURES), "scale": block(SCALE)}, draft_id="d-old")
    shown = by_step([Q, *new, *old])
    assert shown["measures"].answer == OTHER_MEASURES
    assert shown["scale"].answer is None


def test_a_newer_draft_replaces_an_older_one_entirely():
    old = draft(2, 1, {"scale": block(SCALE)}, draft_id="d-old")
    new = draft(5, 4, {"scale": block(None, dropped="no")}, draft_id="d-new")
    shown = by_step([Q, *old, *new])["scale"]
    assert shown.answer is None and shown.dropped == "no"


def test_a_gap_shows_the_earlier_choice_with_the_note():
    events = [
        Q,
        chosen(2, "measures", MEASURES),
        *draft(3, 2, {"measures": block(None, gap="need a sensor"), "scale": block(None, gap="")}),
    ]
    shown = by_step(events)
    assert shown["measures"].answer == MEASURES and shown["measures"].gap == "need a sensor"
    assert shown["scale"].gap is None


def test_a_failed_draft_shows_the_choices():
    failed = draft(3, 2, {}, call={"ok": False, "reason": "timeout", "superseded": False})
    events = [Q, chosen(2, "measures", MEASURES), *failed]
    assert by_step(events)["measures"].origin == "chosen"
    assert latest_draft(events).ok is False


def test_a_failed_redraft_keeps_the_earlier_good_draft():
    good = draft(2, 2, {"measures": block(OTHER_MEASURES)}, draft_id="d-good")
    bad = draft(
        7, 5, {}, call={"ok": False, "reason": "budget", "superseded": False}, draft_id="d-bad"
    )
    events = [Q, *good, *bad]
    assert latest_draft(events).ok is False
    assert by_step(events)["measures"].answer == OTHER_MEASURES


def test_a_superseded_draft_is_ignored():
    gone = draft(2, 1, {"measures": block(MEASURES)}, call={**OK, "superseded": True})
    events = [Q, *gone]
    assert latest_draft(events) is None
    assert by_step(events)["measures"].answer is None


def test_the_question_block_takes_the_hypothesis_from_the_draft():
    events = [Q, *draft(2, 1, {"question": block({"hypothesis": "More light helps"})})]
    shown = by_step(events)["question"]
    assert shown.answer == {"question": "Q?", "hypothesis": "More light helps"}
    assert shown.source == "own" and shown.suggestion["fields"] == ["hypothesis"]


def test_a_dependency_chosen_after_the_draft_marks_it_for_review():
    events = [
        Q,
        *draft(2, 1, {"analysis": block({"a": 1}), "scale": block(SCALE)}),
        chosen(9, "treatments", {"treatments": []}),
    ]
    shown = by_step(events)
    assert shown["analysis"].needs_review and shown["scale"].needs_review
    assert not shown["measures"].needs_review


def test_kept_steps_are_own_or_system_choices():
    events = [
        Q,
        chosen(2, "crop", {"crop": "x"}, "system"),
        chosen(3, "measures", MEASURES, "carried"),
        chosen(4, "scale", SCALE, "model"),
        chosen(5, "treatments", {"t": 1}, "own"),
    ]
    assert kept_steps(events) == {"crop", "treatments"}


def test_shown_answers_turn_draft_blocks_into_model_choices():
    events = [Q, *draft(2, 1, {"measures": block(OTHER_MEASURES, option_ids=("v1",))})]
    got = shown_answers(events)
    assert got["measures"].source == "model" and got["measures"].seq == 3
    assert got["measures"].option_ids == ("v1",)
    assert got["question"].source == "own"


def test_draft_events_round_trip():
    head = new_head([Q], "Q?")
    assert head.based_on == 1 and head.draft_id.startswith("d-") and new_head([], "x").based_on == 0
    call = {**OK, "model": "m"}
    written = draft_events(
        head, call, {"scale": block(SCALE, unverified=("x",)), "measures": block(MEASURES)}
    )
    assert [w[0] for w in written] == ["question", "measures", "scale"]
    events = [Q] + [
        ev(i, step, kind, payload) for i, (step, kind, payload) in enumerate(written, start=2)
    ]
    info = latest_draft(events)
    assert info.draft_id == head.draft_id and info.ok and info.based_on == 1
    shown = by_step(events)
    assert shown["scale"].answer == SCALE and shown["scale"].origin == "draft"
    assert shown["measures"].answer == MEASURES


def test_an_old_gap_event_without_entries_still_shows():
    old = {"gap": "EC", "reason": "r", "answer": None, "dropped": None, "unverified": []}
    base = {"draft": "d-1", "based_on": 1, "question": "Q?"}
    events = [
        Q,
        ev(2, "question", "suggested", {**base, "call": OK}, "model"),
        ev(3, "measures", "suggested", {**base, "block": old}, "model"),
    ]
    shown = by_step(events)
    assert shown["measures"].gap == "EC" and shown["measures"].entries == ()


def test_entries_reach_the_shown_block():
    entry = {"id": "leaf_spad", "kind": "manual"}
    dropped = ({"id": "x", "problem": "id: duplicate"},)
    events = [
        Q,
        *draft(2, 1, {"measures": block(gap="g", entries=(entry,), entries_dropped=dropped)}),
    ]
    shown = by_step(events)["measures"]
    assert shown.entries == (entry,) and shown.entries_dropped == dropped


def test_a_gap_block_names_the_ok_draft_it_came_from_after_a_failed_redraft():
    entry = {"id": "leaf_spad", "kind": "manual"}
    good = draft(2, 1, {"measures": block(gap="g", entries=(entry,))}, draft_id="d-good")
    bad = draft(
        7, 5, {}, call={"ok": False, "reason": "budget", "superseded": False}, draft_id="d-bad"
    )
    events = [Q, *good, *bad]
    shown = by_step(events)["measures"]
    assert shown.entries == (entry,)
    assert shown.draft == "d-good"
    assert latest_draft(events).draft_id == "d-bad"
