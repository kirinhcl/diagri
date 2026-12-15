"""Accepting a reviewed draft, and looking a species up by hand."""

# ruff: noqa: F811, F401  (the fixtures of the draft tests are imported and used by name)

import httpx
import pytest
from test_workbench_guide import ANSWERS, GUIDE, choose, detail, new_project, start
from test_workbench_guide_draft import (
    DRAFT,
    LETTUCE,
    QUESTION,
    ROMAINE_NAME,
    SYNONYM,
    bench,
    blocks_of,
    ncbi,
    ncbi_error,
    pid,
    post_draft,
    questioned,
    raw,
    replies,
    replies_of,
    scripted,
    sid,
    with_crop,
)
from vocab_support import bare_packaged_text
from workbench_support import SECRET, Bench

from growbridge.guide.draft import latest_chosen
from growbridge.guide.services import GuideServices
from growbridge.guide.steps import ANSWERED
from growbridge.vocab import load_catalog

OLD_METHOD = 'method = "Canopy area from top-view images, change per day"\nrefs = []'


def accept(bench: Bench, client, sid: str, **kwargs):
    return bench.post(client, f"{GUIDE}/{sid}/accept", {}, **kwargs)


def lookup(bench: Bench, client, sid: str, *names: str, **kwargs):
    return bench.post(client, f"{GUIDE}/{sid}/lookup", {"names": list(names)}, **kwargs)


def drafted(bench: Bench, client, sid: str) -> None:
    questioned(bench, client, sid)
    assert post_draft(bench, client, sid).status_code == 200


def chosen_count(bench: Bench, sid: str) -> int:
    return sum(e.kind == "chosen" for e in bench.guide.events(sid))


def test_accepting_writes_the_drafted_blocks_as_model_choices(bench, operator, sid):
    drafted(bench, operator, sid)

    view = accept(bench, operator, sid).json()

    chosen = latest_chosen(bench.guide.events(sid))
    assert {s: c.source for s, c in chosen.items()} == {
        "question": "own",
        "crop": "model",
        "treatments": "model",
        "measures": "model",
        "analysis": "model",
        "scale": "model",
    }
    assert all(b["origin"] == "chosen" for b in view["sheet"]["blocks"])
    assert chosen["crop"].option_ids == ("lettuce",)


def test_accepted_choices_say_which_draft_they_came_from(bench, operator, sid):
    drafted(bench, operator, sid)
    shown = blocks_of(operator.get(f"{GUIDE}/{sid}").json())

    accept(bench, operator, sid)

    written = {e.step: e.payload for e in bench.guide.events(sid) if e.kind == "chosen"}
    for step in ANSWERED:
        assert written[step]["suggestion"] == shown[step]["suggestion"], step
    assert written["question"]["suggestion"]["fields"] == ["hypothesis"]
    assert written["question"]["answer"] == {
        "question": QUESTION["question"],
        "hypothesis": DRAFT["hypothesis"],
    }


def test_a_stale_draft_cannot_be_accepted(bench, operator, sid):
    drafted(bench, operator, sid)
    changed = {"question": "Does less light slow canopy growth?", "hypothesis": ""}
    assert choose(bench, operator, sid, "question", changed).status_code == 200
    before = chosen_count(bench, sid)

    r = accept(bench, operator, sid)

    assert r.status_code == 409 and detail(r)["reason"] == "guide_draft_stale"
    assert chosen_count(bench, sid) == before


def test_one_block_that_no_longer_checks_writes_nothing(bench, operator, sid, monkeypatch):
    drafted(bench, operator, sid)
    old = bare_packaged_text().replace(
        OLD_METHOD, OLD_METHOD.replace("refs", "deprecated = true\nrefs")
    )
    monkeypatch.setattr(bench.workflow, "catalog", load_catalog(old))
    before = len(bench.guide.events(sid))

    r = accept(bench, operator, sid)

    assert r.status_code == 422 and detail(r)["reason"] == "guide_answer_invalid"
    assert len(bench.guide.events(sid)) == before


@pytest.mark.parametrize("raw", [with_crop(ROMAINE_NAME)])
def test_accepting_an_ncbi_crop_adds_it_to_the_crop_table(bench, operator, sid):
    drafted(bench, operator, sid)
    assert bench.guide.added_crops() == ()

    view = accept(bench, operator, sid).json()

    (crop,) = bench.guide.added_crops()
    assert crop.taxon == "NCBITaxon:1759395" and crop.scientific_name == ROMAINE_NAME
    assert latest_chosen(bench.guide.events(sid))["crop"].option_ids == ("ncbi-1759395",)
    assert blocks_of(view)["crop"]["origin"] == "chosen"


def test_blocks_the_user_chose_are_left_as_they_are(bench, operator, sid):
    questioned(bench, operator, sid)
    assert choose(bench, operator, sid, "analysis", ANSWERS["analysis"]).status_code == 200
    assert post_draft(bench, operator, sid).status_code == 200
    mine = [e.seq for e in bench.guide.events(sid) if e.kind == "chosen" and e.step == "analysis"]

    accept(bench, operator, sid)

    events = bench.guide.events(sid)
    assert [e.seq for e in events if e.kind == "chosen" and e.step == "analysis"] == mine
    assert latest_chosen(events)["analysis"].source == "own"
    assert latest_chosen(events)["scale"].source == "model"


def test_accepting_twice_writes_nothing_the_second_time(bench, operator, sid):
    drafted(bench, operator, sid)
    accept(bench, operator, sid)
    before = len(bench.guide.events(sid))

    r = accept(bench, operator, sid)

    assert r.status_code == 200 and len(bench.guide.events(sid)) == before


def test_accepting_without_a_draft_writes_nothing(bench, operator, sid):
    questioned(bench, operator, sid)
    before = len(bench.guide.events(sid))

    r = accept(bench, operator, sid)

    assert r.status_code == 200 and len(bench.guide.events(sid)) == before


@pytest.mark.parametrize("scripted", [None])
def test_lookup_works_without_a_model(bench, operator, sid, ncbi):
    r = lookup(bench, operator, sid, ROMAINE_NAME)

    body = r.json()
    assert r.status_code == 200 and body["error"] is None and body["dropped"] == []
    assert [o["id"] for o in body["options"]] == ["ncbi-1759395"]
    (event,) = [e for e in bench.guide.events(sid) if e.kind == "offered"]
    assert event.seq == body["seq"] and event.step == "crop"
    assert event.payload["lookup"]["terms"] == [ROMAINE_NAME]
    options = operator.get(f"{GUIDE}/{sid}/steps/crop").json()["options"]
    assert "ncbi-1759395" in {o["id"] for o in options}


def test_lookup_names_that_are_not_scientific_are_dropped(bench, operator, sid, ncbi):
    body = lookup(bench, operator, sid, "romaine lettuce").json()

    assert body["options"] == [] and body["error"] is None
    assert [d["term"] for d in body["dropped"]] == ["romaine lettuce"]
    assert ncbi.requests == []


@pytest.mark.parametrize("ncbi_error", [httpx.ConnectError("refused")])
def test_lookup_unreachable_falls_back_to_manual(bench, operator, sid):
    body = lookup(bench, operator, sid, ROMAINE_NAME).json()

    assert body["error"] == "guide_lookup_unavailable" and body["options"] == []
    (event,) = [e for e in bench.guide.events(sid) if e.kind == "offered"]
    assert event.payload["lookup"]["error"] == "unavailable" and event.seq == body["seq"]


def test_lookup_takes_one_to_three_names(bench, operator, sid):
    assert lookup(bench, operator, sid).status_code == 422
    assert lookup(bench, operator, sid, *["Lactuca sativa"] * 4).status_code == 422


@pytest.fixture
def bench_off(tmp_path):
    instance = Bench(tmp_path, guide_factory=lambda built: GuideServices(built.guide))
    instance.operators.add("alice", SECRET)
    yield instance
    instance.db.close()


def test_lookup_off_is_refused(bench_off):
    client = bench_off.lan
    assert bench_off.login(client).status_code == 200
    sid = start(bench_off, client, new_project(bench_off, client))
    before = len(bench_off.guide.events(sid))

    r = lookup(bench_off, client, sid, ROMAINE_NAME)

    assert r.status_code == 409 and detail(r)["reason"] == "guide_lookup_off"
    assert len(bench_off.guide.events(sid)) == before


def test_model_identity_cannot_accept_or_lookup(bench, operator, sid):
    drafted(bench, operator, sid)
    before = len(bench.guide.events(sid))

    for r in (
        accept(bench, bench.lan, sid, headers=bench.model()),
        lookup(bench, bench.lan, sid, ROMAINE_NAME, headers=bench.model()),
    ):
        assert r.status_code == 403 and detail(r)["reason"] == "model_no_controls"
    assert len(bench.guide.events(sid)) == before


def test_another_operator_cannot_accept_or_lookup(bench, operator, sid):
    drafted(bench, operator, sid)
    before = len(bench.guide.events(sid))

    for r in (
        accept(bench, bench.user("bob"), sid),
        lookup(bench, bench.user("bob"), sid, ROMAINE_NAME),
    ):
        assert r.status_code == 409 and detail(r)["reason"] == "guide_not_owner"
    assert len(bench.guide.events(sid)) == before


def test_drafted_accepted_and_saved_matches_a_hand_filled_protocol(bench, operator, sid):
    drafted(bench, operator, sid)
    before = operator.get(f"{GUIDE}/{sid}/review").json()
    assert before["ready"] is True, before

    accept(bench, operator, sid)
    after = operator.get(f"{GUIDE}/{sid}/review").json()

    assert after["protocol"] == before["protocol"]  # accepting changes nothing
    saved = bench.post(operator, "/wb/protocols", {"protocol": after["protocol"]})
    assert saved.status_code == 200
    body = {"protocol_id": after["protocol_id"], "version": after["version"]}
    view = bench.post(operator, f"{GUIDE}/{sid}/saved", body).json()
    assert view["saved"][0]["edited"] == []
    assert view["saved"][0]["digest"] == saved.json()["digest"]


def accepted_and_saved(bench: Bench, client, sid: str) -> None:
    drafted(bench, client, sid)
    accept(bench, client, sid)
    review = client.get(f"{GUIDE}/{sid}/review").json()
    assert bench.post(client, "/wb/protocols", {"protocol": review["protocol"]}).status_code == 200
    body = {"protocol_id": review["protocol_id"], "version": review["version"]}
    assert bench.post(client, f"{GUIDE}/{sid}/saved", body).status_code == 200


def test_confirming_an_accepted_block_unchanged_keeps_it_the_models(bench, operator, sid):
    accepted_and_saved(bench, operator, sid)
    before = latest_chosen(bench.guide.events(sid))["measures"]

    # "Change the protocol": a chosen block's card sends no draft; it ticks the variables it shows
    variables = before.answer["variables"]
    r = choose(bench, operator, sid, "measures", before.answer, variables)

    after = latest_chosen(bench.guide.events(sid))["measures"]
    assert r.status_code == 200 and after.seq > before.seq
    assert after.source == "model" and after.suggestion == before.suggestion


def test_changing_an_accepted_block_keeps_only_the_fields_still_as_drafted(bench, operator, sid):
    accepted_and_saved(bench, operator, sid)
    before = latest_chosen(bench.guide.events(sid))["analysis"]

    changed = {**before.answer, "target_effect": 0.3}
    r = choose(bench, operator, sid, "analysis", changed, ["paired_block"])

    after = latest_chosen(bench.guide.events(sid))["analysis"]
    assert r.status_code == 200 and after.source == "system"
    fields = after.suggestion["fields"]
    assert "target_effect" not in fields and "method" in fields
    assert {k: v for k, v in after.suggestion.items() if k != "fields"} == {
        k: v for k, v in before.suggestion.items() if k != "fields"
    }


def test_a_name_over_the_length_bound_is_refused_and_not_recorded(bench, operator, sid):
    before = len(bench.guide.events(sid))

    r = lookup(bench, operator, sid, "Lactuca " + "a" * 93)

    assert r.status_code == 422 and len(bench.guide.events(sid)) == before


@pytest.mark.parametrize("ncbi_error", [httpx.ConnectError("refused")])
def test_unreachable_lookup_records_only_scientific_names(bench, operator, sid):
    body = lookup(bench, operator, sid, ROMAINE_NAME, "tall lettuce <b>").json()

    assert body["error"] == "guide_lookup_unavailable"
    assert [d["term"] for d in body["dropped"]] == ["tall lettuce <b>"]
    assert body["dropped"][0]["reason"] == "bad_name"
    (event,) = [e for e in bench.guide.events(sid) if e.kind == "offered"]
    assert event.payload["lookup"]["terms"] == [ROMAINE_NAME]


def test_a_draft_whose_checked_value_changed_is_not_accepted(bench, operator, sid, monkeypatch):
    drafted(bench, operator, sid)
    from growbridge.workbench.guide import _Guide

    real = _Guide._checked

    def altered(self, step, raw, declared):
        found = real(self, step, raw, declared)
        return {**found, "batch": "changed"} if step == "crop" else found

    monkeypatch.setattr(_Guide, "_checked", altered)
    before = len(bench.guide.events(sid))

    r = accept(bench, operator, sid)

    assert r.status_code == 422 and detail(r)["reason"] == "guide_answer_invalid"
    assert len(bench.guide.events(sid)) == before


# --- a name NCBI knows as a crop of the table, looked up by hand -------------------------------


def test_a_looked_up_synonym_of_a_table_crop_offers_the_table_crop(bench, operator, sid, ncbi):
    ncbi.record = LETTUCE

    body = lookup(bench, operator, sid, SYNONYM).json()

    assert [o["id"] for o in body["options"]] == ["lettuce"]
    (event,) = [e for e in bench.guide.events(sid) if e.kind == "offered"]
    assert event.payload["lookup"]["hits"][0]["taxid"] == 4236  # NCBI's answer, as it came
    assert [o["id"] for o in event.payload["options"]] == ["lettuce"]
    ids = [o["id"] for o in operator.get(f"{GUIDE}/{sid}/steps/crop").json()["options"]]
    assert "ncbi-4236" not in ids and ids.count("lettuce") == 1


def test_a_looked_up_synonym_picks_the_table_crop_and_adds_no_row(bench, operator, sid, ncbi):
    ncbi.record = LETTUCE
    lookup(bench, operator, sid, SYNONYM)

    as_ncbi_named_it = {"crop": "Lactuca sativa", "crop_taxon": "NCBITaxon:4236"}
    duplicate = choose(bench, operator, sid, "crop", as_ncbi_named_it, ["ncbi-4236"])
    table = choose(bench, operator, sid, "crop", ANSWERS["crop"], ["lettuce"])

    assert duplicate.status_code == 422 and table.status_code == 200
    assert latest_chosen(bench.guide.events(sid))["crop"].option_ids == ("lettuce",)
    assert bench.guide.added_crops() == ()  # no second lettuce in the crop table


# --- a full form kept while a newer draft landed, then saved as it was ------------------------

NEWER = {**DRAFT, "analysis": {**DRAFT["analysis"], "target_effect": 0.3}}


@pytest.mark.parametrize("replies", [replies_of(DRAFT, NEWER)])
def test_a_form_saved_after_a_newer_draft_names_what_differs_from_the_accepted_blocks(
    bench, operator, sid
):
    drafted(bench, operator, sid)
    older = operator.get(f"{GUIDE}/{sid}/review").json()  # the form was built from this
    typed = {**older["protocol"], "question": "A question typed into the form"}
    assert post_draft(bench, operator, sid).status_code == 200  # a newer draft lands meanwhile

    accept(bench, operator, sid)  # the save accepts the blocks as they now are
    assert bench.post(operator, "/wb/protocols", {"protocol": typed}).status_code == 200
    body = {"protocol_id": older["protocol_id"], "version": older["version"]}
    view = bench.post(operator, f"{GUIDE}/{sid}/saved", body).json()

    assert view["saved"][0]["edited"] == ["analysis.target_effect", "question"]
    assert latest_chosen(bench.guide.events(sid))["analysis"].answer["target_effect"] == 0.3
