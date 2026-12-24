import pytest

from growbridge.archive.ids import canonical_json
from growbridge.archive.models import ActionRecord, ActionState, Allocation, ManualMeasurement
from growbridge.dataset.pseudonym import Pseudonymizer
from growbridge.dataset.rows_records import (
    action_rows,
    intervention_rows,
    measurement_rows,
    withheld_rows,
)
from growbridge.dataset.schema import table
from growbridge.dataset.source import ExportRefused
from growbridge.research.holdout import Holdout
from growbridge.sim.fixtures import make_protocol
from growbridge.vocab.catalog import packaged_catalog

CAT = packaged_catalog()
P = Pseudonymizer(b"k" * 32)
PROTOCOL = make_protocol()
TWO_UNIT_PROTOCOL = make_protocol(
    allocations=(
        Allocation(round=1, block=1, unit="tent-1", treatment_id="high"),
        Allocation(round=1, block=1, unit="tent-2", treatment_id="control"),
    )
)


def KEEP_ALL(_):
    return True


def m(id, **overrides):
    fields = {
        "id": id,
        "experiment_id": "exp-1",
        "batch": "batch-1",
        "plant_id": "p1",
        "layout_version": "v1",
        "measured_at": 10.0,
        "position": "tent-1",
        "method": "image",
        "metric": "canopy_area_growth",
        "value": 1.5,
        "unit": "cm2/d",
        "operator": "bob",
    }
    return ManualMeasurement(**{**fields, **overrides})


def holdout(id, batches, fields):
    return Holdout(
        holdout_id=id,
        project_id="project-1",
        batch_ids=batches,
        outcome_fields=fields,
        development_batch_ids=None,
        registered_at=1.0,
        registered_by=None,
    )


def action(id, **overrides):
    fields = {
        "request_id": id,
        "state": ActionState.CONFIRMED,
        "channel": "light",
        "planned_level": 50,
        "right_number": 1,
        "right_kind": "manual",
        "trigger": "manual",
        "created_at": 1.0,
        "operator": "alice",
    }
    return ActionRecord(**{**fields, **overrides})


def test_only_the_last_correction_is_a_row():
    rows = measurement_rows(
        [m("m1"), m("m2", corrects="m1"), m("m3", corrects="m2")], KEEP_ALL, PROTOCOL, 1, CAT, P
    )
    assert [(r["record_id"], r["corrects"]) for r in rows.rows] == [("m3", "m2")]
    assert rows.superseded == 2


def test_rows_the_filter_rejects_are_withheld():
    rows = measurement_rows([m("m1"), m("m2")], lambda x: x.id != "m2", PROTOCOL, 1, CAT, P)
    assert [r["record_id"] for r in rows.rows] == ["m1"] and rows.withheld_at_export == 1


def test_a_held_out_correction_does_not_bring_back_what_it_corrects():
    """Superseded is decided over every record before the filter: rejecting the correction must
    not leave the original it replaced as the latest version."""
    pair = [m("m1"), m("m2", corrects="m1")]
    rows = measurement_rows(pair, lambda x: x.id != "m2", PROTOCOL, 1, CAT, P)
    assert rows.rows == ()
    assert (rows.superseded, rows.withheld_at_export) == (1, 1)


def test_a_held_out_original_that_was_corrected_counts_as_superseded():
    pair = [m("m1"), m("m2", corrects="m1")]
    rows = measurement_rows(pair, lambda x: x.id != "m1", PROTOCOL, 1, CAT, P)
    assert [(r["record_id"], r["corrects"]) for r in rows.rows] == [("m2", "m1")]
    assert (rows.superseded, rows.withheld_at_export) == (1, 0)


def test_operator_is_a_pseudonym():
    (row,) = measurement_rows([m("m1", operator="alice")], KEEP_ALL, PROTOCOL, 1, CAT, P).rows
    assert row["operator"] == P("alice") and "alice" not in map(str, row.values())


def test_rows_use_the_schema_columns_and_the_unit_treatment():
    (row,) = measurement_rows([m("m1")], KEEP_ALL, PROTOCOL, 1, CAT, P).rows
    assert set(row) == {c.name for c in table("measurements.csv").columns}
    assert (row["unit"], row["treatment_id"], row["round"]) == ("tent-1", "high", 1)
    assert row["variable_id"] == "canopy_area_growth" and row["time"] == 10.0


def test_unit_alias_is_accepted():
    cat = CAT
    temp = cat.get("air_temperature")
    alias = next(a for a, u in cat.unit_aliases.items() if u == temp.unit)
    (row,) = measurement_rows(
        [m("m1", metric="air_temperature", unit=alias)], KEEP_ALL, PROTOCOL, 1, cat, P
    ).rows
    assert row["variable_id"] == "air_temperature"


def test_unit_mismatch_is_refused():
    with pytest.raises(ExportRefused, match="m1"):
        measurement_rows([m("m1", unit="mm2/d")], KEEP_ALL, PROTOCOL, 1, CAT, P)


def test_unknown_metric_is_refused():
    with pytest.raises(ExportRefused, match="m1"):
        measurement_rows([m("m1", metric="not_in_catalog")], KEEP_ALL, PROTOCOL, 1, CAT, P)


def test_unplaced_measurement_is_kept_and_counted():
    rows = measurement_rows([m("m1", position="nowhere")], KEEP_ALL, TWO_UNIT_PROTOCOL, 1, CAT, P)
    assert rows.rows[0]["unit"] is None and rows.rows[0]["treatment_id"] is None
    assert rows.unplaced == 1


def test_withheld_rows():
    rows = withheld_rows(
        [
            holdout("h1", ("b2", "b1"), ("canopy_area_growth",)),
            holdout("h2", ("b3",), ("not_in_catalog", "canopy_area_growth")),
        ],
        CAT,
    )
    assert [(r["holdout_id"], r["batch"], r["variable_id"]) for r in rows] == [
        ("h1", "b1", "canopy_area_growth"),
        ("h1", "b2", "canopy_area_growth"),
        ("h2", "b3", "*"),
    ]


def test_triggers_lose_their_notes():
    rows = action_rows(
        [action("a1", trigger="manual: Alice moved the lamp"), action("a2", trigger="weird")], P
    )
    assert [r["trigger"] for r in rows.rows] == ["manual", "other"]
    assert rows.notes_dropped == 1 and rows.other_triggers == 1
    assert set(rows.rows[0]) == {c.name for c in table("actions.csv").columns}
    assert rows.rows[0]["operator"] == P("alice") and rows.rows[0]["state"] == "confirmed"


def test_a_request_is_one_row_with_its_last_record():
    """The last record by archive order counts, also when the clock was set back in between."""
    rows = action_rows(
        [
            action("a1", state=ActionState.PENDING),
            action("a2", state=ActionState.PENDING, created_at=2.0),
            action("a1", state=ActionState.MAYBE_SENT, sent_at=100.0),
            action("a1", sent_at=100.0, confirmed_at=40.0, confirmed_level=50),
            action("a2", state=ActionState.VOID, created_at=2.0, error_code="void_restart"),
        ],
        P,
    ).rows
    assert [(r["request_id"], r["state"]) for r in rows] == [("a1", "confirmed"), ("a2", "void")]
    assert (rows[0]["sent_at"], rows[0]["confirmed_at"]) == (100.0, 40.0)
    assert rows[1]["error_code"] == "void_restart"


def test_two_actions_with_one_request_id_are_two_rows():
    """After a restore of an older ledger an id can be used again: the first watering stays."""
    watered = action("a1", ran_seconds=4.2, trigger="manual: tray 3")
    records = [
        action("a1", state=ActionState.MAYBE_SENT),
        watered,
        action("a1", state=ActionState.PENDING, created_at=60.0),
        action("a1", state=ActionState.VOID, created_at=60.0, error_code="void_restart"),
    ]
    rows = action_rows(records, P)
    assert [(r["created_at"], r["state"], r["ran_seconds"]) for r in rows.rows] == [
        (1.0, "confirmed", 4.2),
        (60.0, "void", None),
    ]
    assert rows.notes_dropped == 1

    # after a second restore the first action's record can stand behind the second one's
    again = action_rows([*records, watered.model_copy(update={"confirmed_at": 3.0})], P).rows
    assert [(r["state"], r["ran_seconds"], r["confirmed_at"]) for r in again] == [
        ("confirmed", 4.2, 3.0),
        ("void", None, None),
    ]


@pytest.mark.parametrize(
    ("used_at", "named"),
    [
        ((1.0,), 1.0),
        ((), None),  # the request it replaced is not in the snapshot
        ((1.0, 5.0), None),  # two actions used the id: which one is not recorded
        ((1.0, 60.0), None),
        ((60.0,), None),  # created later, so not the one it replaced
    ],
)
def test_a_replaced_action_is_named_with_its_time_only_when_it_is_certain(used_at, named):
    records = [action("a1", created_at=at) for at in used_at]
    records.append(action("b1", created_at=10.0, supersedes="a1"))
    found = {(r["request_id"], r["created_at"]): r for r in action_rows(records, P).rows}
    assert found["b1", 10.0]["supersedes"] == "a1"
    assert found["b1", 10.0]["supersedes_created_at"] == named
    assert all(found["a1", at]["supersedes_created_at"] is None for at in used_at)


def test_a_request_names_the_stage_of_its_last_record():
    records = [action("a1", stage_id="s-1"), action("a1", stage_id="s-2"), action("a2")]
    rows = action_rows(records, P).rows
    assert [(r["request_id"], r["stage_id"]) for r in rows] == [("a1", "s-2"), ("a2", None)]


def test_a_field_the_last_record_lacks_is_not_filled_from_an_earlier_one():
    earlier = action("a1", confirmed_at=3.0, confirmed_level=50)
    (row,) = action_rows([earlier, action("a1", state=ActionState.UNKNOWN)], P).rows
    assert row["state"] == "unknown"
    assert row["confirmed_at"] is None and row["confirmed_level"] is None


def test_trigger_counts_are_of_requests_not_records():
    states = (ActionState.PENDING, ActionState.MAYBE_SENT, ActionState.CONFIRMED)
    records = [
        action(id, state=state, trigger=trigger)
        for id, trigger in (("a1", "manual: moved the lamp"), ("a2", "weird"))
        for state in states
    ]
    rows = action_rows(records, P)
    assert (rows.notes_dropped, rows.other_triggers) == (1, 1)


def test_an_outlet_switch_names_its_outlet():
    switched = action("o1", channel="exhaust", planned_level=1, confirmed_level=1, outlet=2)
    rows = action_rows([switched, action("a1")], P).rows

    assert (rows[0]["channel"], rows[0]["outlet"], rows[0]["planned_level"]) == ("exhaust", 2, 1)
    assert rows[1]["outlet"] is None
    assert list(rows[0]).index("outlet") == list(rows[0]).index("channel") + 1
    assert [c.name for c in table("actions.csv").columns][1:3] == ["channel", "outlet"]


def test_intervention_detail_is_canonical_json():
    (row,) = intervention_rows(
        [
            {
                "id": "i1",
                "experiment_id": "e",
                "stage_id": "s",
                "kind": "takeover",
                "detail": {"b": 1, "a": 2},
                "operator": "bob",
                "at": 5.0,
            }
        ],
        P,
    )
    assert row["detail"] == canonical_json({"b": 1, "a": 2})
    assert row["operator"] == P("bob") and row["time"] == 5.0
    assert set(row) == {c.name for c in table("interventions.csv").columns}
