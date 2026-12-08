from growbridge.vocab import Variable, merged_catalog, packaged_catalog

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


def test_no_local_entries_returns_the_same_catalog():
    base = packaged_catalog()
    merged = merged_catalog(base, ())
    assert merged.catalog is base and merged.conflicts == () and merged.released == frozenset()


def test_a_released_entry_is_skipped_and_the_catalog_is_unchanged():
    base = packaged_catalog()
    merged = merged_catalog(base, (base.get("canopy_area_growth"),))
    assert merged.catalog is base and merged.released == {"canopy_area_growth"}


def test_a_local_entry_joins_with_its_own_digest():
    base = packaged_catalog()
    merged = merged_catalog(base, (SPAD,)).catalog
    assert merged.get("leaf_spad") == SPAD and merged.local_ids == {"leaf_spad"}
    assert merged.version == base.version and merged.digest != base.digest
    assert merged.digest == merged_catalog(base, (SPAD,)).catalog.digest  # deterministic


def test_same_id_other_definition_keeps_the_local_entry():
    base = packaged_catalog()
    other = base.get("canopy_area_growth").model_copy(update={"method": "by hand"})
    result = merged_catalog(base, (other,))
    assert result.catalog.get("canopy_area_growth").method == "by hand"
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [("canopy_area_growth", "id")]


def test_a_local_id_equal_to_a_packaged_alias_drops_that_alias():
    base = packaged_catalog()
    temp = SPAD.model_copy(update={"id": "temp"})
    result = merged_catalog(base, (temp,))
    assert result.catalog.resolve("temp").id == "temp"
    assert "temp" not in result.catalog.get("air_temperature").aliases
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [("temp", "alias")]


def test_an_entry_that_breaks_a_catalog_rule_is_left_out():
    bad = SPAD.model_copy(update={"id": "leaf_x", "quantity": "colour"})
    result = merged_catalog(packaged_catalog(), (SPAD, bad))
    assert result.catalog.get("leaf_x") is None and result.catalog.get("leaf_spad") == SPAD
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [("leaf_x", "invalid")]


def test_snapshot_record_names_local_entries_only_when_used():
    merged = merged_catalog(packaged_catalog(), (SPAD,)).catalog
    assert merged.snapshot_record(["leaf_spad", "temp"])["local"] == ["leaf_spad"]
    assert "local" not in merged.snapshot_record(["temp"])
    assert "local" not in packaged_catalog().snapshot_record(["temp"])


def test_a_repeated_packaged_id_ends_as_an_invalid_conflict_instead_of_a_crash():
    base = packaged_catalog()
    first = base.get("canopy_area_growth").model_copy(update={"method": "by hand"})
    second = first.model_copy(update={"method": "by eye"})
    result = merged_catalog(base, (first, second))
    assert result.catalog.get("canopy_area_growth").method == "by hand"
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [
        ("canopy_area_growth", "id"),
        ("canopy_area_growth", "invalid"),
    ]


def test_a_repeated_new_id_ends_as_an_invalid_conflict():
    second = SPAD.model_copy(update={"method": "SPAD-502, five readings"})
    result = merged_catalog(packaged_catalog(), (SPAD, second))
    assert result.catalog.get("leaf_spad") == SPAD
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [("leaf_spad", "invalid")]
