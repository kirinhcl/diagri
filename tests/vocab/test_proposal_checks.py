import pytest

from growbridge.archive.models import Channel
from growbridge.vocab.catalog import Applies, CatalogError, load_catalog, packaged_catalog
from growbridge.vocab.proposal_checks import proposal_problems, proposed_entry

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

TOML_WITH_A_MANUAL_ENTRY_AND_NO_METHOD = """
version = 1

[[variable]]
id = "x_var"
kind = "manual"
label_en = "X"
label_zh = "X"
quantity = "score"
unit = "1"
"""


def codes(fields, taken=()):
    return {(p.field, p.code) for p in proposal_problems(fields, packaged_catalog(), taken)}


def test_a_good_manual_entry_has_no_problems():
    assert codes(OK) == set()
    assert proposed_entry({**OK, "label_en": "  Leaf SPAD "}).label_en == "Leaf SPAD"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"kind": "factor"}, ("kind", "factor_deferred")),
        ({"kind": "sensor"}, ("kind", "kind_not_allowed")),
        ({"id": "Leaf_SPAD"}, ("id", "id_format")),
        ({"id": "叶绿素"}, ("id", "id_format")),
        ({"id": "temp"}, ("id", "id_taken")),  # a sensor alias
        ({"id": "canopy_area_growth"}, ("id", "id_taken")),
        ({"quantity": "colour"}, ("quantity", "quantity_unknown")),
        ({"method": "  "}, ("method", "method_required")),
        ({"min": 90}, ("max", "min_above_max")),
        ({"min": "low"}, ("min", "not_a_number")),
        ({"unit": "cm 2"}, ("unit", "unit_spaces")),
        ({"unit": "C"}, ("unit", "unit_alias")),
        ({"label_zh": ""}, ("label_zh", "required")),
        ({"label_en": "x" * 81}, ("label_en", "too_long")),
        ({"method": "m" * 501}, ("method", "too_long")),
        ({"unit": "u" * 33}, ("unit", "too_long")),
    ],
)
def test_each_problem_names_its_field(change, expected):
    assert expected in codes({**OK, **change})


def test_an_id_a_confirmed_proposal_holds_is_taken():
    assert ("id", "id_taken") in codes(OK, taken={"leaf_spad"})


def test_problems_come_in_field_order():
    found = proposal_problems({**OK, "unit": "C", "id": "Bad Id"}, packaged_catalog())
    assert [p.field for p in found] == ["id", "unit"]
    assert found[0].code == "id_format"


def test_a_unit_alias_names_the_standard_unit_and_no_other_problem_names_one():
    found = proposal_problems({**OK, "unit": "C", "id": "Bad Id"}, packaged_catalog())
    unit = next(p for p in found if p.code == "unit_alias")
    assert unit.expected == packaged_catalog().unit_aliases["C"] == "Cel"
    assert unit.model_dump()["expected"] == "Cel"
    assert [p.expected for p in found if p.code != "unit_alias"] == [None]
    assert unit.message == "use Cel"


@pytest.mark.parametrize("name", ["min", "max"])
@pytest.mark.parametrize(
    "value", ["1_0", "1_000.5", "inf", "-inf", "nan", "1e999", float("inf"), float("nan")]
)
def test_a_bound_that_is_not_a_plain_finite_number_is_refused(name, value):
    found = proposal_problems({**OK, name: value}, packaged_catalog())
    assert [(p.field, p.code, p.message) for p in found] == [
        (name, "not_a_number", f"{name} must be a number")
    ]


@pytest.mark.parametrize("name", ["min", "max"])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_an_empty_bound_is_unset(name, value):
    fields = {**OK, name: value}
    assert codes(fields) == set()
    assert getattr(proposed_entry(fields), name) is None


@pytest.mark.parametrize(("value", "number"), [("1e3", 1000.0), (1e20, 1e20), (" 90.5 ", 90.5)])
def test_scientific_notation_is_a_number(value, number):
    """A large or small number is written this way when it is turned into text."""
    fields = {**OK, "max": value}
    assert codes(fields) == set()
    assert proposed_entry(fields).max == number


def test_a_key_no_proposal_has_is_ignored():
    fields = {**OK, "aliases": ["temp"], "colour": "green"}
    assert codes(fields) == set()
    assert proposed_entry(fields) == proposed_entry(OK)


@pytest.mark.parametrize("kind", [None, "", "missing"])
def test_a_proposal_without_a_kind_is_told_only_that(kind):
    fields = {k: v for k, v in OK.items() if k != "kind"}
    if kind != "missing":
        fields = {**fields, "kind": kind}
    assert codes(fields) == {("kind", "required")}


def test_load_catalog_messages_are_unchanged():
    with pytest.raises(CatalogError, match="x_var: a manual entry needs a method"):
        load_catalog(TOML_WITH_A_MANUAL_ENTRY_AND_NO_METHOD)


PHOTOPERIOD = {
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


def test_a_photoperiod_factor_with_its_channel_and_measure_is_proposable():
    assert proposal_problems(PHOTOPERIOD, packaged_catalog()) == ()
    entry = proposed_entry(PHOTOPERIOD)
    assert entry.applies == Applies(channel=Channel.LIGHT, measure="daily_hours")


def test_a_factor_without_applies_is_still_deferred_with_its_new_text():
    bare = {k: v for k, v in PHOTOPERIOD.items() if not k.startswith("applies_")}
    assert codes(bare) == {("kind", "factor_deferred")}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"applies_channel": "lamp"}, ("applies_channel", "applies_channel_unknown")),
        ({"applies_measure": "lux"}, ("applies_measure", "applies_measure_unknown")),
        ({"quantity": "level"}, ("quantity", "applies_quantity")),
        ({"kind": "manual", "method": "by hand"}, ("applies_measure", "applies_not_factor")),
    ],
)
def test_each_applies_problem_names_its_field(change, expected):
    assert expected in codes({**PHOTOPERIOD, **change})
