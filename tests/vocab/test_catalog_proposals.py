import inspect
import logging

from growbridge.archive.db import Database
from growbridge.vocab import proposals as proposals_module
from growbridge.vocab.catalog import Variable
from growbridge.vocab.proposals import (
    CatalogProposals,
    ProposalOrigin,
    read_confirmed_entries,
)

SPAD = Variable(
    id="leaf_spad",
    kind="manual",
    label_en="Leaf SPAD",
    label_zh="叶片 SPAD",
    quantity="score",
    unit="1",
    method="SPAD-502, three readings",
    min=0,
    max=80,
)


def test_a_proposal_starts_pending_and_keeps_its_origin(db, clock):
    ledger = CatalogProposals(db, clock)
    origin = ProposalOrigin(
        drafted_by="model:guide", guide_session_id="g1", draft_id="d-1", project_id="p1"
    )
    record = ledger.propose(SPAD, "operator:alice", origin)
    assert record.state == "pending" and record.proposal.id.startswith("cprop_")
    assert ledger.record(record.proposal.id).proposal.origin == origin
    assert ledger.record(record.proposal.id).proposal.entry == SPAD


def test_the_first_review_stays(db, clock):
    ledger = CatalogProposals(db, clock)
    pid = ledger.propose(SPAD, "operator:alice").proposal.id
    ledger.review(pid, "confirmed", "operator:root", "ok")
    assert ledger.review(pid, "rejected", "operator:root").review.decision == "confirmed"


def test_withdrawal_wins_over_a_review_in_the_state(db, clock):
    ledger = CatalogProposals(db, clock)
    pid = ledger.propose(SPAD, "operator:alice").proposal.id
    assert ledger.review(pid, "confirmed", "operator:root").state == "confirmed"
    assert ledger.withdraw(pid, "operator:alice", "typo").state == "withdrawn"


def test_the_first_withdrawal_stays(db, clock):
    ledger = CatalogProposals(db, clock)
    pid = ledger.propose(SPAD, "operator:alice").proposal.id
    first = ledger.withdraw(pid, "operator:alice", "typo").withdrawal
    again = ledger.withdraw(pid, "operator:root", "another reason").withdrawal
    assert again == first and (again.actor, again.reason) == ("operator:alice", "typo")


def test_a_rejected_proposal_is_rejected_and_never_a_confirmed_entry(db, clock):
    ledger = CatalogProposals(db, clock)
    pid = ledger.propose(SPAD, "operator:alice").proposal.id
    assert ledger.review(pid, "rejected", "operator:root", "no").state == "rejected"
    assert ledger.record(pid).state == "rejected"
    assert ledger.confirmed_entries() == ()


def test_reading_a_database_with_the_tables_gives_only_what_is_confirmed(db, clock):
    ledger = CatalogProposals(db, clock)
    assert read_confirmed_entries(db) == ()  # the tables are there, and empty
    pids = {}
    for name in ("leaf_a", "leaf_b", "leaf_c", "leaf_d"):
        entry = SPAD.model_copy(update={"id": name})
        pids[name] = ledger.propose(entry, "operator:alice").proposal.id
    ledger.review(pids["leaf_a"], "confirmed", "operator:root")
    ledger.review(pids["leaf_b"], "rejected", "operator:root")
    ledger.review(pids["leaf_c"], "confirmed", "operator:root")
    ledger.withdraw(pids["leaf_c"], "operator:alice", "typo")
    assert read_confirmed_entries(db) == (SPAD.model_copy(update={"id": "leaf_a"}),)


def test_confirmed_entries_follow_proposal_order_and_skip_the_rest(db, clock):
    ledger = CatalogProposals(db, clock)
    a = ledger.propose(SPAD, "operator:alice").proposal.id
    b = ledger.propose(SPAD.model_copy(update={"id": "leaf_n"}), "operator:alice").proposal.id
    ledger.propose(SPAD.model_copy(update={"id": "leaf_x"}), "operator:alice")
    ledger.review(b, "confirmed", "operator:root")
    ledger.review(a, "confirmed", "operator:root")
    assert [v.id for v in ledger.confirmed_entries()] == ["leaf_spad", "leaf_n"]
    assert read_confirmed_entries(db) == ledger.confirmed_entries()


def test_a_withdrawn_confirmation_is_not_a_confirmed_entry(db, clock):
    ledger = CatalogProposals(db, clock)
    pid = ledger.propose(SPAD, "operator:alice").proposal.id
    ledger.review(pid, "confirmed", "operator:root")
    ledger.withdraw(pid, "operator:alice", "typo")
    assert ledger.confirmed_entries() == ()


def test_an_unknown_proposal_id_raises_key_error(db, clock):
    ledger = CatalogProposals(db, clock)
    for call in (
        lambda: ledger.review("cprop_nope", "confirmed", "operator:root"),
        lambda: ledger.withdraw("cprop_nope", "operator:alice", "x"),
    ):
        try:
            call()
        except KeyError:
            continue
        raise AssertionError("expected KeyError")
    assert ledger.record("cprop_nope") is None


def test_the_ledger_never_updates_or_deletes():
    source = inspect.getsource(proposals_module)
    assert "UPDATE" not in source and "DELETE" not in source


def test_reading_an_old_database_creates_nothing(tmp_path):
    db = Database(tmp_path / "workflow.sqlite3")
    assert read_confirmed_entries(db) == ()
    assert db.one("SELECT name FROM sqlite_master WHERE name = 'catalog_proposals'") is None


def unreadable_rows(db) -> tuple[str, str]:
    """Two confirmed proposals written around the ledger whose entries cannot be read: one is not
    JSON, the other is JSON that is not a catalog entry."""
    for seq, (pid, entry) in enumerate(
        (("cprop_text", "{not json"), ("cprop_shape", '{"id": 7}')), 90
    ):
        db.execute(
            "INSERT INTO catalog_proposals(id, seq, entry, proposed_by, at) VALUES (?, ?, ?, ?, ?)",
            (pid, seq, entry, "operator:alice", 1.0),
        )
        db.execute(
            "INSERT INTO catalog_proposal_reviews VALUES (?, ?, ?, ?, ?)",
            (pid, "confirmed", "operator:root", "", 2.0),
        )
    return "cprop_text", "cprop_shape"


def warned(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def test_an_unreadable_row_is_skipped_with_a_warning_naming_it(db, clock, caplog):
    ledger = CatalogProposals(db, clock)
    good = ledger.propose(SPAD, "operator:alice").proposal.id
    ledger.review(good, "confirmed", "operator:root")
    bad = unreadable_rows(db)

    with caplog.at_level(logging.WARNING):
        records = ledger.records()
        confirmed = ledger.confirmed_entries()
        read = read_confirmed_entries(db)
        single = ledger.record(bad[0])

    assert [r.proposal.id for r in records] == [good]
    assert confirmed == read == (SPAD,)
    assert single is None
    assert all(pid in warned(caplog) for pid in bad)
