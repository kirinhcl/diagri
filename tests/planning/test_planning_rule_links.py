from rulebook_fixtures import BOOK, REPLACED

from growbridge.agents.handlers_common import findings_json
from growbridge.planning.findings import block, hint
from growbridge.planning.rule_links import (
    rulebook_context,
    rulebook_json,
    tagged_json,
    with_rules,
)


def test_tagged_json_dumps_findings_with_rule_ids():
    out = tagged_json([block("missing_control", "m", variant="undefined", control="c")], BOOK)
    assert out[0]["rules"] == ["R-001"] and out[0]["blocking"] is True


def test_with_rules_adds_ids_and_keeps_blocking():
    tagged = with_rules([block("missing_control", "m", variant="undefined", control="c")], BOOK)
    assert tagged[0].rules == ("R-001",)
    assert tagged[0].blocking is True and tagged[0].variant == "undefined"


def test_with_rules_keeps_message_and_params():
    before = block("missing_control", "m", variant="undefined", control="c")
    after = with_rules([before], BOOK)[0]
    assert (after.message, after.params) == (before.message, before.params)


def test_a_code_no_rule_names_gets_no_rules():
    assert with_rules([hint("seed_mismatch", "m", variant="differs")], BOOK)[0].rules == ()


def test_a_replaced_rule_tags_nothing():
    found = block("missing_control", "m", variant="undefined", control="c")
    assert with_rules([found], REPLACED)[0].rules == ()


def test_the_model_context_has_current_english_rules_only():
    context = rulebook_context(REPLACED)
    assert context["version"] == REPLACED.version
    assert [r["id"] for r in context["rules"]] == ["R-002", "R-003"]
    assert context["rules"][0]["text"] == REPLACED.rules[1].text_en
    assert "text_zh" not in context["rules"][0]


def test_rulebook_json_has_both_texts_sources_and_replaced_rules():
    body = rulebook_json(REPLACED)
    assert {r["id"] for r in body["rules"]} == {"R-001", "R-002", "R-003"}
    assert body["rules"][0]["text_zh"] and body["sources"][0]["citation"]
    assert body["sha256"] == REPLACED.digest
    assert body["rules"][0]["replaced_by"] == "R-003"
    assert body["rules"][1]["sources"][0] == {"source": "S04", "locator": "ch. 3"}


def test_findings_json_tags_with_the_given_rulebook():
    out = findings_json([block("missing_control", "m", variant="undefined", control="c")], BOOK)
    assert out[0]["rules"] == ["R-001"]
