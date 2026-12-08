import pytest
from photoperiod_support import PHOTOPERIOD, photoperiod_catalog

from growbridge.archive.ids import content_digest
from growbridge.archive.models import Channel
from growbridge.vocab import packaged_catalog
from growbridge.vocab.catalog import DEFINING_FIELDS, Applies, Variable, variable_problems

OLD_KEYS = {
    "id",
    "kind",
    "label_en",
    "label_zh",
    "quantity",
    "unit",
    "method",
    "min",
    "max",
    "aliases",
    "deprecated",
    "replaced_by",
    "refs",
}


def test_a_factor_entry_says_which_channel_applies_it_and_how():
    entry = Variable.model_validate(PHOTOPERIOD)
    assert entry.applies == Applies(channel=Channel.LIGHT, measure="daily_hours")
    assert variable_problems(entry, {"photoperiod"}) == ()


def test_an_entry_without_applies_dumps_and_digests_as_before():
    light = packaged_catalog().get("light")
    assert set(light.model_dump(mode="json")) == OLD_KEYS
    assert light.defining_digest() == content_digest(
        {name: getattr(light, name) for name in DEFINING_FIELDS}
    )


def test_applies_is_a_defining_field():
    fan = {**PHOTOPERIOD, "applies": {"channel": "fan", "measure": "daily_hours"}}
    assert (
        Variable.model_validate(PHOTOPERIOD).defining_digest()
        != Variable.model_validate(fan).defining_digest()
    )


@pytest.mark.parametrize(
    "change, code",
    [
        ({"kind": "manual", "method": "by hand"}, "applies_not_factor"),
        ({"quantity": "level"}, "applies_quantity"),
        ({"unit": "h"}, "applies_unit"),
        ({"max": 25}, "applies_range"),
        ({"min": -1}, "applies_range"),
        ({"applies": {"channel": "light", "measure": "level"}}, "applies_quantity"),
    ],
)
def test_applies_must_agree_with_the_entry(change, code):
    entry = Variable.model_validate({**PHOTOPERIOD, **change})
    assert code in [p.code for p in variable_problems(entry, {"photoperiod"})]


def test_a_catalog_reads_applies_from_an_inline_table():
    assert photoperiod_catalog().get("photoperiod").applies.measure == "daily_hours"


def test_a_local_entry_stored_before_applies_still_reads():
    stored = packaged_catalog().get("light").model_dump_json()  # as stored before this change
    entry = Variable.model_validate_json(stored)
    assert entry.applies is None and set(entry.model_dump(mode="json")) == OLD_KEYS
