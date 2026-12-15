import json

import pytest

from growbridge.guide.crops import CROPS
from growbridge.guide.draft_prompt import SYSTEM_PROMPT, draft_message
from growbridge.guide.draft_tool import TOOL_NAME
from growbridge.vocab import load_catalog, packaged_text

OLD_MANUAL = """
[[variable]]
id = "old_leaf_count"
kind = "manual"
label_en = "Old leaf count"
label_zh = "旧叶片数"
quantity = "count"
unit = "1"
method = "counted by hand"
min = 0
deprecated = true
replaced_by = "canopy_area_growth"
"""


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(packaged_text())


def message(catalog, **kw):
    args = {
        "question": "Q?",
        "hypothesis": "",
        "lang": "zh",
        "catalog": catalog,
        "crops": CROPS,
        "kept": {},
    }
    return draft_message(**{**args, **kw})


def test_message_carries_the_catalog_and_crops_without_taxon_ids(catalog):
    text = message(catalog)
    body = json.loads(text)
    assert set(body) == {
        "question", "hypothesis", "lang", "factors", "measures", "crops",
        "methods", "layouts", "defaults", "limits", "kept",
    }  # fmt: skip
    assert [f["id"] for f in body["factors"]] == ["light"]
    assert "canopy_area_growth" in [m["id"] for m in body["measures"]]
    assert "NCBITaxon" not in text
    assert {"label_en", "label_zh", "scientific_name"} == set(body["crops"][0])
    assert set(body["limits"]) == {"blocks", "rounds", "units", "treatments", "stages"}


def test_deprecated_variables_are_not_offered():
    catalog = load_catalog(packaged_text() + OLD_MANUAL)
    body = json.loads(message(catalog))
    assert "old_leaf_count" not in [m["id"] for m in body["measures"]]


def test_kept_answers_are_passed_on(catalog):
    kept = {"treatments": {"control_treatment_id": "low", "treatments": []}}
    assert json.loads(message(catalog, kept=kept))["kept"]["treatments"] == kept["treatments"]


def test_the_message_is_stable(catalog):
    assert message(catalog) == message(catalog)


def test_prompt_asks_for_a_gap_rather_than_a_wrong_entry():
    assert "gap" in SYSTEM_PROMPT
    assert TOOL_NAME in SYSTEM_PROMPT
    # the spec's own example of an entry that means something different
    assert "never use `light` for the concentration of a nutrient solution" in SYSTEM_PROMPT
    # the gap is shown to the researcher, so it is written in the page's language
    assert "each gap's `wanted` and `sd_basis` in the language named by `lang`" in SYSTEM_PROMPT


def test_prompt_asks_for_drafted_entries_by_gap_kind():
    assert "also draft each missing manual variable under the gap's `entries`" in SYSTEM_PROMPT
    assert "Never draft a treatment factor there." in SYSTEM_PROMPT
    assert "also draft each missing treatment factor under the gap's `entries`" in SYSTEM_PROMPT
    assert "`applies_channel` and `applies_measure`" in SYSTEM_PROMPT
    assert "`daily_hours`, quantity `duration`, unit `h/d`, range 0 to 24" in SYSTEM_PROMPT


def test_prompt_says_when_tents_side_by_side_fit():
    # a draft once gave tents with one tent for two treatments, which the sheet refuses
    assert "`unit_count` a multiple of the number of treatments" in SYSTEM_PROMPT
    assert "With one tent, use `series`" in SYSTEM_PROMPT


def test_prompt_asks_for_an_sd_with_its_basis_and_for_no_counts():
    assert "`sd`" in SYSTEM_PROMPT and "`sd_basis`" in SYSTEM_PROMPT
    assert "Give null when you cannot estimate it" in SYSTEM_PROMPT
    between_rounds = "how much whole rounds differ from each other, not how much plants inside"
    assert f"{between_rounds} one tent differ" in SYSTEM_PROMPT
    assert "If you only know the spread between plants, give null" in SYSTEM_PROMPT
    assert "Do not count the experiment's blocks or rounds" in SYSTEM_PROMPT
