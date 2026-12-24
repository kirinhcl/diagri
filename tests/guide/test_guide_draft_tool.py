import copy
import json

import pytest

from growbridge.guide.draft_tool import (
    DRAFT_TOOL,
    DRAFTED,
    MAX_DRAFTED_ENTRIES,
    RAW_CHARS,
    CropDraft,
    DraftBlock,
    ScaleSizing,
    bounded_raw,
    read_draft,
)
from growbridge.guide.ncbi import MAX_NAME_LENGTH
from growbridge.guide.steps import MAX_BLOCKS, MAX_ROUNDS, PILOT_COUNT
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


def test_a_level_that_is_not_a_number_drops_the_treatments(catalog):
    raw = copy.deepcopy(FULL)
    raw["treatments"]["treatments"][0]["factors"] = {"light": "nan"}
    blocks, _ = read(raw, catalog)
    assert "factor light" in blocks["treatments"].dropped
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


def test_one_tent_side_by_side_for_two_treatments_is_dropped(catalog):
    # a guide draft gave this on the server: tents with one tent for a 12 h vs 20 h study, which
    # only failed when the sheet was saved ("a positive multiple of the treatments")
    blocks, _ = read(variant(scale={"layout": "tents", "unit_count": 1}), catalog)
    assert blocks["scale"].answer is None
    assert "multiple of the 2 treatments" in blocks["scale"].dropped
    assert "series" in blocks["scale"].dropped
    for step in ("question", "treatments", "measures", "analysis"):
        assert blocks[step].answer is not None


def test_tents_are_checked_against_kept_treatments(catalog):
    three = copy.deepcopy(FULL["treatments"])
    top = {"id": "top", "name": "Top", "description": "", "factors": {"light": 450}}
    three["treatments"].append(top)
    del three["reason"]
    kept = {"kept": frozenset({"treatments"}), "kept_treatments": three}
    uneven = read(variant(scale={"layout": "tents", "unit_count": 2}), catalog, **kept)[0]["scale"]
    assert uneven.answer is None and "multiple of the 3 treatments" in uneven.dropped
    even = read(variant(scale={"layout": "tents", "unit_count": 3}), catalog, **kept)[0]["scale"]
    assert even.answer["units"] == ["tent-1", "tent-2", "tent-3"]


def test_tents_are_not_checked_against_dropped_treatments(catalog):
    raw = variant(scale={"layout": "tents", "unit_count": 1})
    raw["treatments"]["treatments"][0]["factors"] = {"nutrient_ec": 2.0}
    blocks, _ = read(raw, catalog)
    assert blocks["treatments"].dropped
    assert blocks["scale"].answer["units"] == ["tent-1"]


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
    # two groups, effect 1.0, sd 1.0: counted as pairs whose difference has sd 1.414
    assert scale.answer["blocks"] == 18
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


def treatments_of(count):
    rows = [
        {"id": f"t{n}", "name": f"T{n}", "description": "", "factors": {"light": 100 * n}}
        for n in range(1, count + 1)
    ]
    return {"treatments": rows, "control_treatment_id": "t1", "reason": "r"}


@pytest.mark.parametrize(("treatments", "tents"), [(2, 2), (2, 4), (3, 3), (3, 6)])
def test_rounds_do_not_depend_on_the_tents_or_treatments(catalog, treatments, tents):
    raw = variant(
        treatments=treatments_of(treatments), scale={"layout": "tents", "unit_count": tents}
    )
    scale = read(raw, catalog)[0]["scale"]
    assert scale.answer["rounds"] == 34 and len(scale.answer["units"]) == tents


@pytest.mark.parametrize(("layout", "field"), [("tents", "rounds"), ("series", "blocks")])
@pytest.mark.parametrize(
    ("method", "effect", "count"),
    [("paired_block", 1.0, 11), ("paired_block", 1.7, 7), ("two_group", 1.0, 18)],
)
def test_both_layouts_count_the_same(catalog, layout, field, method, effect, count):
    raw = variant(
        analysis={"method": method, "target_effect": effect},
        scale={"layout": layout, "unit_count": 2},
    )
    scale = read(raw, catalog)[0]["scale"]
    assert scale.answer[field] == scale.sizing.count == count
    assert scale.sizing.sd == 1.0  # the model's own value, not the one the count converts it to


def test_two_groups_over_the_limit_of_a_series_still_fit_tents(catalog):
    def drafted(layout):
        raw = variant(
            analysis={"method": "two_group", "target_effect": 0.4},
            scale={"layout": layout, "unit_count": 2},
        )
        return read(raw, catalog)[0]["scale"]

    assert drafted("tents").answer["rounds"] == 101
    assert f"101 blocks, more than the guide allows ({MAX_BLOCKS})" in drafted("series").dropped


def test_tents_have_the_limit_of_rounds(catalog):
    def drafted(layout, sd):
        raw = variant(
            analysis={"target_effect": 1.0}, scale={"layout": layout, "unit_count": 2, "sd": sd}
        )
        return read(raw, catalog)[0]["scale"]

    assert drafted("tents", 4.9).answer["rounds"] == 191
    assert f"more than the guide allows ({MAX_BLOCKS})" in drafted("series", 4.9).dropped
    over = drafted("tents", 5.1)
    assert over.answer is None
    assert f"207 rounds, more than the guide allows ({MAX_ROUNDS})" in over.dropped


@pytest.mark.parametrize("tents", [None, 3])
def test_tents_that_do_not_fit_two_treatments_are_dropped(catalog, tents):
    raw = variant(scale={"layout": "tents", "unit_count": tents})
    assert "multiple of the 2 treatments" in read(raw, catalog)[0]["scale"].dropped


def test_a_pilot_in_tents_is_two_rounds_however_many_tents(catalog):
    raw = variant(scale={"layout": "tents", "unit_count": 4, "sd": None})
    scale = read(raw, catalog)[0]["scale"]
    assert scale.answer["rounds"] == PILOT_COUNT == 2 and scale.sizing.pilot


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
    said = scale["properties"]["sd"]["description"]
    assert "never between plants inside one tent" in said
    assert "one tent of each of two treatments in the same round" in said
    assert "one tent under the same treatment" in said
    assert "never smaller because `unit_count` is larger" in said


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


def _without_channel_enum(node):
    """A copy of the schema with every ``applies_channel`` enum removed."""
    if isinstance(node, dict):
        return {
            k: (
                {kk: vv for kk, vv in v.items() if kk != "enum"}
                if k == "applies_channel" and isinstance(v, dict)
                else _without_channel_enum(v)
            )
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_without_channel_enum(v) for v in node]
    return node


def test_the_tool_is_fixed_and_not_strict():
    assert json.dumps(DRAFT_TOOL, sort_keys=True) == json.dumps(DRAFT_TOOL, sort_keys=True)
    assert "strict" not in DRAFT_TOOL
    text = json.dumps(DRAFT_TOOL)
    assert "canopy_area_growth" not in text
    # catalog ids come only from the message; "light" is the catalog's one factor id and is also
    # a Channel value, so probe a copy of the schema without the applies_channel enum
    assert "light" not in json.dumps(_without_channel_enum(DRAFT_TOOL))


def test_the_guide_offers_no_pump_channel_for_a_factor():
    # any automatic pump start is blocked on a run sheet (planning/validate.py pump_action)
    enums = []

    def walk(node):
        if isinstance(node, dict):
            if "applies_channel" in node:
                enums.append(node["applies_channel"]["enum"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(DRAFT_TOOL)

    assert enums and all(e == ["light", "exhaust", "fan"] for e in enums)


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


GOOD = {
    "id": "leaf_spad",
    "label_en": "Leaf SPAD",
    "label_zh": "叶片 SPAD",
    "quantity": "score",
    "unit": "1",
    "method": "SPAD-502, three readings",
    "min": 0,
    "max": 80,
}


def measures_gap(entries):
    return variant(measures={"gap": {"wanted": "w", "reason": "r", "entries": entries}})


def test_a_measures_gap_carries_its_checked_entries(catalog):
    raw = variant(measures={"gap": {"wanted": "叶绿素", "reason": "r", "entries": [GOOD]}})
    blocks, _ = read(raw, catalog)
    assert blocks["measures"].gap == "叶绿素" and blocks["measures"].entries[0]["id"] == "leaf_spad"
    assert blocks["measures"].entries[0]["kind"] == "manual"


def test_a_bad_entry_is_dropped_alone(catalog):
    block = read(measures_gap([GOOD, {**GOOD, "id": "Bad Id"}, {**GOOD}]), catalog)[0]["measures"]
    assert [e["id"] for e in block.entries] == ["leaf_spad"]
    assert [d["problem"] for d in block.entries_dropped] == ["id: id_format", "id: duplicate"]


PHOTOPERIOD = {
    "id": "photoperiod",
    "label_en": "Photoperiod",
    "label_zh": "光周期",
    "quantity": "duration",
    "unit": "h/d",
    "min": 0,
    "max": 24,
    "applies_channel": "light",
    "applies_measure": "daily_hours",
}


def treatments_gap(entries):
    return variant(treatments={"gap": {"wanted": "photoperiod", "reason": "r", "entries": entries}})


def test_a_treatments_gap_keeps_drafted_factor_entries(catalog):
    block = read(treatments_gap([PHOTOPERIOD]), catalog)[0]["treatments"]
    entry = block.entries[0]
    assert entry["applies_measure"] == "daily_hours" and entry["kind"] == "factor"
    assert entry["applies_channel"] == "light" and block.entries_dropped == ()


def test_a_treatments_gap_drops_a_factor_without_applies(catalog):
    bare = {k: v for k, v in PHOTOPERIOD.items() if not k.startswith("applies_")}
    block = read(treatments_gap([bare]), catalog)[0]["treatments"]
    assert block.entries == ()
    assert block.entries_dropped == ({"id": "photoperiod", "problem": "kind: factor_deferred"},)


def test_a_treatments_gap_drops_a_manual_entry(catalog):
    block = read(treatments_gap([{**GOOD, "kind": "manual"}]), catalog)[0]["treatments"]
    assert block.entries == ()
    assert block.entries_dropped == ({"id": "leaf_spad", "problem": "kind: kind_not_allowed"},)


def test_a_measures_gap_entry_never_keeps_applies_keys(catalog):
    entry = {**GOOD, "applies_channel": "light"}
    kept = read(measures_gap([entry]), catalog)[0]["measures"].entries[0]
    assert "applies_channel" not in kept and "applies_measure" not in kept


def test_the_measures_gap_schema_lists_quantities_not_catalog_ids():
    text = json.dumps(DRAFT_TOOL)
    assert '"score"' in text and "canopy_area_growth" not in text


def test_entries_beyond_the_limit_are_dropped(catalog):
    many = [{**GOOD, "id": f"v{n}"} for n in range(MAX_DRAFTED_ENTRIES + 1)]
    block = read(measures_gap(many), catalog)[0]["measures"]
    assert len(block.entries) == MAX_DRAFTED_ENTRIES
    assert [d["problem"] for d in block.entries_dropped] == ["too_many"]


def test_entries_that_are_not_a_list_leave_the_gap(catalog):
    block = read(measures_gap("leaf_spad"), catalog)[0]["measures"]
    assert block.gap == "w" and block.entries == ()
    assert block.entries_dropped == ({"id": "", "problem": "entries: not_a_list"},)


@pytest.mark.parametrize(
    ("item", "problem"),
    [
        ("leaf_spad", "entry: not_an_object"),
        ({**GOOD, "unit": 1}, "unit: wrong_type"),
        ({**GOOD, "id": 7}, "id: wrong_type"),
        ({**GOOD, "min": "0"}, "min: wrong_type"),
        ({**GOOD, "max": True}, "max: wrong_type"),
    ],
)
def test_a_wrongly_typed_entry_is_dropped_alone(catalog, item, problem):
    block = read(measures_gap([item, GOOD]), catalog)[0]["measures"]
    assert block.gap == "w" and [e["id"] for e in block.entries] == ["leaf_spad"]
    assert [d["problem"] for d in block.entries_dropped] == [problem]


def test_entries_are_kept_stripped_and_null_bounds_stay(catalog):
    entry = {**GOOD, "label_en": "  Leaf SPAD ", "min": None, "max": None}
    kept = read(measures_gap([entry]), catalog)[0]["measures"].entries[0]
    assert kept["label_en"] == "Leaf SPAD" and kept["min"] is None


@pytest.mark.parametrize(
    ("kind", "problem"),
    [
        ("factor", "kind: factor_deferred"),
        ("sensor", "kind: kind_not_allowed"),
        ("anything", "kind: kind_not_allowed"),
        (7, "kind: kind_not_allowed"),
    ],
)
def test_an_entry_drafted_as_another_kind_is_dropped_not_made_manual(catalog, kind, problem):
    block = read(measures_gap([{**GOOD, "id": "nutrient_ec", "kind": kind}, GOOD]), catalog)
    measures = block[0]["measures"]
    assert [e["id"] for e in measures.entries] == ["leaf_spad"]
    assert measures.entries_dropped == ({"id": "nutrient_ec", "problem": problem},)


@pytest.mark.parametrize("kind", ["manual", None])
def test_an_entry_drafted_as_manual_or_with_no_kind_is_kept(catalog, kind):
    entry = {**GOOD, "kind": kind} if kind else GOOD
    kept = read(measures_gap([entry]), catalog)[0]["measures"].entries
    assert [(e["id"], e["kind"]) for e in kept] == [("leaf_spad", "manual")]


def test_the_id_of_a_dropped_entry_is_cut_to_64_characters(catalog):
    long_id = "x" * 5000
    dropped = read(measures_gap([{**GOOD, "id": long_id}]), catalog)[0]["measures"].entries_dropped
    assert dropped == ({"id": "x" * 64, "problem": "id: id_format"},)
