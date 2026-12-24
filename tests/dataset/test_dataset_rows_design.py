import pytest
from vocab_support import bare_packaged_text

from growbridge.archive.models import Allocation, Treatment
from growbridge.dataset.rows_design import (
    StagePlace,
    stage_rows,
    treatment_rows,
    unit_rows,
    variable_rows,
)
from growbridge.dataset.schema import table
from growbridge.dataset.source import ExportRefused
from growbridge.sim.fixtures import make_protocol
from growbridge.vocab import load_catalog

PLAIN = load_catalog(bare_packaged_text())
WITH_REFS = load_catalog(
    bare_packaged_text().replace("refs = []", 'refs = ["ENVO:09200001"]', 1)
    + '\n[unit_refs]\n"Cel" = "UO:0000027"\n'
)


def test_variable_defining_fields_come_from_the_record_and_refs_from_current():
    record = PLAIN.snapshot_record(["air_temperature"])
    record["variables"][0]["label_en"] = "As frozen"
    (row,) = variable_rows(["air_temperature"], record, WITH_REFS)
    assert set(row) == {c.name for c in table("variables.csv").columns}
    assert row["label_en"] == "As frozen" and row["unit_ucum"] == "Cel"
    assert row["refs"] == "ENVO:09200001" and row["unit_uo"] == "UO:0000027"
    assert row["mapped"] is True


def test_unmapped_variable():
    (row,) = variable_rows(["air_temperature"], PLAIN.snapshot_record([]), PLAIN)
    assert row["refs"] == ""
    assert row["mapped"] is False and row["unit_uo"] is None


def test_unknown_variable_is_refused():
    with pytest.raises(ExportRefused, match="nope"):
        variable_rows(["nope"], PLAIN.snapshot_record([]), PLAIN)


def test_treatment_rows_flag_the_control_and_keep_factorless_treatments():
    protocol = make_protocol(
        treatments=(
            Treatment(id="control", name="c", factors={"light": 40}),
            Treatment(id="high", name="h", factors={"light": 70, "fan": "on"}),
            Treatment(id="bare", name="b"),
        )
    )
    rows = treatment_rows(protocol)
    assert {(r["treatment_id"], r["variable_id"], r["value"]) for r in rows} == {
        ("control", "light", 40),
        ("high", "light", 70),
        ("high", "fan", "on"),
        ("bare", None, None),
    }
    bare = next(r for r in rows if r["treatment_id"] == "bare")
    assert bare["variable_id"] is None and bare["value"] is None and bare["is_control"] is False
    assert next(r for r in rows if r["treatment_id"] == "control")["is_control"] is True


def test_unit_rows_cover_every_allocation():
    protocol = make_protocol()
    rows = unit_rows(protocol)
    assert len(rows) == len(protocol.allocations) == 4
    assert rows[0] == {"round": 1, "block": 1, "unit": "tent-1", "treatment_id": "high"}


def test_unit_rows_other_protocol():
    protocol = make_protocol(
        allocations=(Allocation(round=2, block=1, unit="u", treatment_id="x"),)
    )
    assert [r["round"] for r in unit_rows(protocol)] == [2]


def stage_cells(referenced, *places):
    rows = stage_rows(referenced, places)
    assert all(set(row) == {c.name for c in table("stages.csv").columns} for row in rows)
    return [tuple(row.values()) for row in rows]


def test_stage_rows_give_the_recorded_place_and_name():
    places = [
        StagePlace("s-1", 1, "growth", False),
        StagePlace("s-2", 2, "growth", True),  # two places of the protocol with one name
        StagePlace("s-3", 3, None, False),
        StagePlace("s-4", None, None, False),
    ]
    assert stage_cells({"s-1", "s-2", "s-3", "s-4"}, *places) == [
        ("s-1", 1, "growth", False),
        ("s-2", 2, "growth", True),
        ("s-3", 3, None, False),
        ("s-4", None, None, False),
    ]


def test_a_stage_the_workflow_does_not_know_has_a_row_without_a_place():
    known = StagePlace("s-1", 1, "growth", True)
    assert stage_cells({"old", "s-1"}, known)[0] == ("old", None, None, False)


def test_no_row_says_whether_it_is_the_snapshot_stage_when_none_is_known_to_be():
    unmarked = StagePlace("s-1", 1, "growth", None)
    assert [row[3] for row in stage_cells({"old", "s-1"}, unmarked)] == [None, None]


def test_only_the_referenced_stages_and_the_snapshot_stage_are_rows():
    places = [StagePlace("s-1", 1, "a", True), StagePlace("s-2", 2, "b", False)]
    assert [row[0] for row in stage_cells((), *places)] == ["s-1"]
    assert [row[0] for row in stage_cells({"s-2"}, *places)] == ["s-1", "s-2"]


def test_an_empty_stage_id_is_not_a_row():
    assert stage_cells({None, ""}) == []
