import dataclasses
import json

from dataset_support import build_fixture

from growbridge.dataset.build import build_dataset, croissant_problems, dataset_tables
from growbridge.dataset.schema import TABLES


def test_tables_match_build_dataset(archive, clock, monkeypatch, tmp_path):
    inputs = build_fixture(archive, clock, monkeypatch)
    files = build_dataset(inputs)
    expected = {name: data for name, data in files.items() if name != "croissant.json"}
    (tmp_path / "out").mkdir()
    tables = dataset_tables(inputs, tmp_path / "out").tables
    assert {name: path.read_bytes() for name, path in tables.items()} == expected


def test_tables_ignore_missing_licence_and_taxon(archive, clock, monkeypatch, tmp_path):
    inputs = build_fixture(archive, clock, monkeypatch)
    bare = dataclasses.replace(
        inputs,
        licence="",
        creator="",
        protocol=inputs.protocol.model_copy(update={"crop_taxon": ""}),
    )
    assert sorted(dataset_tables(bare, tmp_path).tables) == sorted(t.file for t in TABLES)
    assert croissant_problems(bare)
    assert croissant_problems(inputs) == ()


def test_counts_carry_withheld_at_export(archive, clock, monkeypatch, tmp_path):
    inputs = build_fixture(archive, clock, monkeypatch)
    meta = json.loads(build_dataset(inputs)["croissant.json"])
    reported = {p["name"]: p["value"] for p in meta["additionalProperty"]}
    counts = dataset_tables(inputs, tmp_path).counts
    assert counts["withheld_at_export"] == int(reported["withheld_at_export"]) > 0
