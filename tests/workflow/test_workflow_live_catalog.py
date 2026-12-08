import logging

from growbridge.research.holdout import HoldoutRegistry
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol
from growbridge.vocab.catalog import Variable
from growbridge.vocab.checks import check_protocol
from growbridge.vocab.proposals import CatalogProposals, ProposalOrigin
from growbridge.workbench.evidence import EvidenceRoutes
from growbridge.workflow.service import WorkflowService
from tests.vocab_support import TEST_CATALOG

OK = {
    "id": "leaf_spad",
    "kind": "manual",
    "label_en": "Leaf SPAD",
    "label_zh": "叶片 SPAD",
    "quantity": "score",
    "unit": "1",
    "method": "SPAD-502, three readings",
    "min": 0,
    "max": 80,
}


def service(db, clock):
    return WorkflowService(db, clock, FakeControl(clock), catalog=TEST_CATALOG)


def confirm_spad(flow):
    pid = flow.catalog_desk.propose(OK, "operator:alice", ProposalOrigin(), flow.catalog)
    flow.catalog_desk.confirm(pid.proposal.id, "operator:root")


def test_a_confirmed_entry_is_known_everywhere_at_once(db, clock):
    flow = service(db, clock)
    evidence = EvidenceRoutes(None, lambda: flow.catalog)
    holdouts = HoldoutRegistry(db, clock, None, lambda: flow.catalog)
    assert holdouts.catalog.canonical("leaf_spad") is None
    confirm_spad(flow)
    assert flow.catalog.get("leaf_spad") is not None
    protocol = make_protocol(variables=("canopy_area_growth", "leaf_spad"))
    assert check_protocol(protocol, flow.catalog, frozenset()) == []
    assert holdouts.catalog.canonical("leaf_spad") == "leaf_spad"
    assert evidence.catalog().get("leaf_spad") is not None


def test_a_restart_rebuilds_the_merged_catalog(db, clock):
    confirm_spad(service(db, clock))
    assert service(db, clock).catalog.get("leaf_spad") is not None


def test_a_conflict_does_not_stop_the_service(db, clock, caplog):
    packaged = TEST_CATALOG.get("yield")
    clashing = Variable(**{**packaged.model_dump(mode="json"), "method": "a different method"})
    ledger = CatalogProposals(db, clock)
    ledger.review(ledger.propose(clashing, "operator:alice").proposal.id, "confirmed", "root")
    with caplog.at_level(logging.WARNING):
        flow = service(db, clock)
    assert flow.catalog.get("yield").method == "a different method"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "yield" in warnings[0] and "id clash" in warnings[0] and "stays in effect" in warnings[0]
    assert clashing.defining_digest() in warnings[0] and packaged.defining_digest() in warnings[0]


def test_an_invalid_local_entry_is_left_out_and_logged_with_its_reason(db, clock, caplog):
    ledger = CatalogProposals(db, clock)
    first = Variable(**{**OK, "id": "leaf_spad"})
    second = Variable(**{**OK, "id": "leaf_spad", "method": "another method"})
    for entry in (first, second):
        ledger.review(ledger.propose(entry, "operator:alice").proposal.id, "confirmed", "root")
    with caplog.at_level(logging.WARNING):
        flow = service(db, clock)
    assert flow.catalog.get("leaf_spad").method == first.method
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "leaf_spad" in warnings[0] and "invalid clash" in warnings[0]
    assert "left out" in warnings[0] and second.defining_digest() in warnings[0]
    assert "stays in effect" not in warnings[0]


def test_without_local_entries_the_catalog_is_the_base_object(db, clock):
    assert service(db, clock).catalog is TEST_CATALOG


def test_an_unreadable_confirmed_row_does_not_stop_the_service(db, clock, caplog):
    confirm_spad(service(db, clock))
    db.execute(
        "INSERT INTO catalog_proposals(id, seq, entry, proposed_by, at) VALUES (?, ?, ?, ?, ?)",
        ("cprop_bad", 99, "{not json", "operator:alice", 1.0),
    )
    db.execute(
        "INSERT INTO catalog_proposal_reviews VALUES (?, ?, ?, ?, ?)",
        ("cprop_bad", "confirmed", "operator:root", "", 2.0),
    )
    with caplog.at_level(logging.WARNING):
        flow = service(db, clock)
    assert flow.catalog.get("leaf_spad") is not None
    assert [r.proposal.id for r in flow.catalog_proposals.records()] != []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("cprop_bad" in w for w in warnings)
