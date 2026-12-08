import json
import sqlite3

from dataset_support import CURRENT_CATALOG, EXPERIMENT, PROTOCOL, WINDOW, _measurement, read_rows
from test_dataset_command import ARGS, world  # noqa: F401

from growbridge.archive import snapshot as snap
from growbridge.archive.db import Database
from growbridge.dataset.command import export_dataset
from growbridge.sim.clock import START
from growbridge.vocab.catalog import Variable
from growbridge.vocab.merge import merged_catalog
from growbridge.vocab.proposals import CatalogProposals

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


def _confirm(found, entry):
    db = Database(found.data_dir / "workflow.sqlite3")
    try:
        ledger = CatalogProposals(db, found.clock)
        pid = ledger.propose(entry, "operator:alice").proposal.id
        ledger.review(pid, "confirmed", "operator:root")
    finally:
        db.close()


def _freeze(found, catalog):
    return snap.freeze(
        found.archive,
        EXPERIMENT,
        found.clock,
        START,
        START + WINDOW,
        60,
        90,
        declared=PROTOCOL.variables,
        catalog=catalog,
    )


def _croissant(out):
    return json.loads((out / "croissant.json").read_text(encoding="utf-8"))


def _props(out):
    return {p["name"]: p["value"] for p in _croissant(out)["additionalProperty"]}


def test_a_round_measuring_a_local_variable_exports_and_marks_it(tmp_path, world):  # noqa: F811
    _confirm(world, SPAD)
    world.archive.add_measurement(
        _measurement("m-spad", batch="batch-1", metric="leaf_spad", unit="1", method="SPAD-502")
    )
    frozen = _freeze(world, merged_catalog(CURRENT_CATALOG, (SPAD,)).catalog)
    out = tmp_path / "out"
    export_dataset(world.data_dir, frozen.id, out, *ARGS)
    rows = read_rows((out / "variables.csv").read_bytes())
    local = {r["variable_id"]: r["local"] for r in rows}
    assert local["leaf_spad"] == "true"
    assert {v for k, v in local.items() if k != "leaf_spad"} == {"false"}
    props = _props(out)
    assert props["local_variable_ids"] == '["leaf_spad"]'
    assert props["current_catalog_digest"] != CURRENT_CATALOG.digest
    assert (
        props["current_catalog_digest"] == merged_catalog(CURRENT_CATALOG, (SPAD,)).catalog.digest
    )


def _table_names(path):
    connection = sqlite3.connect(path)
    try:
        return {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
    finally:
        connection.close()


def _ledger_steps(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT COUNT(*) FROM schema_steps WHERE namespace = 'catalog_proposals'"
        ).fetchone()[0]
    finally:
        connection.close()


def _make_old(path):
    """A workflow database from before the catalog ledger: neither tables nor migration rows."""
    connection = sqlite3.connect(path)
    try:
        for name in (
            "catalog_proposal_reviews",
            "catalog_proposal_withdrawals",
            "catalog_proposals",
        ):
            connection.execute(f"DROP TABLE {name}")
        connection.execute("DELETE FROM schema_steps WHERE namespace = 'catalog_proposals'")
        connection.commit()
    finally:
        connection.close()


def test_an_old_database_exports_with_no_local_entries(tmp_path, world):  # noqa: F811
    path = world.data_dir / "workflow.sqlite3"
    _make_old(path)
    assert "catalog_proposals" not in _table_names(path)
    assert _ledger_steps(path) == 0
    out = tmp_path / "out"
    export_dataset(world.data_dir, world.snapshot_id, out, *ARGS)
    props = _props(out)
    assert props["local_variable_ids"] == "[]"
    assert props["current_catalog_digest"] == CURRENT_CATALOG.digest
    rows = read_rows((out / "variables.csv").read_bytes())
    assert {r["local"] for r in rows} == {"false"}
    assert "catalog_proposals" not in _table_names(path)
    assert _ledger_steps(path) == 0
