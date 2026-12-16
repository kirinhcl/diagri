"""Over the workbench: renewing a started stage's approval after a device change. The review read
and the renewal agree on what blocks, and the stage history shows the renewal as an intervention
(design 2026-11-25-reapprove-after-capability-change)."""

from growbridge.archive.evidence_ledger import EvidenceRelation
from growbridge.archive.models import EvidenceCard
from growbridge.planning.evidence_validity import evidence_gate

STAGE = "/wb/stages/stage-1"


def card(card_id: str) -> EvidenceCard:
    return EvidenceCard(id=card_id, source_class="paper", citation="Doe 2020", claim="c")


def supersede(bench, old: str, new: str) -> None:
    relation = EvidenceRelation(
        id=f"{new}-over-{old}",
        kind="supersedes",
        subject_id=new,
        object_id=old,
        reason="newer",
        source="operator:op",
        task_id=None,
        project_id=None,
        proposed_in=None,
        at=1.0,
    )
    bench.archive.ledger.add_relation(relation, confirmed_by="op")


def started(bench, operator, sheet=None) -> None:
    if sheet is None:
        bench.pending()
    else:
        bench.workflow.submit_run_sheet(bench.round_id, sheet, bench.designer)
    assert bench.approve(operator).status_code == 200
    assert bench.post(operator, f"{STAGE}/start").status_code == 200


def test_a_superseded_citation_neither_blocks_the_review_nor_the_renewal(bench, operator):
    bench.workflow.validate = lambda sheet: evidence_gate(sheet, bench.archive)
    bench.archive.add_evidence(card("old"))
    bench.archive.add_evidence(card("new"))
    bench.seed_round()
    base = bench.sheet()
    first, *rest = base.timed_actions
    cited = (first.model_copy(update={"evidence": "old"}), *rest)
    started(bench, operator, base.model_copy(update={"timed_actions": cited}))
    assert bench.post(operator, f"{STAGE}/pause", {"reason": "outlet"}).status_code == 200
    supersede(bench, "old", "new")
    bench.control.capability_version = "caps-2"

    review = operator.get(f"{STAGE}/run-sheet").json()
    resumed = bench.post(operator, f"{STAGE}/resume", {"renew_approval": True})

    assert "superseded_source" in {finding["code"] for finding in review["findings"]}
    assert review["blocking"] is False and review["renewable"] is not None
    assert resumed.status_code == 200 and resumed.json()["state"] == "running"


def test_the_stage_history_shows_the_renewal_as_an_intervention(bench, operator):
    started(bench, operator)
    assert bench.post(operator, f"{STAGE}/takeover").status_code == 200
    bench.control.capability_version = "caps-2"

    body = {"accept_as_intervention": False, "renew_approval": True}
    back = bench.post(operator, f"{STAGE}/handback", body)
    read = operator.get(f"{STAGE}/history").json()

    assert back.status_code == 200
    [renewal] = [item for item in read["interventions"] if item["kind"] == "approval_renewed"]
    assert renewal["operator"] == "alice"
    assert renewal["renewed_approval"] == {"from": "caps-1", "to": "caps-2"}
    handback = [row for row in read["history"] if row["event"] == "handback"][-1]
    assert handback["detail"]["renewed_approval"] == renewal["renewed_approval"]
