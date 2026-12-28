import pytest

from growbridge.vocab import packaged_catalog
from growbridge.vocab.desk import CatalogDesk, ProposalRefused
from growbridge.vocab.proposal_checks import proposed_entry
from growbridge.vocab.proposals import CatalogProposals, ProposalOrigin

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


def desk(db, clock, installed):
    return CatalogDesk(CatalogProposals(db, clock), packaged_catalog(), installed.append)


def propose(d, fields=OK, by="operator:alice"):
    return d.propose(fields, by, ProposalOrigin(), packaged_catalog()).proposal.id


def test_confirm_installs_a_catalog_with_the_entry(db, clock):
    installed = []
    d = desk(db, clock, installed)
    pid = propose(d)
    assert d.confirm(pid, "operator:root").state == "confirmed"
    assert installed[-1].get("leaf_spad").method == OK["method"]


def test_a_bad_proposal_is_refused_with_its_problems(db, clock):
    with pytest.raises(ProposalRefused) as refused:
        propose(desk(db, clock, []), {**OK, "kind": "factor"})
    assert refused.value.reason == "catalog_proposal_invalid"
    assert refused.value.params["problems"][0]["code"] == "factor_deferred"


def test_the_second_confirm_of_the_same_id_is_refused_and_changes_nothing(db, clock):
    installed = []
    d = desk(db, clock, installed)
    first = propose(d)
    second = propose(d, {**OK, "method": "other"}, "operator:bob")
    d.confirm(first, "operator:root")
    with pytest.raises(ProposalRefused) as refused:
        d.confirm(second, "operator:root")
    assert refused.value.reason == "catalog_id_taken"
    assert refused.value.params == {"variable_id": "leaf_spad"}
    assert len(installed) == 1
    assert d.proposals.record(second).state == "pending"


def test_only_pending_proposals_can_be_reviewed_or_withdrawn(db, clock):
    d = desk(db, clock, [])
    pid = propose(d)
    d.withdraw(pid, "operator:alice", "typo")
    with pytest.raises(ProposalRefused) as refused:
        d.confirm(pid, "operator:root")
    assert refused.value.reason == "catalog_proposal_not_pending"
    assert refused.value.params == {"proposal_id": pid, "state": "withdrawn"}
    with pytest.raises(ProposalRefused):
        d.reject(pid, "operator:root")
    with pytest.raises(ProposalRefused):
        d.withdraw(pid, "operator:alice", "again")


def test_an_unknown_proposal_is_not_found(db, clock):
    with pytest.raises(ProposalRefused) as refused:
        desk(db, clock, []).confirm("cprop_nope", "operator:root")
    assert refused.value.reason == "record_not_found"
    assert refused.value.params == {"record_kind": "catalog_proposal", "record_id": "cprop_nope"}


def test_reject_leaves_the_catalog_alone(db, clock):
    installed = []
    d = desk(db, clock, installed)
    pid = propose(d)
    assert d.reject(pid, "operator:root", "no").state == "rejected"
    assert installed == [] and d.merged().catalog.get("leaf_spad") is None


def test_the_shown_state_follows_the_merge(db, clock):
    d = desk(db, clock, [])
    pid = propose(d)
    assert d.shown_state(d.proposals.record(pid), d.merged()) == "pending"
    d.confirm(pid, "operator:root")
    assert d.shown_state(d.proposals.record(pid), d.merged()) == "confirmed"


def confirmed_in_ledger(d, entry):
    """A confirmed entry as an earlier release left it: the ledger holds it, unchecked by this
    release's packaged catalog."""
    pid = d.proposals.propose(entry, "operator:alice").proposal.id
    return d.proposals.review(pid, "confirmed", "operator:root")


def test_a_confirmed_entry_the_package_now_holds_is_shown_as_released(db, clock):
    d = desk(db, clock, [])
    record = confirmed_in_ledger(d, packaged_catalog().get("canopy_area_growth"))
    assert d.shown_state(record, d.merged()) == "released"
    assert d.conflict_of(record, d.merged()) is None


@pytest.mark.parametrize(
    ("change", "clash"),
    [
        ({"method": "by hand"}, "id"),
        ({"id": "temp"}, "alias"),
        ({"id": "leaf_x", "quantity": "colour"}, "invalid"),
    ],
)
def test_a_confirmed_entry_that_clashes_is_shown_as_a_conflict(db, clock, change, clash):
    d = desk(db, clock, [])
    entry = packaged_catalog().get("canopy_area_growth").model_copy(update=change)
    record = confirmed_in_ledger(d, entry)
    assert d.shown_state(record, d.merged()) == "conflict"
    assert d.conflict_of(record, d.merged()).clash == clash


def test_a_confirm_the_merge_refuses_is_invalid_and_rolls_everything_back(db, clock):
    installed = []
    d = desk(db, clock, installed)
    # The field checks read only the fields a proposal can send, so only the merge sees the alias.
    entry = proposed_entry(OK).model_copy(update={"aliases": ("spad",)})
    pid = d.proposals.propose(entry, "operator:alice").proposal.id

    with pytest.raises(ProposalRefused) as refused:
        d.confirm(pid, "operator:root", "ok")

    detail = "leaf_spad: only sensor entries have aliases"
    assert refused.value.reason == "catalog_proposal_invalid"
    assert detail in refused.value.message
    assert refused.value.params == {
        "problems": [{"field": "id", "code": "invalid", "message": detail, "expected": None}]
    }
    assert installed == []
    record = d.proposals.record(pid)
    assert record.state == "pending" and record.review is None
    assert d.proposals.confirmed_entries() == () and d.merged().catalog is d.base
    assert d.reject(pid, "operator:root").state == "rejected"  # it can still be settled


def test_confirming_a_photoperiod_installs_a_factor_with_applies(db, clock):
    installed = []
    d = desk(db, clock, installed)
    fields = {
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
    d.confirm(propose(d, fields), "operator:root")
    assert installed[-1].get("photoperiod").applies.measure == "daily_hours"
