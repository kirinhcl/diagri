import hashlib

import pytest
from rulebook_fixtures import BOOK, REPLACED, VALID_TEXT, replaced

from growbridge.planning.rulebook import RulebookError, load_rulebook, packaged_rulebook


def not_toml(text):
    return text + "\n[[rule\n"


def version_zero(text):
    return text.replace("version = 1", "version = 0")


def duplicate_rule(text):
    return text.replace('id = "R-002"', 'id = "R-001"')


def bad_rule_id(text):
    return text.replace('id = "R-003"', 'id = "R-1"')


def unknown_source(text):
    return text.replace('source = "S06", locator = "table 2"', 'source = "S99", locator = "x"')


def empty_locator(text):
    return text.replace('locator = "ch. 2"', 'locator = ""')


def code_without_checked_by(text):
    return text.replace('checked_by = ["missing_control"]\n', "")


def unregistered_code(text):
    return text.replace('["missing_control"]', '["no_such_code"]')


def unknown_replacement(text):
    return replaced(text, "R-001", by="R-009")


def replacement_cycle(text):
    return replaced(replaced(text, "R-001", by="R-002"), "R-002", by="R-001")


def long_text(text):
    return text.replace("Label every tray before the run.", "x" * 401)


def too_much_model_text(text):
    return text.replace("Label every tray before the run.", "x" * 400).replace(
        "Randomize the placement of units.", "y" * 400
    ) + "".join(
        f'\n[[rule]]\nid = "R-{n:03d}"\nlayer = "run_sheet"\nenforcement = "guidance"\n'
        f'text_en = "{"z" * 400}"\ntext_zh = "z"\nsources = [{{ source = "S06", locator = "t" }}]\n'
        for n in range(4, 20)
    )


def test_a_valid_rulebook_loads():
    book = load_rulebook(VALID_TEXT)
    assert book.version == 1 and [r.id for r in book.rules] == ["R-001", "R-002", "R-003"]
    assert book.digest == hashlib.sha256(VALID_TEXT.encode()).hexdigest()


def test_a_variant_code_is_matched_by_its_group():
    assert BOOK.rules_for("missing_control") == ("R-001",)


def test_a_replaced_rule_leaves_current_and_rules_for():
    assert "R-001" not in [r.id for r in REPLACED.current()]
    assert REPLACED.rules_for("missing_control") == ()


@pytest.mark.parametrize(
    ("edit", "match"),
    [
        (not_toml, "TOML"),
        (version_zero, "version"),
        (duplicate_rule, "R-001"),
        (bad_rule_id, "R-1"),
        (unknown_source, "S99"),
        (empty_locator, "locator"),
        (code_without_checked_by, "checked_by"),
        (unregistered_code, "no_such_code"),
        (unknown_replacement, "replaced_by"),
        (replacement_cycle, "cycle"),
        (long_text, "text"),
        (too_much_model_text, "6000"),
    ],
)
def test_a_broken_rulebook_is_refused(edit, match):
    with pytest.raises(RulebookError, match=match):
        load_rulebook(edit(VALID_TEXT))


def test_the_packaged_rulebook_loads():
    assert packaged_rulebook().version >= 1
