"""Evidence cards from the literature agent: source fields and the stored automatic check."""

import pytest

from growbridge.archive.db import Database
from growbridge.archive.models import EvidenceCard, EvidenceCheck
from growbridge.archive.store import STEPS, Archive
from growbridge.sim.clock import FakeClock

NEW_KEYS = {"source_url", "doi", "source_sha256", "quote", "quote_from", "accessed_at"}


def card(ident: str, **fields) -> EvidenceCard:
    values = {"id": ident, "source_class": "paper", "citation": "c", "claim": "x"}
    return EvidenceCard(**{**values, **fields})


def check(card_id: str, **fields) -> EvidenceCheck:
    values = {"card_id": card_id, "at": 5.0, "source_kind": "web", "quote_found": True}
    return EvidenceCheck(**{**values, **fields})


def test_a_literature_card_keeps_its_source_fields(archive):
    sent = card(
        "a",
        source_url="https://example.org/p",
        doi="10.1/abc",
        source_sha256="f" * 64,
        quote="grew 3 cm",
        quote_from="abstract",
        accessed_at="2026-12-11",
    )
    archive.add_evidence(sent, source="model:literature")

    (stored,) = archive.evidence(["a"])
    for name in NEW_KEYS:
        assert getattr(stored, name) == getattr(sent, name)


def test_a_card_without_the_new_fields_dumps_the_old_keys():
    assert not NEW_KEYS & set(card("a").model_dump())


def test_the_check_is_stored_with_the_card(archive):
    stored = check("a", value_in_quote=True, doi_matches=None)
    archive.add_evidence(card("a"), source="model:literature", task_id="t1", check=stored)

    assert archive.evidence_check("a") == stored
    assert archive.evidence_check("nope") is None


def test_a_repeated_card_keeps_its_first_check(archive):
    first = check("a", value_in_quote=True)
    archive.add_evidence(card("a"), source="model:literature", task_id="t1", check=first)

    archive.add_evidence(
        card("a"), source="model:literature", task_id="t1", check=check("a", value_in_quote=False)
    )

    assert archive.evidence_check("a") == first
    assert archive.evidence_ids_from("t1") == ("a",)


def test_a_check_for_another_card_is_refused_and_nothing_is_stored(archive):
    with pytest.raises(ValueError):
        archive.add_evidence(card("a"), source="model:literature", check=check("b"))

    assert archive.evidence(["a"]) == ()
    assert archive.evidence_check("b") is None
    assert archive.evidence_check("a") is None


def test_cards_proposed_by_a_task_are_listed_in_order(archive):
    archive.add_evidence(card("b"), source="model:literature", task_id="t1")
    archive.add_evidence(card("z"), source="model:literature", task_id="t2")
    archive.add_evidence(card("a"), source="model:literature", task_id="t1")

    assert archive.evidence_ids_from("t1") == ("b", "a")
    assert archive.evidence_ids_from("none") == ()


def test_the_source_of_each_card_is_returned(archive):
    archive.add_evidence(card("a"), source="model:literature", task_id="t1")
    archive.add_evidence(card("b"), source="operator:u1")
    archive.add_evidence(card("c"))

    assert archive.evidence_source_of(["a", "b", "c", "q"]) == {
        "a": "model:literature",
        "b": "operator:u1",
    }
    assert archive.evidence_source_of([]) == {}


def test_an_archive_from_before_the_checks_table_opens(tmp_path):
    database = Database(tmp_path / "old.db")
    database.migrate("archive", STEPS[:-1])
    try:
        archive = Archive(database, tmp_path / "archive", FakeClock())
        archive.add_evidence(card("a"), source="operator:u1")

        assert archive.evidence_check("a") is None
    finally:
        database.close()
