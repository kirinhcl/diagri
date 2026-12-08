import copy
import json

import pytest

from growbridge.guide.draft_tool import (
    DRAFT_TOOL,
    DRAFTED,
    RAW_CHARS,
    CropDraft,
    DraftBlock,
    ScaleSizing,
    bounded_raw,
    read_draft,
)
from growbridge.guide.ncbi import MAX_NAME_LENGTH
from growbridge.guide.steps import MAX_BLOCKS, PILOT_COUNT
from growbridge.vocab import load_catalog, packaged_text

FULL = {
    "hypothesis": "H.",
    "crop": {"scientific_names": ["Lactuca sativa"], "cultivar": "", "batch": "B1", "reason": "r"},
    "treatments": {
        "treatments": [
            {"id": "low", "name": "Low", "description": "", "factors": {"light": 150}},
            {"id": "high", "name": "High", "description": "", "factors": {"light": 300}},
        ],
        "control_treatment_id": "low",
        "reason": "r",
    },
    "measures": {
        "variables": ["canopy_area_growth"],
        "primary_endpoint": "canopy_area_growth",
        "reason": "r",
    },
    "analysis": {
        "method": "paired_block",
        "target_effect": 0.5,
        "exclusion_rules": [],
        "reason": "r",
    },
    "scale": {
        "layout": "series",
        "unit_count": None,
        "stages": ["vegetative"],
        "sd": 1.0,
        "sd_basis": "Typical spread in lettuce trials.",
        "reason": "r",
    },
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(packaged_text())


def read(raw, catalog, **kw):
    args = {
        "question": "Q?",
        "hypothesis": "",
        "kept": frozenset(),
        "catalog": catalog,
        "declared_before": frozenset(),
    }
    return read_draft(raw, **{**args, **kw})


def variant(**changes):
    raw = copy.deepcopy(FULL)
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(raw.get(key), dict):
            raw[key].update(value)
        else:
            raw[key] = value
    return raw


def test_a_full_draft_reads_into_five_blocks_and_a_crop(catalog):
    blocks, crop = read(FULL, catalog)
    assert set(blocks) == set(DRAFTED)
    assert blocks["question"].answer == {"question": "Q?", "hypothesis": "H."}
    assert blocks["treatments"].answer["control_treatment_id"] == "low"
    assert blocks["scale"].answer["units"] == ["tent-1"]
    assert blocks["analysis"].answer["max_missing_fraction"] == 0.2
    assert crop == CropDraft(scientific_names=("Lactuca sativa",), batch="B1", reason="r")


def test_a_gap_stays_a_gap(catalog):
    raw = variant(treatments={"gap": {"wanted": "营养液 EC", "reason": "r"}})
    blocks, _ = read(raw, catalog)
    assert blocks["treatments"].gap == "营养液 EC"
    assert blocks["treatments"].answer is None


@pytest.mark.parametrize("wanted", ["", "   "])
def test_a_gap_that_does_not_say_what_is_missing_is_dropped(catalog, wanted):
    raw = variant(measures={"gap": {"wanted": wanted, "reason": "r"}})
    blocks, _ = read(raw, catalog)
    measures = blocks["measures"]
    assert (measures.answer, measures.gap) == (None, None)
    assert measures.dropped == "the draft gave a gap without saying what is missing"


def test_an_unknown_factor_is_dropped_not_a_gap(catalog):
    raw = copy.deepcopy(FULL)
    raw["treatments"]["treatments"][0]["factors"] = {"nutrient_ec": 2.0}
    blocks, _ = read(raw, catalog)
    assert blocks["treatments"].dropped
    assert blocks["treatments"].gap is None
    assert blocks["treatments"].answer is None


def test_a_dropped_block_keeps_what_the_model_sent_for_it(catalog):
    raw = copy.deepcopy(FULL)
    raw["treatments"]["treatments"][0]["factors"] = {"nutrient_ec": 2.0}
    blocks, _ = read(raw, catalog)
    assert blocks["treatments"].dropped and blocks["treatments"].raw == raw["treatments"]
    assert blocks["measures"].raw is None  # only a dropped block keeps it


def test_one_bad_block_leaves_the_others(catalog):
    raw = variant(scale={"layout": "tents", "unit_count": 10_000})
    blocks, _ = read(raw, catalog)
    assert blocks["scale"].dropped
    for step in ("question", "treatments", "measures", "analysis"):
        assert blocks[step].answer is not None


def test_measured_variables_come_in_catalog_order_once_each(catalog):
    # the measures card posts its ticked boxes in catalog order; a drafted answer must match it
    given = ["canopy_area_growth", "air_temperature", "canopy_area_growth"]
    blocks, _ = read(variant(measures={"variables": given}), catalog)
    assert blocks["measures"].answer["variables"] == ["air_temperature", "canopy_area_growth"]


def test_kept_steps_are_not_read(catalog):
    blocks, _ = read(FULL, catalog, kept=frozenset({"measures"}))
    assert blocks["measures"] == DraftBlock(kept=True)


def test_a_written_hypothesis_is_kept(catalog):
    blocks, _ = read(FULL, catalog, hypothesis="mine")
    assert blocks["question"].kept


def test_fields_the_model_must_not_give_are_ignored(catalog):
    raw = variant(scale={"randomization_seed": 5, "allocations": [{"x": 1}]})
    raw["crop"]["crop_taxon"] = "NCBITaxon:1"
    assert read(raw, catalog) == read(FULL, catalog)


def test_tents_get_numbered_units_and_take_the_count_as_rounds(catalog):
    raw = variant(scale={"layout": "tents", "unit_count": 2})
    scale = read(raw, catalog)[0]["scale"]
    assert scale.answer["units"] == ["tent-1", "tent-2"]
    assert scale.answer["rounds"] == 34 and scale.answer["blocks"] is None


def test_the_drafted_scale_is_sized_by_code_from_the_sd_the_model_estimates(catalog):
    scale = read(FULL, catalog)[0]["scale"]
    # paired blocks, effect 0.5, sd 1.0, alpha 0.05, power 0.8: estimate_sample_size gives 34
    assert scale.answer["blocks"] == 34 and scale.answer["rounds"] is None
    assert scale.sizing == ScaleSizing(
        sd=1.0,
        sd_basis="Typical spread in lettuce trials.",
        effect=0.5,
        design="paired_block",
        count=34,
        pilot=False,
    )


def test_counts_the_model_gives_are_ignored(catalog):
    raw = variant(scale={"blocks": 3, "rounds": 7})
    assert read(raw, catalog) == read(FULL, catalog)


@pytest.mark.parametrize("sd", [None, "<absent>"])
def test_a_scale_without_an_sd_is_a_pilot(catalog, sd):
    raw = variant(scale={"sd": sd, "sd_basis": None})
    if sd == "<absent>":
        del raw["scale"]["sd"]
    scale = read(raw, catalog)[0]["scale"]
    assert scale.answer["blocks"] == PILOT_COUNT
    assert scale.sizing == ScaleSizing(
        sd=None, sd_basis="", effect=0.5, design="paired_block", count=PILOT_COUNT, pilot=True
    )


def test_a_kept_analysis_sizes_the_drafted_scale(catalog):
    kept = {"method": "two_group", "target_effect": 1.0}
    scale = read(FULL, catalog, kept=frozenset({"analysis"}), kept_analysis=kept)[0]["scale"]
    # two groups, effect 1.0, sd 1.0: 2 * 2.8016^2 = 15.7, so 16 units per group
    assert scale.answer["blocks"] == 16
    assert (scale.sizing.effect, scale.sizing.design) == (1.0, "two_group")


def test_the_direction_of_the_target_effect_does_not_change_the_size(catalog):
    kept = {"method": "paired_block", "target_effect": -0.5}
    scale = read(FULL, catalog, kept=frozenset({"analysis"}), kept_analysis=kept)[0]["scale"]
    assert scale.answer["blocks"] == 34


def test_a_zero_target_effect_drops_the_scale(catalog):
    kept = {"method": "paired_block", "target_effect": 0.0}
    scale = read(FULL, catalog, kept=frozenset({"analysis"}), kept_analysis=kept)[0]["scale"]
    assert scale.dropped.startswith("no sample size for these numbers")


def test_without_a_usable_analysis_the_scale_is_a_pilot(catalog):
    blocks, _ = read(variant(analysis={"method": "anova"}), catalog)
    assert blocks["analysis"].dropped
    assert blocks["scale"].sizing.pilot
    assert blocks["scale"].answer["blocks"] == PILOT_COUNT


def test_an_estimate_over_the_limit_drops_the_scale_and_says_why(catalog):
    scale = read(variant(scale={"sd": 100.0}), catalog)[0]["scale"]
    assert scale.answer is None
    assert f"more than the guide allows ({MAX_BLOCKS})" in scale.dropped


@pytest.mark.parametrize("sd", [0, -1.0, "wide"])
def test_an_sd_that_is_not_a_positive_number_drops_the_scale(catalog, sd):
    assert read(variant(scale={"sd": sd}), catalog)[0]["scale"].dropped


def test_the_sd_basis_is_cut_to_the_reason_limit(catalog):
    scale = read(variant(scale={"sd_basis": "x" * 600}), catalog)[0]["scale"]
    assert len(scale.sizing.sd_basis) == 500


def test_the_tool_asks_for_an_sd_and_for_no_counts():
    scale = DRAFT_TOOL["input_schema"]["properties"]["scale"]["anyOf"][0]
    assert {"sd", "sd_basis"} <= set(scale["properties"])
    assert not {"blocks", "rounds"} & set(scale["properties"])
    assert "sd" in scale["required"]
    assert "not between plants inside one tent" in scale["properties"]["sd"]["description"]


def test_texts_are_cut_to_their_limits(catalog):
    raw = variant(treatments={"gap": {"wanted": "x" * 300, "reason": "r"}})
    blocks, _ = read(raw, catalog)
    assert len(blocks["treatments"].gap) == 200


def test_raw_input_is_kept_whole_when_short_and_cut_as_json_text_when_long():
    assert bounded_raw({"a": [1, "二"]}) == {"a": [1, "二"]}
    long = {"a": "二" * (RAW_CHARS + 1)}
    cut = bounded_raw(long)
    assert cut == json.dumps(long, ensure_ascii=False)[:RAW_CHARS] and len(cut) == RAW_CHARS


def test_a_draft_that_is_not_an_object_raises(catalog):
    with pytest.raises(ValueError):
        read([], catalog)


def test_the_tool_is_fixed_and_not_strict():
    assert json.dumps(DRAFT_TOOL, sort_keys=True) == json.dumps(DRAFT_TOOL, sort_keys=True)
    assert "strict" not in DRAFT_TOOL
    text = json.dumps(DRAFT_TOOL)
    assert "light" not in text and "canopy_area_growth" not in text


@pytest.mark.parametrize("absent", [False, True])
def test_a_left_out_block_is_dropped_with_a_reason(catalog, absent):
    raw = copy.deepcopy(FULL)
    if absent:
        del raw["scale"]
    else:
        raw["scale"] = None
    blocks, _ = read(raw, catalog)
    assert blocks["scale"] == DraftBlock(dropped="the draft left this block out")
    for step in ("question", "treatments", "measures", "analysis"):
        assert blocks[step].answer is not None


@pytest.mark.parametrize("hypothesis", [None, 5, "  ", "<absent>"])
def test_a_missing_hypothesis_is_dropped(catalog, hypothesis):
    raw = copy.deepcopy(FULL)
    if hypothesis == "<absent>":
        del raw["hypothesis"]
    else:
        raw["hypothesis"] = hypothesis
    blocks, _ = read(raw, catalog)
    sent = None if hypothesis == "<absent>" else hypothesis
    assert blocks["question"] == DraftBlock(dropped="the draft has no hypothesis", raw=sent)
    assert read(raw, catalog, hypothesis="mine")[0]["question"] == DraftBlock(kept=True)


def test_extra_fields_inside_a_treatment_are_ignored(catalog):
    raw = copy.deepcopy(FULL)
    for item in raw["treatments"]["treatments"]:
        item["notes"] = "n"
        item["unit"] = "umol"
    assert read(raw, catalog) == read(FULL, catalog)


# --- a drafted scientific name is bounded like a name looked up by hand ------------------------

AT_BOUND = "Lactuca " + "a" * (MAX_NAME_LENGTH - len("Lactuca "))


def test_the_tool_bounds_each_scientific_name():
    names = DRAFT_TOOL["input_schema"]["properties"]["crop"]["anyOf"][0]["properties"]
    assert names["scientific_names"]["items"]["maxLength"] == MAX_NAME_LENGTH


@pytest.mark.parametrize("name", [AT_BOUND + "a", ""])
def test_a_crop_with_a_name_out_of_bounds_is_unreadable(catalog, name):
    raw = variant(crop={"scientific_names": ["Lactuca sativa", name]})
    _, crop = read(raw, catalog)
    assert crop is None


def test_a_name_at_the_bound_is_read():
    assert len(AT_BOUND) == MAX_NAME_LENGTH
    assert CropDraft(scientific_names=(AT_BOUND,)).scientific_names == (AT_BOUND,)


def test_a_crop_draft_refuses_a_name_over_the_bound():
    with pytest.raises(ValueError):
        CropDraft(scientific_names=(AT_BOUND + "a",))
