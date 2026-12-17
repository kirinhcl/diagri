"""Links between findings and the design rulebook: rule ids on findings, and the rulebook as
JSON for the model's context and for the console."""

from __future__ import annotations

from collections.abc import Iterable

from growbridge.planning.rulebook import Rule, Rulebook
from growbridge.ports import Finding


def with_rules(findings: Iterable[Finding], book: Rulebook) -> tuple[Finding, ...]:
    """Each finding with the ids of the current rules that ask for its check; nothing else
    about it changes."""
    return tuple(f.model_copy(update={"rules": book.rules_for(f.code)}) for f in findings)


def tagged_json(findings: Iterable[Finding], book: Rulebook) -> list[dict]:
    """The findings as JSON, each with its rule ids."""
    return [f.model_dump(mode="json") for f in with_rules(findings, book)]


def rulebook_context(book: Rulebook) -> dict:
    """The current rules, English only, as the model is shown them."""
    return {
        "version": book.version,
        "rules": [
            {"id": r.id, "layer": r.layer, "enforcement": r.enforcement, "text": r.text_en}
            for r in book.current()
        ],
    }


def _rule_json(rule: Rule) -> dict:
    return {
        "id": rule.id,
        "layer": rule.layer,
        "enforcement": rule.enforcement,
        "text_en": rule.text_en,
        "text_zh": rule.text_zh,
        "sources": [{"source": s.source, "locator": s.locator} for s in rule.sources],
        "checked_by": list(rule.checked_by),
        "replaced_by": rule.replaced_by,
    }


def rulebook_json(book: Rulebook) -> dict:
    """The whole rulebook, replaced rules included, with both texts and the sources."""
    return {
        "version": book.version,
        "sha256": book.digest,
        "sources": [
            {"id": s.id, "citation": s.citation, "url": s.url, "role": s.role} for s in book.sources
        ],
        "rules": [_rule_json(r) for r in book.rules],
    }
