"""The workbench routes that propose, confirm, reject and withdraw catalog entries."""

import pytest
from vocab_support import TEST_CATALOG
from workbench_support import Bench

from growbridge.vocab.catalog import Variable
from growbridge.workbench.auth import SESSION_SECONDS

CATALOG = "/wb/catalog"
PROPOSALS = "/wb/catalog/proposals"
INBOX = "/wb/inbox"

OK = {
    "id": "leaf_spad",
    "label_en": "Leaf SPAD",
    "label_zh": "叶片 SPAD",
    "quantity": "score",
    "unit": "1",
    "method": "SPAD-502, three readings",
    "min": 0,
    "max": 80,
}


@pytest.fixture
def multi(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    for name, role in (("alice", "user"), ("bob", "user"), ("root", "admin")):
        bench.user(name, role)
    yield bench
    bench.db.close()


def detail(response) -> dict:
    return response.json()["detail"]


def propose(bench, client, body=None, **kwargs):
    return bench.post(client, PROPOSALS, OK if body is None else body, **kwargs)


def review(bench, client, proposal_id, decision="confirmed"):
    return bench.post(client, f"{PROPOSALS}/{proposal_id}/review", {"decision": decision})


def withdraw(bench, client, proposal_id, reason="mistake"):
    return bench.post(client, f"{PROPOSALS}/{proposal_id}/withdraw", {"reason": reason})


def test_single_user_proposes_and_confirms(bench, operator):
    made = propose(bench, operator).json()
    assert made["state"] == "pending" and made["can_review"] is True

    done = review(bench, operator, made["id"]).json()

    assert done["state"] == "confirmed" and done["review"]["decision"] == "confirmed"
    assert made["proposed_by"] == done["review"]["reviewer"] == "operator:alice"
    assert bench.workflow.catalog.get("leaf_spad") is not None
    listed = operator.get(CATALOG).json()
    assert [p["id"] for p in listed["proposals"]] == [made["id"]]
    assert "score" in listed["quantities"] and listed["packaged"]


def test_a_login_covers_confirming_for_the_whole_session(bench, operator):
    pid = propose(bench, operator).json()["id"]
    bench.clock.advance(SESSION_SECONDS - 1)

    reply = review(bench, operator, pid)

    assert reply.status_code == 200 and bench.workflow.catalog.get("leaf_spad") is not None


def test_multi_user_only_an_admin_confirms(multi):
    root, alice = multi.user("root", "admin"), multi.user("alice")
    pid = propose(multi, alice).json()["id"]

    refused = review(multi, alice, pid)
    assert refused.status_code == 403 and detail(refused)["code"] == "admin_only"
    assert review(multi, root, pid).status_code == 200


def test_a_model_cannot_propose_or_confirm(bench, operator):
    pid = propose(bench, operator).json()["id"]

    made = propose(bench, bench.lan, headers=Bench.model("planner"))
    assert detail(made)["reason"] == "model_no_controls"
    reviewed = bench.post(
        bench.lan,
        f"{PROPOSALS}/{pid}/review",
        {"decision": "confirmed"},
        headers=Bench.model("planner"),
    )
    assert detail(reviewed)["reason"] == "model_no_controls"


def test_confirming_twice_is_refused_the_second_time(bench, operator):
    pid = propose(bench, operator).json()["id"]
    assert review(bench, operator, pid).status_code == 200

    again = review(bench, operator, pid)

    assert detail(again)["reason"] == "catalog_proposal_not_pending"
    assert detail(again)["params"]["state"] == "confirmed"
    assert [v.id for v in bench.workflow.catalog.variables].count("leaf_spad") == 1


def test_a_factor_is_refused_with_a_field_problem(bench, operator):
    reply = propose(bench, operator, {**OK, "kind": "factor"})

    assert detail(reply)["reason"] == "catalog_proposal_invalid"
    assert detail(reply)["params"]["problems"][0]["field"] == "kind"


def test_only_the_proposer_or_an_admin_withdraws(multi):
    root, alice, bob = multi.user("root", "admin"), multi.user("alice"), multi.user("bob")
    first = propose(multi, alice).json()["id"]

    refused = withdraw(multi, bob, first)
    assert detail(refused)["code"] == "admin_only"
    mine = withdraw(multi, alice, first).json()
    assert mine["state"] == "withdrawn" and mine["withdrawal"]["actor"] == "operator:alice"

    second = propose(multi, alice).json()["id"]
    theirs = withdraw(multi, root, second).json()
    assert theirs["state"] == "withdrawn" and theirs["withdrawal"]["actor"] == "operator:root"
    again = withdraw(multi, alice, second)
    assert detail(again)["reason"] == "catalog_proposal_not_pending"


def guide_session(multi, owner="alice") -> tuple[str, str]:
    project_id = multi.workflow.create_project(f"{owner}'s", multi.actor(owner))
    return multi.guide.start(project_id, owner, "en").session_id, project_id


def draft_in(multi, sid, draft_id="d1", measures=None, step="measures"):
    """A draft whose ``step`` block is a gap unless ``measures`` says otherwise."""
    block = {"gap": "SPAD"} if measures is None else measures
    event = {"draft": draft_id, "block": block}
    multi.guide.append(sid, step, "suggested", event, "model:guide")


def test_a_proposal_from_a_guide_session_records_its_origin(multi):
    alice = multi.user("alice")
    sid, project_id = guide_session(multi)
    draft_in(multi, sid)

    body = {**OK, "from_draft": True, "guide_session_id": sid, "draft_id": "d1"}
    made = propose(multi, alice, body).json()

    assert made["drafted_by"] == "model:guide" and made["proposed_by"] == "operator:alice"
    assert (made["guide_session_id"], made["project_id"]) == (sid, project_id)

    typed = propose(multi, alice, {**OK, "id": "leaf_n", "guide_session_id": sid}).json()
    assert typed["drafted_by"] is None and typed["guide_session_id"] == sid


def test_a_real_draft_id_records_the_draft_origin(multi):
    alice = multi.user("alice")
    sid, _ = guide_session(multi)
    draft_in(multi, sid)

    body = {**OK, "from_draft": True, "guide_session_id": sid, "draft_id": "d1"}
    made = propose(multi, alice, body).json()

    assert made["drafted_by"] == "model:guide"
    stored = multi.workflow.catalog_proposals.record(made["id"]).proposal.origin
    assert stored.draft_id == "d1"


def test_from_draft_needs_a_draft_whose_measures_block_is_a_gap(multi):
    alice = multi.user("alice")
    sid, _ = guide_session(multi)
    draft_in(multi, sid, measures={"answer": {"variables": ["height"]}})
    body = {**OK, "guide_session_id": sid, "draft_id": "d1"}

    refused = propose(multi, alice, {**body, "from_draft": True})

    assert detail(refused)["reason"] == "record_not_found"
    assert detail(refused)["params"]["record_kind"] == "guide_draft"
    assert multi.workflow.catalog_proposals.records() == ()
    assert propose(multi, alice, body).json()["drafted_by"] is None


def test_an_unknown_or_missing_draft_is_refused_and_records_nothing(multi):
    alice = multi.user("alice")
    sid, _ = guide_session(multi)
    draft_in(multi, sid)
    base = {**OK, "guide_session_id": sid}

    refused = [
        propose(multi, alice, {**base, "draft_id": "other"}),
        propose(multi, alice, {**base, "from_draft": True}),
        propose(multi, alice, {**OK, "draft_id": "d1"}),
        propose(multi, alice, {**OK, "from_draft": True}),
        propose(multi, alice, {**base, "draft_id": "x" * 101}),
    ]

    assert [detail(r)["reason"] for r in refused[:4]] == ["record_not_found"] * 4
    assert detail(refused[0])["params"]["record_kind"] == "guide_draft"
    assert refused[4].status_code == 422
    assert multi.workflow.catalog_proposals.records() == ()


def test_a_session_of_another_project_is_refused_as_unknown(multi):
    bob = multi.user("bob")
    sid, _ = guide_session(multi)

    reply = propose(multi, bob, {**OK, "guide_session_id": sid})
    missing = propose(multi, bob, {**OK, "guide_session_id": "guide-nope"})

    assert detail(reply)["reason"] == "record_not_found"
    assert detail(reply)["params"]["record_kind"] == "guide_session"
    assert detail(missing)["reason"] == "record_not_found"


def test_another_user_does_not_see_the_session_of_a_proposal(multi):
    root, alice, bob = multi.user("root", "admin"), multi.user("alice"), multi.user("bob")
    sid, project_id = guide_session(multi)
    pid = propose(multi, alice, {**OK, "guide_session_id": sid}).json()["id"]

    seen = {
        name: {p["id"]: p for p in c.get(CATALOG).json()["proposals"]}[pid]
        for name, c in (("alice", alice), ("bob", bob), ("root", root))
    }

    assert seen["alice"]["guide_session_id"] == sid and seen["root"]["project_id"] == project_id
    assert seen["bob"]["guide_session_id"] is None and seen["bob"]["project_id"] is None
    assert seen["bob"]["can_review"] is False and seen["bob"]["can_withdraw"] is False
    assert seen["alice"]["can_withdraw"] is True and seen["root"]["can_review"] is True


def test_pending_proposals_reach_the_admin_inbox_only(multi):
    root, alice = multi.user("root", "admin"), multi.user("alice")
    pid = propose(multi, alice).json()["id"]

    def kinds(client):
        return [i for i in client.get(INBOX).json()["items"] if i["kind"] == "catalog_proposal"]

    assert kinds(alice) == []
    [item] = kinds(root)
    assert item["id"] == pid and item["detail"]["variable_id"] == "leaf_spad"
    assert item["detail"]["label_zh"] == "叶片 SPAD"
    review(multi, root, pid)
    assert kinds(root) == []


def test_pending_proposals_come_first_in_the_listing(bench, operator):
    first = propose(bench, operator).json()["id"]
    review(bench, operator, first)
    second = propose(bench, operator, {**OK, "id": "leaf_n"}).json()["id"]

    ids = [p["id"] for p in operator.get(CATALOG).json()["proposals"]]

    assert ids == [second, first]


CARD = {
    "source_class": "handbook",
    "citation": "Handbook of Lettuce Production, 3rd ed., p. 41",
    "claim": "lettuce leaves read 40 on the SPAD meter",
    "value": 40.0,
    "unit": "1",
}


def measures_options(bench, client) -> list[str]:
    project = bench.post(client, "/wb/projects", {"name": "guided"}).json()["project_id"]
    sid = bench.post(client, "/wb/guide/sessions", {"project_id": project}).json()["session_id"]
    options = client.get(f"/wb/guide/sessions/{sid}/steps/measures").json()["options"]
    return [option["id"] for option in options]


def test_a_confirmed_entry_is_taken_by_evidence_and_offered_by_the_guide_at_once(bench, operator):
    pid = propose(bench, operator).json()["id"]
    refused = bench.post(operator, "/wb/evidence", {**CARD, "variable": "leaf_spad"})
    assert detail(refused)["reason"] == "evidence_card_invalid"
    assert "leaf_spad" not in measures_options(bench, operator)

    assert review(bench, operator, pid).status_code == 200

    card = bench.post(operator, "/wb/evidence", {**CARD, "variable": "leaf_spad"})
    assert card.status_code == 200, card.text
    assert bench.archive.evidence_entries()[0].card.variable == "leaf_spad"
    assert "leaf_spad" in measures_options(bench, operator)


def confirmed_around_the_desk(bench, entry: Variable) -> str:
    """A confirmed entry written straight into the ledger, as a deployment whose packaged catalog
    changed after the confirm would hold it (the desk itself refuses a taken ID)."""
    ledger = bench.workflow.catalog_proposals
    pid = ledger.propose(entry, "operator:alice").proposal.id
    ledger.review(pid, "confirmed", "operator:alice")
    return pid


def listed(client) -> dict[str, dict]:
    return {p["id"]: p for p in client.get(CATALOG).json()["proposals"]}


def test_an_id_conflict_shows_both_digests_and_stays_in_effect(bench, operator):
    packaged = TEST_CATALOG.get("yield")
    clashing = Variable(**{**packaged.model_dump(mode="json"), "method": "a different method"})
    pid = confirmed_around_the_desk(bench, clashing)
    plain = propose(bench, operator).json()

    seen = listed(operator)

    assert seen[pid]["state"] == "conflict"
    assert seen[pid]["conflict"] == {
        "clash": "id",
        "local_digest": clashing.defining_digest(),
        "packaged_digest": packaged.defining_digest(),
        "detail": "",
    }
    assert plain["conflict"] is None and seen[plain["id"]]["conflict"] is None
    assert bench.workflow.catalog_desk.merged().catalog.get("yield").method == "a different method"


def test_an_entry_left_out_of_the_catalog_is_an_invalid_conflict(bench, operator):
    first = Variable(**{**OK, "kind": "manual"})
    second = Variable(**{**OK, "kind": "manual", "method": "another method"})
    kept, left_out = (confirmed_around_the_desk(bench, e) for e in (first, second))

    seen = listed(operator)

    assert seen[kept]["state"] == "confirmed" and seen[kept]["conflict"] is None
    conflict = seen[left_out]["conflict"]
    assert seen[left_out]["state"] == "conflict" and conflict["clash"] == "invalid"
    assert conflict["local_digest"] == second.defining_digest()
    assert conflict["packaged_digest"] is None and "leaf_spad" in conflict["detail"]


def test_a_unit_alias_refusal_names_the_standard_unit(bench, operator):
    reply = propose(bench, operator, {**OK, "unit": "C", "quantity": "temperature"})

    [problem] = detail(reply)["params"]["problems"]
    assert (problem["field"], problem["code"], problem["expected"]) == ("unit", "unit_alias", "Cel")


PHOTOPERIOD = {
    "id": "photoperiod",
    "kind": "factor",
    "label_en": "Photoperiod",
    "label_zh": "光周期",
    "quantity": "duration",
    "unit": "h/d",
    "min": 0,
    "max": 24,
    "applies_channel": "light",
    "applies_measure": "daily_hours",
}


def test_a_drafted_factor_needs_a_draft_whose_treatments_block_is_a_gap(multi):
    alice = multi.user("alice")
    sid, _ = guide_session(multi)
    draft_in(multi, sid, "t1", step="treatments")
    draft_in(multi, sid, "m1")
    body = {**PHOTOPERIOD, "from_draft": True, "guide_session_id": sid}

    refused = propose(multi, alice, {**body, "draft_id": "m1"})
    made = propose(multi, alice, {**body, "draft_id": "t1"})

    assert detail(refused)["reason"] == "record_not_found"
    assert made.json()["drafted_by"] == "model:guide"


def test_a_drafted_manual_entry_from_a_treatments_gap_is_refused(multi):
    alice = multi.user("alice")
    sid, _ = guide_session(multi)
    draft_in(multi, sid, "t1", step="treatments")

    refused = propose(
        multi, alice, {**OK, "from_draft": True, "guide_session_id": sid, "draft_id": "t1"}
    )

    assert detail(refused)["reason"] == "record_not_found"
    assert detail(refused)["params"]["record_kind"] == "guide_draft"


def test_a_padded_factor_kind_is_gated_by_the_treatments_gap(multi):
    alice = multi.user("alice")
    sid, _ = guide_session(multi)
    draft_in(multi, sid, "m1")
    draft_in(multi, sid, "t1", step="treatments")
    body = {**PHOTOPERIOD, "kind": " factor ", "from_draft": True, "guide_session_id": sid}

    refused = propose(multi, alice, {**body, "draft_id": "m1"})
    made = propose(multi, alice, {**body, "draft_id": "t1"})

    assert detail(refused)["reason"] == "record_not_found"
    assert detail(refused)["params"]["record_kind"] == "guide_draft"
    assert made.json()["drafted_by"] == "model:guide"
    stored = multi.workflow.catalog_proposals.record(made.json()["id"]).proposal
    assert stored.entry.kind == "factor"
