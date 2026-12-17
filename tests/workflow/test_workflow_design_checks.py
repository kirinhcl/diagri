import pytest
from rulebook_fixtures import BOOK

from growbridge.archive.models import Allocation
from growbridge.planning.rulebook import packaged_rulebook
from growbridge.ports import Finding
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow.design_checks import check_json
from growbridge.workflow.service import WorkflowService

PROTOCOL_ID = make_protocol().id


def uncontrolled(project_id: str):
    """A protocol whose control treatment is never allocated."""
    allocations = tuple(
        Allocation(round=n, block=1 + n // 3, unit="tent-1", treatment_id="high")
        for n in range(1, 5)
    )
    return make_protocol(project_id=project_id, allocations=allocations)


def blocking(sheet) -> list[Finding]:
    return [Finding(code="x_blocked", message="blocked")]


async def test_saving_a_protocol_records_its_design_check(world):
    await world.design()
    check = world.svc.checks.latest("protocol_saved", PROTOCOL_ID, 1)
    assert check is not None and check.findings == ()
    assert check.rulebook_version == packaged_rulebook().version


async def test_resaving_the_same_protocol_version_records_nothing_new(world):
    await world.design()
    world.svc.save_protocol(world.svc.store.protocol(PROTOCOL_ID, 1), world.op)
    assert world.svc.checks.count("protocol_saved", PROTOCOL_ID) == 1


def test_a_protocol_with_blocking_design_findings_is_saved_and_recorded(world):
    project = world.svc.create_project("p", world.op)
    saved = world.svc.save_protocol(uncontrolled(project), world.op)
    check = world.svc.checks.latest("protocol_saved", PROTOCOL_ID, 1)
    assert saved.version == 1 and check is not None
    assert "missing_control" in [f.code for f in check.findings]


async def test_submitting_a_run_sheet_records_its_check(world):
    await world.pending()
    sheet = world.sheet()
    check = world.svc.checks.latest("run_sheet_submitted", sheet.id, sheet.version)
    assert check is not None and check.subject_digest == sheet.digest()


async def test_a_refused_draft_records_nothing(world):
    await world.design()
    world.svc.validate = blocking
    sheet = world.sheet()
    findings = world.svc.submit_run_sheet(world.round_id, sheet, world.op)
    assert findings and world.svc.checks.count("run_sheet_submitted", sheet.id) == 0


async def test_each_approval_is_recorded(world):
    sheet = world.sheet()
    await world.approved()
    world.svc.validate = blocking
    world.svc.revalidate("stage-1")  # blocking now: the approval is voided
    world.svc.validate = None
    world.svc.approve("stage-1", world.op)
    assert world.svc.checks.count("run_sheet_approved", sheet.id) == 2
    assert check_json(world.svc.checks.latest("run_sheet_approved", sheet.id, 1))["event"] == (
        "run_sheet_approved"
    )


def test_check_json_of_nothing_is_nothing():
    assert check_json(None) is None


def test_records_carry_rule_ids(db, clock, control, world):
    flow = WorkflowService(db, clock, control, check_treatments=False)
    flow.rulebook = BOOK
    project = flow.create_project("p", world.op)
    flow.save_protocol(uncontrolled(project), world.op)
    (finding,) = [
        f
        for f in flow.checks.latest("protocol_saved", PROTOCOL_ID, 1).findings
        if f.code == "missing_control"
    ]
    assert finding.rules == ("R-001",)


def test_a_failing_record_leaves_no_protocol_version(world, monkeypatch):
    project = world.svc.create_project("p", world.op)

    def boom(check):
        raise RuntimeError("disk full")

    monkeypatch.setattr(world.svc.checks, "record", boom)
    with pytest.raises(RuntimeError):
        world.svc.save_protocol(make_protocol(project_id=project), world.op)
    assert world.svc.store.protocol(PROTOCOL_ID, 1) is None


def boom(check):
    raise RuntimeError("disk full")


async def test_a_failing_record_leaves_no_submitted_stage(world, monkeypatch):
    await world.design()
    monkeypatch.setattr(world.svc.checks, "record", boom)
    with pytest.raises(RuntimeError):
        world.svc.submit_run_sheet(world.round_id, world.sheet(), world.op)
    assert world.svc.store.find_stage("stage-1") is None
    assert world.round_state() == "designing"


async def test_a_failing_record_leaves_no_approval(world, monkeypatch):
    await world.pending()
    monkeypatch.setattr(world.svc.checks, "record", boom)
    with pytest.raises(RuntimeError):
        world.svc.approve("stage-1", world.op)
    assert world.svc.approvals("stage-1") == ()
    assert world.svc.stage("stage-1").state.value == "pending_review"
