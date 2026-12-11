"""The literature agent proposes evidence cards and the planner queries them; no model can produce
a verified one (design 2026-12-10, §6.4, §6.8).

A proposal is stored unverified with the literature agent and the bound task as its source. Only
an operator's verification record (``Archive.verify_evidence``) changes that. A proposal cites an
archived source its run read (``literature_support.card_run``).
"""

import json

import pytest
from dispatch_helpers import call, script_calls
from literature_support import (
    CARD_FIELDS,
    FakePapers,
    card_input,
    card_run,
    claim_paper,
    literature_deps,
    sha,
)

from growbridge.agents.tools import ROLE_TOOLS
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

# A literature proposal, as the denial-reason tests send it (its source is never read there).
CARD = {**CARD_FIELDS, "source_id": "a" * 64}


def _payload(outcome) -> dict:
    assert not outcome.is_error, outcome.content
    return json.loads(outcome.content)


async def _propose(run, source_id: str, **extra):
    fields = card_input(run.task.id, source_id, **extra)
    return await run.call("propose_evidence_card", **fields)


def test_the_card_tool_is_the_literature_agents_and_only_its():
    assert {"query_evidence", "propose_evidence_card"} <= ROLE_TOOLS["literature"]
    for role in ("planner", "researcher", "orchestrator", "auditor"):
        assert "propose_evidence_card" not in ROLE_TOOLS[role], role
    assert "query_evidence" in ROLE_TOOLS["researcher"]
    assert "query_evidence" in ROLE_TOOLS["planner"]
    assert "query_evidence" not in ROLE_TOOLS["orchestrator"]


def test_the_proposal_tool_writes_and_the_query_tool_does_not(env):
    by_name = {tool.name: tool for tool in env.tools()["literature"]}

    assert by_name["propose_evidence_card"].writes and not by_name["query_evidence"].writes


async def test_a_proposed_card_is_stored_unverified_with_the_literature_agent_as_its_source(
    env, tmp_path
):
    run, source_id = await card_run(env, tmp_path)

    body = _payload(await _propose(run, source_id))

    (entry,) = env.archive.evidence_entries()
    assert body["card_id"] == entry.card.id and body["verified"] is False
    assert entry.card.verified is False and entry.verified_by is None
    assert entry.source == "model:literature" and entry.task_id == run.task.id
    assert entry.card.citation == CARD["citation"] and entry.card.value == 200.0
    assert env.archive.evidence_verification(entry.card.id) is None


@pytest.mark.parametrize(
    "extra",
    [
        {"verified": True},
        {"verified_by": "alice"},
        {"source": "operator:alice"},
        {"id": "card-chosen"},
        {"role": "operator"},
        {"approved": True},
    ],
)
async def test_a_proposal_cannot_claim_verification_a_source_or_an_id(env, tmp_path, extra):
    run, source_id = await card_run(env, tmp_path)

    outcome = await _propose(run, source_id, **extra)

    assert outcome.is_error and "invalid input" in outcome.content
    assert env.archive.evidence_entries() == ()


async def test_the_card_id_is_made_by_the_server(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)

    first = _payload(await _propose(run, source_id))
    second = _payload(await _propose(run, source_id))

    assert first["card_id"] != second["card_id"]


@pytest.mark.parametrize(
    "fields",
    [
        {"citation": ""},
        {"citation": "   "},
        {"citation": "x" * 501},
        {"claim": ""},
        {"source_class": "blog"},
        {"value": float("nan")},
        {"value": float("inf")},
        {"unit": "u" * 41},
    ],
)
async def test_an_unacceptable_proposal_is_refused_and_stores_nothing(env, tmp_path, fields):
    run, source_id = await card_run(env, tmp_path)

    outcome = await _propose(run, source_id, **fields)

    assert outcome.is_error and env.archive.evidence_entries() == ()


@pytest.mark.parametrize(
    "fields",
    [
        {"variable": "v" * 64},
        {"crop_taxon": "NCBITaxon:" + "1" * 31},
        {"cultivar": "c" * 201},
        {"growth_stage": "g" * 101},
        {"conditions_note": "n" * 501},
        {"conditions": [{"variable": "air_temperature", "min": float(i)} for i in range(9)]},
    ],
)
async def test_the_new_fields_are_bounded_at_input_like_the_operators_entry(env, tmp_path, fields):
    run, source_id = await card_run(env, tmp_path)

    outcome = await _propose(run, source_id, **fields)

    assert outcome.is_error and "invalid input" in outcome.content
    assert env.archive.evidence_entries() == ()


async def test_a_proposal_needs_the_running_task_not_any_task(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)
    other = env.task("literature", "ev-other")

    outcome = await run.call("propose_evidence_card", **card_input(other.id, source_id))

    assert outcome.is_error and "denied (scope)" in outcome.content
    assert env.archive.evidence_entries() == ()


async def test_a_proposal_outside_a_dispatched_run_is_refused(env):
    task = env.task("literature")

    outcome = await env.invoke_unbound(
        "literature", "propose_evidence_card", **CARD, task_id=task.id
    )

    assert outcome.is_error and "denied (scope)" in outcome.content
    assert env.archive.evidence_entries() == ()


async def test_only_a_literature_task_may_propose(env, tmp_path):
    run, source_id = await card_run(env, tmp_path, owner="researcher")

    outcome = await _propose(run, source_id)

    assert outcome.is_error and "denied (scope)" in outcome.content
    assert "only a literature task may propose evidence cards" in outcome.content
    assert env.archive.evidence_entries() == ()


@pytest.mark.parametrize("role", ["planner", "researcher", "orchestrator"])
async def test_the_other_roles_cannot_call_the_proposal_tool(env, role):
    task = env.task(role)

    outcome = await env.invoke(role, "propose_evidence_card", **{**CARD, "task_id": task.id})

    assert outcome.is_error and env.archive.evidence_entries() == ()


async def test_a_task_may_propose_only_a_limited_number_of_cards(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)
    for number in range(20):
        _payload(await _propose(run, source_id, claim=f"claim {number}"))

    outcome = await _propose(run, source_id, claim="one too many")

    assert outcome.is_error and "denied (quota)" in outcome.content
    assert len(env.archive.evidence_entries()) == 20


async def test_a_scripted_literature_run_stores_its_proposal_unverified(env, tmp_path):
    task = env.task("literature")
    deps = literature_deps(env, tmp_path, papers=FakePapers([claim_paper()]))
    request = call("propose_evidence_card", "c2", **card_input(task.id, sha(claim_paper().raw)))
    client = ScriptedClient(
        [
            tool_reply(call("search_papers", query="lettuce light")),
            tool_reply(request),
            text_reply("one card"),
        ]
    )

    run = await env.dispatcher(client, deps).run_task(task.id)

    assert run is not None and not any(r.is_error for r in run.tool_calls)
    (entry,) = env.archive.evidence_entries()
    assert entry.card.verified is False and entry.source == "model:literature"


async def test_a_card_proposed_before_any_search_cites_nothing_and_is_refused(env, tmp_path):
    task = env.task("literature")
    deps = literature_deps(env, tmp_path, papers=FakePapers([claim_paper()]))
    request = call("propose_evidence_card", **card_input(task.id, sha(claim_paper().raw)))
    client = ScriptedClient(script_calls(request))

    run = await env.dispatcher(client, deps).run_task(task.id)

    assert run is not None and run.tool_calls[0].is_error
    assert env.archive.evidence_entries() == ()


async def test_the_planner_queries_cards_with_their_verification_state(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)
    card_id = _payload(await _propose(run, source_id))["card_id"]

    before = _payload(await env.invoke("planner", "query_evidence", text="leaf area"))
    env.archive.verify_evidence(card_id, "alice")
    after = _payload(await env.invoke("planner", "query_evidence", text="leaf area"))

    assert [c["verified"] for c in before["cards"]] == [False]
    assert [c["verified"] for c in after["cards"]] == [True]


async def test_the_proposed_card_can_be_cited_and_is_flagged_until_verified(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)
    card_id = _payload(await _propose(run, source_id))["card_id"]
    cited = {"id": "light-on", "channel": "light", "at": "06:00", "level": 60, "evidence": card_id}
    sheet = env.sheet_json(timed_actions=[cited])

    unverified = _payload(await env.invoke("planner", "validate_run_sheet", run_sheet=sheet))
    env.archive.verify_evidence(card_id, "alice")
    verified = _payload(await env.invoke("planner", "validate_run_sheet", run_sheet=sheet))

    assert "unverified_source" in {f["code"] for f in unverified["findings"]}
    assert "unverified_source" not in {f["code"] for f in verified["findings"]}


async def test_a_model_cannot_propose_a_local_card(env, tmp_path):
    """A model cannot have taken a local measurement: only an operator records one."""
    run, source_id = await card_run(env, tmp_path)

    outcome = await _propose(run, source_id, source_class="local", citation="our tent log")

    assert outcome.is_error and "invalid input" in outcome.content
    assert env.archive.evidence_entries() == ()


async def test_a_refused_local_proposal_does_not_use_up_the_tasks_proposals(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)
    await _propose(run, source_id, source_class="local")

    assert env.archive.evidence_count_from(run.task.id) == 0


async def test_a_local_card_without_a_verification_is_flagged_in_the_plan_check(env):
    """Even a card that got into the archive as unverified local evidence earns no exemption."""
    from growbridge.archive.models import EvidenceCard

    seeded = EvidenceCard(id="card-l", source_class="local", citation="tent log", claim="par 180")
    env.archive.add_evidence(seeded, source="model:planner", task_id="task-1")
    cited = {"id": "light-on", "channel": "light", "at": "06:00", "level": 60, "evidence": "card-l"}
    sheet = env.sheet_json(timed_actions=[cited])

    body = _payload(await env.invoke("planner", "validate_run_sheet", run_sheet=sheet))

    assert "unverified_source" in {f["code"] for f in body["findings"]}


# --- calibration: a model cannot claim it -----------------------------------------------------


@pytest.mark.parametrize("claimed", [True, False])
async def test_a_proposal_cannot_claim_calibration(env, tmp_path, claimed):
    run, source_id = await card_run(env, tmp_path)

    outcome = await _propose(run, source_id, calibrated=claimed)

    assert outcome.is_error and "invalid input" in outcome.content
    assert env.archive.evidence_entries() == ()


async def test_a_proposed_card_is_stored_uncalibrated(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)
    card_id = _payload(await _propose(run, source_id))["card_id"]

    (found,) = env.archive.evidence([card_id])

    assert found.calibrated is False and found.verified is False


async def test_the_planner_sees_a_proposed_card_as_uncalibrated_even_after_verification(
    env, tmp_path
):
    run, source_id = await card_run(env, tmp_path)
    card_id = _payload(await _propose(run, source_id))["card_id"]
    env.archive.verify_evidence(card_id, "alice")

    body = _payload(await env.invoke("planner", "query_evidence", text="leaf area"))

    assert [(c["verified"], c["calibrated"]) for c in body["cards"]] == [(True, False)]


async def test_the_plan_check_keeps_the_uncalibrated_hint_until_an_operator_attests(env, tmp_path):
    run, source_id = await card_run(env, tmp_path)
    plain = _payload(await _propose(run, source_id, claim="claim one"))["card_id"]
    attested = _payload(await _propose(run, source_id, claim="claim two"))["card_id"]
    env.archive.verify_evidence(plain, "alice")
    env.archive.verify_evidence(attested, "alice", "measured here", True)
    cites = [
        {"id": "light-on", "channel": "light", "at": "06:00", "level": 60, "evidence": plain},
        {"id": "light-off", "channel": "light", "at": "22:00", "level": 0, "evidence": attested},
    ]
    sheet = env.sheet_json(timed_actions=cites)

    body = _payload(await env.invoke("planner", "validate_run_sheet", run_sheet=sheet))

    hints = [f["message"] for f in body["findings"] if f["code"] == "uncalibrated"]
    assert any(plain in message for message in hints)
    assert not any(attested in message for message in hints)
