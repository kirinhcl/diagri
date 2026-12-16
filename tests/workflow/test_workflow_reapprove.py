"""Renewing the approval of a paused or manual stage after the device capabilities changed
(design 2026-11-25-reapprove-after-capability-change, on top of 2026-12-01-renew-approval): the
renewal is recorded as an intervention, it counts the run sheet's findings as the review of a
started stage does, and only an operator's confirmed resume or handback makes one."""

import pytest

from growbridge.archive.evidence_ledger import EvidenceRelation
from growbridge.archive.models import Channel, Condition, EvidenceCard, RuleAction
from growbridge.archive.store import Archive
from growbridge.planning.evidence_validity import evidence_gate
from growbridge.planning.validate import validate_run_sheet
from growbridge.ports import Denied, Difference, StageEventKind
from growbridge.sim.fixtures import humidity_rule, light_day, make_safety

RENEWED = "approval_renewed"
VERSIONS = {"from": "caps-1", "to": "caps-2"}
DIFF = Difference(channel=Channel.LIGHT, field="level", expected=60, actual=0)


@pytest.fixture
def handed(world) -> list[dict]:
    """Interventions as the workflow hands them on after each commit."""
    sent: list[dict] = []
    world.svc.on_intervention = sent.append
    return sent


@pytest.fixture
def archive(db, tmp_path, clock) -> Archive:
    return Archive(db, tmp_path / "archive", clock)


def renewals(world) -> list[dict]:
    rows = world.svc.interventions("experiment-stage-1")
    return [row for row in rows if row["kind"] == RENEWED]


def new_approvals(world) -> list:
    return [a for a in world.svc.approvals("stage-1") if a.capability_version == "caps-2"]


async def paused_with_new_capabilities(world, **fields) -> None:
    await world.running(**fields)
    await world.svc.pause_stage("stage-1", world.op, "outlet")
    world.control.capability_version = "caps-2"


# --- the renewal is an intervention ------------------------------------------------------------


async def test_a_renewed_resume_records_the_device_change_as_an_intervention(world, handed):
    await paused_with_new_capabilities(world)

    await world.svc.resume_stage("stage-1", world.op, renew_approval=True)

    [noted] = renewals(world)
    assert (noted["stage_id"], noted["operator"]) == ("stage-1", "op-1")
    assert noted["renewed_approval"] == VERSIONS
    assert [item["kind"] for item in handed] == [RENEWED]
    assert handed[0]["detail"] == {"renewed_approval": VERSIONS}
    resumed = world.svc.history("stage-1")[-1]
    assert resumed["event"] == "resume" and resumed["detail"]["renewed_approval"] == VERSIONS


async def test_a_renewed_handback_records_it_next_to_the_accepted_differences(world, handed):
    await world.running()
    await world.svc.takeover("stage-1", world.op)
    world.control.capability_version = "caps-2"
    world.control.diffs = (DIFF,)

    runtime, _ = await world.svc.handback(
        "stage-1", world.op, accept_as_intervention=True, renew_approval=True
    )

    assert runtime.state.value == "running"
    kinds = [row["kind"] for row in world.svc.interventions("experiment-stage-1")]
    assert kinds == ["takeover", "accepted", RENEWED]
    assert [item["kind"] for item in handed] == kinds
    assert renewals(world)[0]["renewed_approval"] == VERSIONS


async def test_a_refused_renewal_records_no_intervention(world, handed):
    await paused_with_new_capabilities(world)
    world.control.diffs = (DIFF,)  # an operator's pause: a difference refuses the resume

    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op, renew_approval=True)

    assert caught.value.reason == "device_differs_from_run_sheet"
    assert world.state() == "paused"
    assert renewals(world) == [] and handed == [] and new_approvals(world) == []


async def test_a_resume_without_the_confirmation_renews_nothing(world, handed):
    await paused_with_new_capabilities(world)

    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op)

    assert (caught.value.reason, caught.value.params.get("renewable")) == (
        "capabilities_changed",
        True,
    )
    assert renewals(world) == [] and handed == [] and new_approvals(world) == []


async def test_the_automatic_resume_never_renews_an_approval(world, handed):
    await world.running()
    await world.report(StageEventKind.DISCONNECT_AFFECTS)
    world.control.capability_version = "caps-2"
    assert world.svc.renewable_approval("stage-1") is not None

    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)

    assert caught.value.reason == "capabilities_changed"
    assert world.state() == "paused"
    assert renewals(world) == [] and handed == [] and new_approvals(world) == []


# --- what blocks a renewal: the findings as the review of a started stage counts them ----------


def card(card_id: str) -> EvidenceCard:
    return EvidenceCard(id=card_id, source_class="paper", citation="Doe 2020", claim="c")


def supersede(archive: Archive, old: str, new: str) -> None:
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
    archive.ledger.add_relation(relation, confirmed_by="op")


def citing(ref: str):
    """The fixture's light day, its first action citing ``ref``."""
    first, *rest = light_day(60)
    return (first.model_copy(update={"evidence": ref}), *rest)


async def test_a_citation_superseded_after_the_start_does_not_block_the_renewal(world, archive):
    """Past review the evidence-validity findings only inform: a stage that already runs is not
    stopped by them, so a device change does not turn them into a stop either."""
    world.svc.validate = lambda sheet: evidence_gate(sheet, archive)
    archive.add_evidence(card("old"))
    archive.add_evidence(card("new"))
    await paused_with_new_capabilities(world, timed_actions=citing("old"))
    supersede(archive, "old", "new")
    found = world.svc.validate(world.svc.stage("stage-1").run_sheet)
    assert {f.code for f in found if f.blocking} == {"superseded_source"}

    assert world.svc.renewable_approval("stage-1") is not None
    runtime = await world.svc.resume_stage("stage-1", world.op, renew_approval=True)

    assert runtime.state.value == "running"
    assert len(new_approvals(world)) == 1 and len(renewals(world)) == 1


def warm_light():
    """Light 80 above 30 C: meets the fixture's overheat protection (above 35 C, light 0)."""
    return humidity_rule(
        id="warm-light",
        sensor="temp",
        unit="C",
        trigger=Condition(op=">", value=30),
        recover=Condition(op="<", value=20),
        action=RuleAction(channel=Channel.LIGHT, level=80),
        release=None,
    )


async def test_a_sheet_the_safety_configuration_now_blocks_is_not_renewed(world, handed):
    """A renewal checks the sheet under the safety configuration in force: one approved after
    the start that the sheet contradicts keeps the stage paused, whatever the operator confirms."""
    control = world.control
    world.svc.validate = lambda sheet: validate_run_sheet(
        sheet, control.capabilities(), control.safety()
    )
    control.safety_config = None  # no protection when the sheet is approved and started
    await paused_with_new_capabilities(world, feedback_rules=(warm_light(),))
    control.safety_config = make_safety(approved_by="op-1", approved_at=2.0)
    found = world.svc.validate(world.svc.stage("stage-1").run_sheet)
    assert {f.code for f in found if f.blocking} == {"safety_conflict"}

    assert world.svc.renewable_approval("stage-1") is None
    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op, renew_approval=True)

    assert (caught.value.reason, caught.value.params.get("renewable")) == (
        "capabilities_changed",
        False,
    )
    assert world.state() == "paused"
    assert renewals(world) == [] and handed == [] and new_approvals(world) == []
