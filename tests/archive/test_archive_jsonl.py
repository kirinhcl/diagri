"""Splitting JSON-lines text: only a newline ends a line. ``canonical_json`` keeps unicode
readable, so a text may hold characters that ``str.splitlines`` also takes for line ends."""

import json

import pytest

from growbridge.archive.ids import canonical_json, json_lines

LINE_BREAKING = ["\u2028", "\u2029", "\u0085"]


@pytest.mark.parametrize("char", LINE_BREAKING, ids=ascii)
def test_a_record_holding_a_unicode_line_separator_stays_one_line(char):
    records = [{"note": f"before{char}after"}, {"note": "next"}]
    text = "".join(canonical_json(record) + "\n" for record in records)
    assert char in text  # written as it is, not escaped

    assert [json.loads(line) for line in json_lines(text)] == records


def test_every_control_character_in_a_record_is_escaped_so_none_can_end_a_line():
    record = {"note": "".join(map(chr, range(0x20)))}

    assert json_lines(canonical_json(record) + "\n") == [canonical_json(record)]


@pytest.mark.parametrize("text", ["", "\n", "a", "a\n", "a\nb", "a\n\nb\n", "a\n\n", "\na"])
def test_blank_and_unfinished_lines_are_kept_as_splitlines_keeps_them(text):
    assert json_lines(text) == text.splitlines()
