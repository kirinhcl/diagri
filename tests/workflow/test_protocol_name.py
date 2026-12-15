"""What a model calls a protocol: the name the workbench shows, never its id."""

from pathlib import Path

import pytest

import growbridge
from growbridge.workflow.naming import MADE_PROTOCOL_ID, PROTOCOL_NAMES, protocol_name

WORKBENCH = Path(growbridge.__file__).parent / "web" / "workbench"


@pytest.mark.parametrize(
    ("protocol_id", "en", "zh"),
    [
        ("protocol-1-aebefa", "Protocol 1", "协议 1"),  # made by the guided setup or the form
        ("protocol-3", "Protocol 3", "协议 3"),  # the simulator's
        ("protocol-12-ject-1", "Protocol 12", "协议 12"),  # a project id ending "project-1"
        ("protocol-012-ab", "Protocol 12", "协议 12"),
        ("lettuce-light", "Protocol “lettuce-light”", "协议「lettuce-light」"),  # typed by a person
        ("protocol-3-abcdefg", "Protocol “protocol-3-abcdefg”", "协议「protocol-3-abcdefg」"),
        ("protocol-1-aebefa\n", "Protocol “protocol-1-aebefa\n”", "协议「protocol-1-aebefa\n」"),
        ("", "Unnamed protocol", "未命名协议"),
        (None, "Unnamed protocol", "未命名协议"),
    ],
)
def test_a_protocol_is_named_as_the_workbench_names_it(protocol_id, en, zh):
    assert protocol_name(protocol_id, "en") == en
    assert protocol_name(protocol_id, "zh") == zh


def test_an_unknown_language_reads_as_the_default_one():
    assert protocol_name("protocol-2-aebefa", "fi") == protocol_name("protocol-2-aebefa", "zh")


def test_the_id_pattern_and_texts_are_the_workbench_ones():
    names = (WORKBENCH / "ui" / "names.js").read_text(encoding="utf-8")
    assert f"const MADE_PROTOCOL_ID = /^{MADE_PROTOCOL_ID.pattern}$/;" in names
    keys = {
        "made": "name.protocol",
        "typed": "name.protocol.typed",
        "unnamed": "name.protocol.unnamed",
    }
    for language, texts in PROTOCOL_NAMES.items():
        catalog = (WORKBENCH / "i18n" / f"{language}.js").read_text(encoding="utf-8")
        for form, key in keys.items():
            assert f'"{key}": "{texts[form]}",' in catalog
