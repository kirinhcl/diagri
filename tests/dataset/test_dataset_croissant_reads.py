"""The exported dataset is read back by MLCommons' own Croissant reader, not only by our tests."""

import dataclasses
import json

import mlcroissant as mlc
import rdflib
from dataset_support import build_fixture, read_rows

from growbridge.dataset.build import build_dataset
from growbridge.dataset.schema import TABLES
from growbridge.vocab.catalog import Catalog

SCHEMA_ABOUT = rdflib.URIRef("https://schema.org/about")


def _write(files, directory):
    for name, content in files.items():
        (directory / name).write_bytes(content)
    return directory / "croissant.json"


def test_mlcroissant_reads_every_record_set(archive, clock, monkeypatch, tmp_path):
    files = build_dataset(build_fixture(archive, clock, monkeypatch))
    dataset = mlc.Dataset(jsonld=_write(files, tmp_path))

    read = {rs.uuid for rs in dataset.metadata.record_sets}
    assert read == {t.file.removesuffix(".csv") for t in TABLES}
    for t in TABLES:
        records = list(dataset.records(record_set=t.file.removesuffix(".csv")))
        assert len(records) == len(read_rows(files[t.file])), t.file


def test_crop_taxon_expands_to_its_obo_iri(archive, clock, monkeypatch, tmp_path):
    inputs = build_fixture(archive, clock, monkeypatch)
    graph = rdflib.Graph().parse(_write(build_dataset(inputs), tmp_path), format="json-ld")

    number = inputs.protocol.crop_taxon.removeprefix("NCBITaxon:")
    about = rdflib.URIRef(f"http://purl.obolibrary.org/obo/NCBITaxon_{number}")
    assert (None, SCHEMA_ABOUT, about) in graph


def _with_local_ids(catalog, local_ids):
    return Catalog(
        catalog.version,
        catalog.digest,
        catalog.unit_aliases,
        catalog.variables,
        unit_refs=catalog.unit_refs,
        local_ids=frozenset(local_ids),
    )


def test_local_variable_ids_list_only_exported_local_variables(archive, clock, monkeypatch):
    inputs = build_fixture(archive, clock, monkeypatch)
    exported = {r["variable_id"] for r in read_rows(build_dataset(inputs)["variables.csv"])}
    in_table = sorted(exported)[:2]
    outside = "not_in_this_export"
    assert outside not in exported
    catalog = _with_local_ids(inputs.catalog, [*in_table, outside])
    files = build_dataset(dataclasses.replace(inputs, catalog=catalog))

    rows = read_rows(files["variables.csv"])
    assert sorted(r["variable_id"] for r in rows if r["local"] == "true") == in_table
    props = {
        p["name"]: p["value"] for p in json.loads(files["croissant.json"])["additionalProperty"]
    }
    assert props["local_variable_ids"] == json.dumps(in_table, separators=(",", ":"))
