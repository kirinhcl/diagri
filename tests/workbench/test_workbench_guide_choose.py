"""Choosing a block of the draft, and choosing a crop NCBI returned."""

from datetime import UTC, datetime

import pytest
from test_workbench_guide import ANSWERS, GUIDE, choose, detail, new_project, start
from workbench_support import Bench

from growbridge.guide.draft_tool import DraftBlock
from growbridge.guide.sheet import DraftHead, draft_events

HEAD = DraftHead(draft_id="d-0a1b2c3d4e5f", based_on=0, question="Does light matter?")
CALL_OK = {"ok": True, "reason": None, "model": "m", "stop_reason": "tool_use"}
MEASURES = {"variables": ["canopy_area_growth"], "primary_endpoint": "canopy_area_growth"}
HIT = {"taxid": 1759395, "scientific_name": "Lactuca sativa var. test", "rank": "varietas"}
STAMP = datetime(2026, 11, 30, 12, tzinfo=UTC)


def drafted(bench: Bench, sid: str, blocks: dict) -> None:
    events = draft_events(HEAD, CALL_OK, blocks)
    bench.guide.append_many(sid, events, "op")


def seq_of_block(bench: Bench, sid: str, step: str) -> int:
    found = [
        e.seq
        for e in bench.guide.events(sid)
        if e.kind == "suggested" and e.step == step and "block" in e.payload
    ]
    return found[-1]


def last_event(bench: Bench, sid: str, kind: str):
    return [e for e in bench.guide.events(sid) if e.kind == kind][-1]


def with_ref(step: str, answer: dict, n: int, **extra) -> dict:
    return {"answer": answer, **extra, "suggestion": {"draft": HEAD.draft_id, "seq": n}}


def post_choose(bench, operator, sid, step, body):
    return bench.post(operator, f"{GUIDE}/{sid}/steps/{step}/choose", body)


@pytest.fixture
def sid(bench, operator) -> str:
    return start(bench, operator, new_project(bench, operator))


def test_confirming_a_drafted_block_unchanged_records_model(bench, operator, sid):
    drafted(bench, sid, {"measures": DraftBlock(answer=MEASURES)})
    n = seq_of_block(bench, sid, "measures")

    r = post_choose(bench, operator, sid, "measures", with_ref("measures", MEASURES, n))

    chosen = last_event(bench, sid, "chosen").payload
    assert r.status_code == 200
    assert chosen["source"] == "model"
    assert chosen["suggestion"] == {
        "draft": HEAD.draft_id,
        "seq": n,
        "fields": ["primary_endpoint", "variables"],
    }


def test_an_edited_drafted_block_is_own_and_names_the_kept_fields(bench, operator, sid):
    both = ["canopy_area_growth", "height"]
    draft = {"variables": both, "primary_endpoint": "canopy_area_growth"}
    drafted(bench, sid, {"measures": DraftBlock(answer=draft)})
    n = seq_of_block(bench, sid, "measures")
    edited = {"variables": both, "primary_endpoint": "height"}

    r = post_choose(bench, operator, sid, "measures", with_ref("measures", edited, n))

    chosen = last_event(bench, sid, "chosen").payload
    assert r.status_code == 200
    assert chosen["source"] == "own"
    assert chosen["suggestion"]["fields"] == ["variables"]


def test_a_hypothesis_from_the_draft_is_named_but_the_question_stays_own(bench, operator, sid):
    drafted(bench, sid, {"question": DraftBlock(answer={"hypothesis": "More light, more area."})})
    n = seq_of_block(bench, sid, "question")
    answer = {"question": "Does light matter?", "hypothesis": "More light, more area."}

    r = post_choose(bench, operator, sid, "question", with_ref("question", answer, n))

    chosen = last_event(bench, sid, "chosen").payload
    assert r.status_code == 200
    assert chosen["source"] == "own"
    assert chosen["suggestion"]["fields"] == ["hypothesis"]


def test_a_draft_ref_of_another_step_is_refused(bench, operator, sid):
    drafted(bench, sid, {"measures": DraftBlock(answer=MEASURES)})
    n = seq_of_block(bench, sid, "measures")
    before = len(bench.guide.events(sid))

    r = post_choose(bench, operator, sid, "analysis", with_ref("analysis", ANSWERS["analysis"], n))

    assert r.status_code == 422
    assert detail(r)["reason"] == "guide_answer_invalid"
    assert len(bench.guide.events(sid)) == before


def lookup_offer(bench: Bench, sid: str) -> None:
    payload = {
        "options": [],
        "lookup": {"terms": ["x"], "asked_at": STAMP.timestamp(), "hits": [HIT], "dropped": []},
    }
    bench.guide.append_many(sid, [("crop", "offered", payload)], "op")


def crop_answer() -> dict:
    return {"crop": "Lactuca sativa var. test", "crop_taxon": "NCBITaxon:1759395"}


def test_a_lookup_option_can_be_chosen_and_joins_the_crop_table(bench, operator, sid):
    lookup_offer(bench, sid)
    at = [e for e in bench.guide.events(sid) if e.kind == "offered"][-1].at
    day = datetime.fromtimestamp(at, UTC).date().isoformat()

    r = choose(bench, operator, sid, "crop", crop_answer(), ["ncbi-1759395"])

    assert r.status_code == 200
    assert last_event(bench, sid, "chosen").payload["source"] == "system"
    added = {c.taxon: c for c in bench.guide.added_crops()}
    assert "NCBITaxon:1759395" in added
    row = bench.guide.db.query("SELECT checked_on FROM guide_crops")[0]
    assert row["checked_on"] == day
    other = start(bench, operator, new_project(bench, operator))
    ids = {o["id"] for o in operator.get(f"{GUIDE}/{other}/steps/crop").json()["options"]}
    assert "ncbi-1759395" in ids


def test_a_lookup_option_from_another_session_is_refused(bench, operator, sid):
    other = start(bench, operator, new_project(bench, operator))
    lookup_offer(bench, other)

    r = choose(bench, operator, sid, "crop", crop_answer(), ["ncbi-1759395"])

    assert r.status_code == 422
    assert bench.guide.added_crops() == ()


def test_step_options_include_this_sessions_lookups(bench, operator, sid):
    lookup_offer(bench, sid)

    body = operator.get(f"{GUIDE}/{sid}/steps/crop").json()

    assert "ncbi-1759395" in {o["id"] for o in body["options"]}
