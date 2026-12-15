"""Drafting every block from the research question in one model call."""

import copy
import json
from collections.abc import Callable

import httpx
import pytest
from test_workbench_guide import ANSWERS, GUIDE, choose, detail, new_project, start
from workbench_support import SECRET, Bench

from growbridge.agents.llm import ModelReply, ToolCall
from growbridge.archive.models import Budget
from growbridge.guide.advisor import GuideAdvisor
from growbridge.guide.draft import latest_chosen
from growbridge.guide.ncbi import NcbiTaxonomy
from growbridge.guide.services import GuideServices
from growbridge.guide.steps import ANSWERED, PILOT_COUNT
from growbridge.sim.fixtures import make_protocol
from growbridge.sim.llm import ScriptedClient, tool_reply
from growbridge.workbench import guide_draft

QUESTION = {"question": "Does more light speed up canopy growth?", "hypothesis": ""}
ROMAINE_NAME = "Lactuca sativa var. longifolia"
DRAFT = {
    "hypothesis": "More light, faster canopy growth.",
    "crop": {"scientific_names": ["Lactuca sativa"], "cultivar": "", "batch": "B1", "reason": "r"},
    "treatments": {
        "treatments": [
            {"id": "control", "name": "Light 40", "description": "", "factors": {"light": 40}},
            {"id": "high", "name": "Light 70", "description": "", "factors": {"light": 70}},
        ],
        "control_treatment_id": "control",
        "reason": "r",
    },
    "measures": {
        "variables": ["canopy_area_growth"],
        "primary_endpoint": "canopy_area_growth",
        "reason": "r",
    },
    "analysis": {
        "method": "paired_block",
        "target_effect": 0.15,
        "exclusion_rules": [],
        "reason": "r",
    },
    "scale": {
        "layout": "series",
        "blocks": 3,
        "rounds": None,
        "unit_count": None,
        "stages": ["vegetative"],
        "reason": "r",
    },
}
ROMAINE = {
    "uid": "1759395",
    "taxid": 1759395,
    "status": "active",
    "rank": "varietas",
    "scientificname": ROMAINE_NAME,
    "commonname": "",
    "division": "eudicots",
    "genbankdivision": "Plants and Fungi",
}
CALL_KEYS = {
    "ok",
    "reason",
    "model",
    "stop_reason",
    "input_tokens",
    "output_tokens",
    "cost",
    "ms",
    "superseded",
    "raw",
    "error",
}


def with_crop(*names: str) -> dict:
    raw = copy.deepcopy(DRAFT)
    raw["crop"]["scientific_names"] = list(names)
    return raw


class Client(ScriptedClient):
    """A scripted model that first runs ``before_reply``, as if it happened while it worked."""

    before_reply: Callable[[], None] | None = None

    async def create(self, **kwargs) -> ModelReply:
        if self.before_reply is not None:
            self.before_reply()
        return await super().create(**kwargs)


class FakeNcbi:
    """Finds ``record`` (romaine unless set) for any name, or raises ``error``; logs every
    request. ``before_reply`` runs once, at the first request, as if it happened meanwhile."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.record = ROMAINE
        self.requests: list[httpx.Request] = []
        self.before_reply: Callable[[], None] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.before_reply is not None:
            self.before_reply, run = None, self.before_reply
            run()
        if self.error is not None:
            raise self.error
        uid = self.record["uid"]
        if request.url.path.endswith("/esearch.fcgi"):
            return httpx.Response(200, json={"esearchresult": {"idlist": [uid]}})
        return httpx.Response(200, json={"result": {"uids": [uid], uid: self.record}})


async def no_wait(_seconds: float) -> None:
    return None


def replies_of(*raws: dict) -> list[ModelReply]:
    """One draft reply per raw input, in order (the client copies the list, so it can be shared)."""
    return [tool_reply(ToolCall(id=f"t{n}", name="draft", input=r)) for n, r in enumerate(raws, 1)]


@pytest.fixture
def raw() -> dict:
    return DRAFT


@pytest.fixture
def replies(raw) -> list[ModelReply]:
    return replies_of(raw)


@pytest.fixture
def scripted(replies) -> Client | None:
    return Client(replies)


@pytest.fixture
def ncbi_error() -> Exception | None:
    return None


@pytest.fixture
def ncbi(ncbi_error) -> FakeNcbi:
    return FakeNcbi(ncbi_error)


@pytest.fixture
def bench(tmp_path, scripted, ncbi):
    def services(built: Bench) -> GuideServices:
        advisor = None if scripted is None else GuideAdvisor(scripted, built.budget)
        taxonomy = NcbiTaxonomy(transport=httpx.MockTransport(ncbi.handler), sleep=no_wait)
        return GuideServices(built.guide, advisor=advisor, taxonomy=taxonomy)

    instance = Bench(tmp_path, guide_factory=services)
    instance.operators.add("alice", SECRET)
    yield instance
    instance.db.close()


@pytest.fixture
def pid(bench, operator) -> str:
    project = new_project(bench, operator)
    bench.budget.set(project, Budget(max_calls=5, max_cost=1.0))
    return project


@pytest.fixture
def sid(bench, operator, pid) -> str:
    return start(bench, operator, pid)


def questioned(bench: Bench, client, sid: str) -> None:
    assert choose(bench, client, sid, "question", QUESTION).status_code == 200


def post_draft(bench: Bench, client, sid: str, **kwargs):
    return bench.post(client, f"{GUIDE}/{sid}/draft", {}, **kwargs)


def blocks_of(view: dict) -> dict[str, dict]:
    return {block["step"]: block for block in view["sheet"]["blocks"]}


def call_record(bench: Bench, sid: str) -> dict:
    return [e.payload["call"] for e in bench.guide.events(sid) if "call" in e.payload][-1]


def drafted_steps(bench: Bench, sid: str) -> list[str]:
    return [e.step for e in bench.guide.events(sid) if "block" in e.payload]


def crop_lookups(bench: Bench, sid: str) -> list[dict]:
    events = bench.guide.events(sid)
    return [e.payload["lookup"] for e in events if e.kind == "offered" and "lookup" in e.payload]


def test_a_draft_fills_every_block_from_one_call(bench, operator, pid, sid, scripted):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    blocks = blocks_of(view)
    assert all(blocks[s]["origin"] == "draft" for s in ANSWERED)
    assert blocks["crop"]["answer"]["crop_taxon"] == "NCBITaxon:4236"
    assert view["sheet"]["draft"]["ok"] is True
    assert (view["sheet"]["model"], view["sheet"]["lookup"]) == (True, True)
    assert len(scripted.requests) == 1 and bench.budget.usage(pid).used_calls == 1
    assert set(call_record(bench, sid)) == CALL_KEYS
    assert set(latest_chosen(bench.guide.events(sid))) == {"question"}  # the model chose nothing


def test_drafting_needs_the_question_first(bench, operator, sid, scripted):
    before = len(bench.guide.events(sid))

    r = post_draft(bench, operator, sid)

    assert r.status_code == 422 and detail(r)["reason"] == "guide_answer_invalid"
    assert detail(r)["params"] == {"step": "question"}
    assert scripted.requests == [] and len(bench.guide.events(sid)) == before


@pytest.mark.parametrize("scripted", [None])
def test_drafting_without_a_model_is_refused(bench, operator, sid):
    questioned(bench, operator, sid)
    before = len(bench.guide.events(sid))

    r = post_draft(bench, operator, sid)

    assert r.status_code == 409 and detail(r)["reason"] == "guide_model_off"
    assert len(bench.guide.events(sid)) == before
    assert operator.get(f"{GUIDE}/{sid}").json()["sheet"]["model"] is False


def test_budget_not_set_is_recorded(bench, operator, scripted):
    sid = start(bench, operator, new_project(bench, operator))
    questioned(bench, operator, sid)

    r = post_draft(bench, operator, sid)

    draft = r.json()["sheet"]["draft"]
    assert r.status_code == 200
    assert draft["ok"] is False and draft["reason"] == "budget_not_set"
    assert scripted.requests == [] and drafted_steps(bench, sid) == []


def test_an_invalid_tool_input_is_recorded_with_its_raw_text(bench, operator, sid, monkeypatch):
    # read_draft refuses only a draft that is not an object, which the advisor never passes on;
    # the route must still record such a failure with what the model sent
    def unreadable(raw, **_kwargs):
        raise ValueError("x" * 600)

    monkeypatch.setattr(guide_draft, "read_draft", unreadable)
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    call = call_record(bench, sid)
    assert (call["ok"], call["reason"]) == (False, "guide_model_invalid")
    assert call["raw"] == DRAFT and call["error"] == "x" * 500
    assert view["sheet"]["draft"]["reason"] == "guide_model_invalid"
    assert drafted_steps(bench, sid) == []


@pytest.mark.parametrize("raw", [with_crop("lactuca SATIVA")])
def test_a_crop_in_the_table_is_not_looked_up(bench, operator, sid, ncbi):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    crop = blocks_of(view)["crop"]
    assert crop["option_ids"] == ["lettuce"]
    assert crop["answer"] == {
        "crop": "Lettuce",
        "crop_taxon": "NCBITaxon:4236",
        "cultivar": "",
        "batch": "B1",
    }
    assert ncbi.requests == [] and crop_lookups(bench, sid) == []


@pytest.mark.parametrize("raw", [with_crop(ROMAINE_NAME)])
def test_a_crop_found_in_ncbi_is_offered_and_drafted(bench, operator, sid, ncbi):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    crop = blocks_of(view)["crop"]
    assert crop["option_ids"] == ["ncbi-1759395"]
    assert crop["answer"]["crop_taxon"] == "NCBITaxon:1759395"
    options = operator.get(f"{GUIDE}/{sid}/steps/crop").json()["options"]
    assert "ncbi-1759395" in {o["id"] for o in options}
    (lookup,) = crop_lookups(bench, sid)
    assert lookup["terms"] == [ROMAINE_NAME] and lookup["hits"][0]["taxid"] == 1759395
    assert {r.url.params["term"] for r in ncbi.requests if "term" in r.url.params} == {
        f"{ROMAINE_NAME}[All Names]"
    }


def long_cultivar() -> dict:
    raw = copy.deepcopy(DRAFT)
    raw["crop"]["cultivar"] = "c" * 201
    return raw


@pytest.mark.parametrize("raw", [long_cultivar()])
def test_a_drafted_crop_that_breaks_the_crop_rules_is_dropped(bench, operator, sid):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    crop = blocks_of(view)["crop"]
    assert crop["answer"] is None and "cultivar" in crop["dropped"]
    assert blocks_of(view)["measures"]["origin"] == "draft"


def block_events(bench: Bench, sid: str) -> dict[str, dict]:
    return {e.step: e.payload["block"] for e in bench.guide.events(sid) if "block" in e.payload}


@pytest.mark.parametrize("raw", [long_cultivar()])
def test_a_dropped_crop_keeps_what_the_model_sent_for_it(bench, operator, sid, raw):
    questioned(bench, operator, sid)

    post_draft(bench, operator, sid)

    recorded = block_events(bench, sid)
    assert recorded["crop"]["dropped"] and recorded["crop"]["raw"] == raw["crop"]
    assert recorded["measures"]["raw"] is None


@pytest.mark.parametrize("raw", [with_crop(ROMAINE_NAME)])
@pytest.mark.parametrize("ncbi_error", [httpx.ConnectError("refused")])
def test_unreachable_ncbi_leaves_the_crop_unverified(bench, operator, sid):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    blocks = blocks_of(view)
    assert blocks["crop"]["unverified"] == [ROMAINE_NAME] and blocks["crop"]["answer"] is None
    assert all(blocks[s]["answer"] is not None for s in ANSWERED if s != "crop")
    (lookup,) = crop_lookups(bench, sid)
    assert lookup["error"] == "unavailable" and lookup["terms"] == [ROMAINE_NAME]


@pytest.mark.parametrize("raw", [with_crop(ROMAINE_NAME)])
def test_kept_blocks_are_passed_and_not_redrafted(bench, operator, sid, scripted, ncbi):
    questioned(bench, operator, sid)
    assert choose(bench, operator, sid, "measures", ANSWERS["measures"]).status_code == 200
    assert choose(bench, operator, sid, "crop", ANSWERS["crop"], ["lettuce"]).status_code == 200

    view = post_draft(bench, operator, sid).json()

    kept = json.loads(scripted.requests[0]["messages"][0]["content"])["kept"]
    assert set(kept) == {"crop", "measures"}
    assert kept["measures"]["primary_endpoint"] == "canopy_area_growth"
    blocks = blocks_of(view)
    assert blocks["measures"]["origin"] == blocks["crop"]["origin"] == "chosen"
    assert blocks["treatments"]["origin"] == "draft"
    events = bench.guide.events(sid)
    flags = {e.step: e.payload["block"]["kept"] for e in events if "block" in e.payload}
    assert flags["measures"] and flags["crop"] and not flags["treatments"]
    assert ncbi.requests == []  # a kept crop is not looked up


def a_save(bench: Bench, pid: str, sid: str) -> Callable[[], None]:
    """Saves a protocol and records it in the session, as a save made in another tab would."""

    def save_meanwhile() -> None:
        protocol = make_protocol(project_id=pid, id="protocol-meanwhile")
        bench.workflow.save_protocol(protocol, bench.designer)
        saved = {"protocol_id": protocol.id, "version": 1, "digest": protocol.digest()}
        bench.guide.append(sid, "review", "saved", {**saved, "edited": None}, "alice")

    return save_meanwhile


def test_a_draft_that_lands_after_a_save_is_superseded(bench, operator, pid, sid, scripted):
    scripted.before_reply = a_save(bench, pid, sid)
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    assert call_record(bench, sid)["superseded"] is True
    assert drafted_steps(bench, sid) == []
    assert view["sheet"]["draft"] is None
    assert len(scripted.requests) == 1


def test_review_follows_the_shown_values(bench, operator, sid):
    questioned(bench, operator, sid)
    post_draft(bench, operator, sid)

    review = operator.get(f"{GUIDE}/{sid}/review").json()

    assert review["ready"] is True, review
    protocol = review["protocol"]
    assert protocol["hypothesis"] == DRAFT["hypothesis"]
    assert (protocol["crop_taxon"], protocol["batch"]) == ("NCBITaxon:4236", "B1")
    assert [t["id"] for t in protocol["treatments"]] == ["control", "high"]
    assert set(latest_chosen(bench.guide.events(sid))) == {"question"}  # nothing was accepted


def test_model_identity_cannot_draft(bench, operator, sid, scripted):
    questioned(bench, operator, sid)
    before = len(bench.guide.events(sid))

    r = post_draft(bench, bench.lan, sid, headers=bench.model())

    assert r.status_code == 403 and detail(r)["code"] == "model_role"
    assert detail(r)["reason"] == "model_no_controls"
    assert scripted.requests == [] and len(bench.guide.events(sid)) == before


def test_another_operator_cannot_draft(bench, operator, sid, scripted):
    questioned(bench, operator, sid)
    before = len(bench.guide.events(sid))

    r = post_draft(bench, bench.user("bob"), sid)

    assert r.status_code == 409 and detail(r)["reason"] == "guide_not_owner"
    assert scripted.requests == [] and len(bench.guide.events(sid)) == before


def test_the_user_message_has_nothing_of_another_project(bench, operator, sid, scripted):
    other = new_project(bench, operator)
    protocol = make_protocol(project_id=other, id="protocol-other", question="OTHER")
    bench.workflow.save_protocol(protocol, bench.designer)
    questioned(bench, operator, sid)

    post_draft(bench, operator, sid)

    request = json.dumps(scripted.requests[0], ensure_ascii=False)
    assert "OTHER" not in request and "protocol-other" not in request


# --- where a hypothesis came from --------------------------------------------------------------

SECOND = {**DRAFT, "hypothesis": "A hypothesis drafted for the new question."}


def with_sd(sd: float) -> dict:
    return {**DRAFT, "scale": {**DRAFT["scale"], "sd": sd, "sd_basis": "Earlier lettuce runs."}}


@pytest.mark.parametrize("raw", [with_sd(1.0)])
def test_a_kept_analysis_sizes_the_drafted_scale(bench, operator, sid, raw):
    questioned(bench, operator, sid)
    analysis = {**ANSWERS["analysis"], "method": "two_group", "target_effect": 1.0}
    assert choose(bench, operator, sid, "analysis", analysis).status_code == 200

    view = post_draft(bench, operator, sid).json()

    sizing = {
        "sd": 1.0,
        "sd_basis": "Earlier lettuce runs.",
        "effect": 1.0,
        "design": "two_group",
        "count": 16,  # two groups, effect 1.0, sd 1.0: estimate_sample_size gives 16 per group
        "pilot": False,
    }
    scale = blocks_of(view)["scale"]
    assert scale["origin"] == "draft" and scale["answer"]["blocks"] == 16
    assert scale["sizing"] == sizing
    assert block_events(bench, sid)["scale"]["sizing"] == sizing  # recorded for provenance


TWO_TENTS = {**DRAFT, "scale": {**DRAFT["scale"], "layout": "tents", "unit_count": 2}}


@pytest.mark.parametrize("raw", [TWO_TENTS])
def test_kept_treatments_check_the_drafted_tents(bench, operator, sid, raw):
    questioned(bench, operator, sid)
    third = {"id": "top", "name": "Light 90", "factors": {"light": 90}}
    three = {**ANSWERS["treatments"], "treatments": [*ANSWERS["treatments"]["treatments"], third]}
    assert choose(bench, operator, sid, "treatments", three).status_code == 200

    view = post_draft(bench, operator, sid).json()

    scale = blocks_of(view)["scale"]
    assert scale["answer"] is None
    assert "multiple of the 3 treatments" in scale["dropped"]


def test_a_drafted_scale_without_an_sd_is_a_pilot(bench, operator, sid):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    scale = blocks_of(view)["scale"]
    assert scale["answer"]["blocks"] == PILOT_COUNT  # the 3 blocks the model sent are not read
    assert scale["sizing"]["pilot"] is True and scale["sizing"]["effect"] == 0.15
    assert blocks_of(view)["crop"]["sizing"] is None


def confirm(bench: Bench, client, sid: str, step: str, answer: dict, view: dict, option_ids=()):
    """Choose ``step`` from its card opened on the drafted block, as the page does."""
    shown = blocks_of(view)[step]
    ref = {"draft": shown["suggestion"]["draft"], "seq": shown["suggestion"]["seq"]}
    body = {"answer": answer, "option_ids": list(option_ids), "suggestion": ref}
    return bench.post(client, f"{GUIDE}/{sid}/steps/{step}/choose", body)


def test_a_confirmed_drafted_hypothesis_stays_marked_as_drafted(bench, operator, sid):
    questioned(bench, operator, sid)
    view = post_draft(bench, operator, sid).json()
    answer = blocks_of(view)["question"]["answer"]

    first = confirm(bench, operator, sid, "question", answer, view).json()
    again = choose(bench, operator, sid, "question", answer).json()  # a chosen block sends no ref

    for shown in (blocks_of(first)["question"], blocks_of(again)["question"]):
        assert (shown["origin"], shown["source"]) == ("chosen", "own")
        assert shown["answer"]["hypothesis"] == DRAFT["hypothesis"]
        assert shown["suggestion"]["fields"] == ["hypothesis"]


@pytest.mark.parametrize("replies", [replies_of(DRAFT, SECOND)])
def test_a_drafted_hypothesis_is_drafted_again_for_a_changed_question(
    bench, operator, sid, scripted
):
    questioned(bench, operator, sid)
    view = post_draft(bench, operator, sid).json()
    changed = {"question": "Does nutrient EC change growth?", "hypothesis": DRAFT["hypothesis"]}
    assert confirm(bench, operator, sid, "question", changed, view).status_code == 200

    view = post_draft(bench, operator, sid).json()

    assert json.loads(scripted.requests[1]["messages"][0]["content"])["hypothesis"] == ""
    question = blocks_of(view)["question"]
    assert question["origin"] == "draft"
    assert question["answer"] == {
        "question": changed["question"],
        "hypothesis": SECOND["hypothesis"],
    }


@pytest.mark.parametrize("replies", [replies_of(DRAFT, SECOND)])
def test_a_hypothesis_the_researcher_wrote_is_kept_on_a_redraft(bench, operator, sid, scripted):
    questioned(bench, operator, sid)
    view = post_draft(bench, operator, sid).json()
    mine = {"question": QUESTION["question"], "hypothesis": "My own hypothesis."}
    assert confirm(bench, operator, sid, "question", mine, view).status_code == 200

    view = post_draft(bench, operator, sid).json()

    sent = json.loads(scripted.requests[1]["messages"][0]["content"])
    assert sent["hypothesis"] == "My own hypothesis."
    question = blocks_of(view)["question"]
    assert question["origin"] == "chosen" and question["answer"]["hypothesis"] == mine["hypothesis"]
    assert "hypothesis" not in question["suggestion"]["fields"]


# --- measures as the card posts them -----------------------------------------------------------


def unordered_measures() -> dict:
    raw = copy.deepcopy(DRAFT)
    raw["measures"]["variables"] = ["canopy_area_growth", "air_temperature"]
    return raw


@pytest.mark.parametrize("raw", [unordered_measures()])
def test_drafted_measures_confirmed_unchanged_stay_the_models(bench, operator, sid):
    questioned(bench, operator, sid)
    view = post_draft(bench, operator, sid).json()
    in_catalog_order = ["air_temperature", "canopy_area_growth"]
    assert blocks_of(view)["measures"]["answer"]["variables"] == in_catalog_order

    # the card posts the ticked boxes in catalog order
    answer = {"variables": in_catalog_order, "primary_endpoint": "canopy_area_growth"}
    r = confirm(bench, operator, sid, "measures", answer, view, in_catalog_order)

    assert r.status_code == 200
    assert latest_chosen(bench.guide.events(sid))["measures"].source == "model"


# --- a reply that drafts nothing ---------------------------------------------------------------


def cut_reply(raw: dict) -> ModelReply:
    """A draft reply the model stopped at its token limit."""
    return replies_of(raw)[0].model_copy(update={"stop_reason": "max_tokens"})


@pytest.mark.parametrize("replies", [replies_of(DRAFT, {"draft": DRAFT})])
def test_a_reply_that_drafts_nothing_fails_and_the_earlier_draft_stays(bench, operator, sid):
    questioned(bench, operator, sid)
    earlier = blocks_of(post_draft(bench, operator, sid).json())

    view = post_draft(bench, operator, sid).json()

    draft = view["sheet"]["draft"]
    assert (draft["ok"], draft["reason"]) == (False, "guide_model_invalid")
    call = call_record(bench, sid)
    assert call["raw"] == {"draft": DRAFT} and call["error"]
    assert blocks_of(view) == earlier
    assert all(blocks_of(view)[s]["origin"] == "draft" for s in ANSWERED)


@pytest.mark.parametrize("replies", [[cut_reply(DRAFT)]])
def test_a_reply_cut_at_the_token_limit_is_not_used(bench, operator, sid):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    draft = view["sheet"]["draft"]
    assert (draft["ok"], draft["reason"]) == (False, "guide_model_invalid")
    call = call_record(bench, sid)
    assert call["stop_reason"] == "max_tokens" and call["raw"] == DRAFT
    assert drafted_steps(bench, sid) == []


@pytest.mark.parametrize("raw", [{}])
def test_a_draft_with_every_block_kept_asks_for_nothing_and_is_no_failure(bench, operator, sid):
    mine = {**ANSWERS, "question": {**QUESTION, "hypothesis": "Mine."}}
    for step, answer in mine.items():
        ids = ["lettuce"] if step == "crop" else []
        assert choose(bench, operator, sid, step, answer, ids).status_code == 200, step

    view = post_draft(bench, operator, sid).json()

    assert view["sheet"]["draft"]["ok"] is True
    assert all(blocks_of(view)[s]["origin"] == "chosen" for s in ANSWERED)


# --- a save during the species lookup, and a name NCBI knows under the table's id --------------


@pytest.mark.parametrize("raw", [with_crop(ROMAINE_NAME)])
def test_a_save_during_the_species_lookup_supersedes_the_draft(bench, operator, pid, sid, ncbi):
    ncbi.before_reply = a_save(bench, pid, sid)
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    assert ncbi.requests  # the lookup ran, and the save landed while it did
    assert call_record(bench, sid)["superseded"] is True
    assert drafted_steps(bench, sid) == [] and crop_lookups(bench, sid) == []
    assert view["sheet"]["draft"] is None


LETTUCE = {**ROMAINE, "uid": "4236", "taxid": 4236, "rank": "species"}
LETTUCE["scientificname"] = "Lactuca sativa"
SYNONYM = "Lactuca scariola var. sativa"


@pytest.mark.parametrize("raw", [with_crop(SYNONYM)])
def test_a_name_ncbi_knows_as_a_table_crop_drafts_the_table_crop(bench, operator, sid, ncbi):
    ncbi.record = LETTUCE
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    crop = blocks_of(view)["crop"]
    assert ncbi.requests  # the name is not the table's, so NCBI was asked
    assert crop["option_ids"] == ["lettuce"]
    assert (crop["answer"]["crop"], crop["answer"]["crop_taxon"]) == ("Lettuce", "NCBITaxon:4236")
    assert bench.post(operator, f"{GUIDE}/{sid}/accept", {}).status_code == 200
    assert bench.guide.added_crops() == ()  # no second lettuce in the crop table


# --- a drafted name over the length bound -----------------------------------------------------

OVER_LONG = "Lactuca " + "a" * 93  # 101 characters, one past the bound a lookup by hand has


@pytest.mark.parametrize("raw", [with_crop(ROMAINE_NAME, OVER_LONG)])
def test_a_drafted_name_over_the_length_bound_drops_the_crop(bench, operator, sid, ncbi, raw):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    crop = blocks_of(view)["crop"]
    assert crop["answer"] is None and crop["unverified"] == []
    assert crop["dropped"] == guide_draft.UNREADABLE_CROP
    assert ncbi.requests == [] and crop_lookups(bench, sid) == []
    assert block_events(bench, sid)["crop"]["raw"] == raw["crop"]  # what the model sent is traced


@pytest.mark.parametrize("raw", [{**DRAFT, "crop": None}])
def test_a_draft_without_a_crop_says_so(bench, operator, sid):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    assert blocks_of(view)["crop"]["dropped"] == guide_draft.NO_CROP


# --- a draft in flight ------------------------------------------------------------------------


def test_a_draft_in_flight_shows_in_the_view_and_a_second_one_is_refused(
    bench, operator, sid, scripted
):
    seen: dict = {}

    def meanwhile() -> None:  # another tab, or the same page reloaded, while the model works
        seen["view"] = operator.get(f"{GUIDE}/{sid}").json()
        seen["again"] = post_draft(bench, operator, sid)

    scripted.before_reply = meanwhile
    questioned(bench, operator, sid)
    assert operator.get(f"{GUIDE}/{sid}").json()["sheet"]["drafting"] is False

    view = post_draft(bench, operator, sid).json()

    assert seen["view"]["sheet"]["drafting"] is True
    assert seen["again"].status_code == 409
    assert detail(seen["again"])["reason"] == "guide_draft_running"
    assert len(scripted.requests) == 1  # one paid call, not two
    assert view["sheet"]["drafting"] is False and view["sheet"]["draft"]["ok"] is True


def test_a_draft_that_breaks_after_the_call_does_not_leave_the_session_drafting(
    bench, operator, sid, scripted, monkeypatch
):
    async def broken(*_args, **_kwargs):  # the model answered; recording what it drafted broke
        raise RuntimeError("the store went away")

    questioned(bench, operator, sid)
    with monkeypatch.context() as patched:
        patched.setattr(guide_draft, "_rows", broken)
        with pytest.raises(RuntimeError):
            post_draft(bench, operator, sid)

    assert operator.get(f"{GUIDE}/{sid}").json()["sheet"]["drafting"] is False
    assert post_draft(bench, operator, sid).status_code == 200


def test_the_session_view_lists_proposals_made_from_it(bench, operator, pid, sid):
    other = start(bench, operator, pid)
    body = {
        "id": "leaf_spad",
        "label_en": "Leaf SPAD",
        "label_zh": "叶片 SPAD",
        "quantity": "score",
        "unit": "1",
        "method": "SPAD-502, three readings",
        "min": 0,
        "max": 80,
        "guide_session_id": sid,
    }
    made = bench.post(operator, "/wb/catalog/proposals", body).json()

    listed = operator.get(f"{GUIDE}/{sid}").json()["sheet"]["proposals"]
    elsewhere = operator.get(f"{GUIDE}/{other}").json()["sheet"]["proposals"]

    assert [p["id"] for p in listed] == [made["id"]] and listed[0]["state"] == "pending"
    assert elsewhere == []


# --- drafted catalog entries are shown, never proposed -----------------------------------------

DRAFTED_ENTRY = {
    "id": "leaf_spad",
    "label_en": "Leaf SPAD",
    "label_zh": "叶片 SPAD",
    "quantity": "score",
    "unit": "1",
    "method": "SPAD-502, three readings",
    "min": 0,
    "max": 80,
}


def measures_gap_with_entries() -> dict:
    raw = copy.deepcopy(DRAFT)
    raw["measures"] = {
        "gap": {"wanted": "leaf chlorophyll", "reason": "r", "entries": [DRAFTED_ENTRY]}
    }
    return raw


@pytest.mark.parametrize("raw", [measures_gap_with_entries()])
def test_drafted_catalog_entries_are_shown_but_never_proposed(bench, operator, sid):
    questioned(bench, operator, sid)

    view = post_draft(bench, operator, sid).json()

    measures = blocks_of(view)["measures"]
    assert measures["gap"] == "leaf chlorophyll"
    assert [entry["id"] for entry in measures["entries"]] == ["leaf_spad"]
    assert bench.workflow.catalog_proposals.records() == ()
    assert operator.get("/wb/catalog").json()["proposals"] == []
    assert view["sheet"]["proposals"] == []
    assert operator.get(f"{GUIDE}/{sid}").json()["sheet"]["proposals"] == []
