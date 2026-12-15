"""The runtime starts from the packaged catalog merged with this deployment's confirmed entries.
The workflow service holds that catalog and replaces it whole when an entry is confirmed; every
other user of the catalog reads it from the service each time, so a confirmed entry is known
everywhere at once, with no restart."""

import pytest

from growbridge.vocab import CatalogError, packaged_catalog
from growbridge.vocab.proposals import ProposalOrigin

SPAD = {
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


async def test_runtime_starts_from_the_packaged_catalog(world):
    runtime = await world.boot()

    assert runtime.workflow.catalog is packaged_catalog()
    assert runtime.holdout.catalog is packaged_catalog()
    assert runtime.holdout.outcomes.catalog is packaged_catalog()


async def test_a_confirmed_entry_reaches_the_holdouts_and_their_outcomes_at_once(world):
    runtime = await world.boot()
    desk = runtime.workflow.catalog_desk
    assert runtime.holdout.catalog.canonical("leaf_spad") is None

    made = desk.propose(SPAD, "operator:alice", ProposalOrigin(), runtime.workflow.catalog)
    desk.confirm(made.proposal.id, "operator:root")

    assert runtime.holdout.catalog is runtime.workflow.catalog
    assert runtime.holdout.catalog.canonical("leaf_spad") == "leaf_spad"
    assert runtime.holdout.outcomes.catalog.canonical("leaf_spad") == "leaf_spad"


async def test_runtime_refuses_to_start_with_a_broken_catalog(world, monkeypatch):
    monkeypatch.setattr("growbridge.vocab.catalog.packaged_text", lambda: "version = [")
    packaged_catalog.cache_clear()
    try:
        with pytest.raises(CatalogError):
            await world.boot()
    finally:
        monkeypatch.undo()
        packaged_catalog.cache_clear()
