"""Loading and checking the design rulebook (``rulebook.toml``).

The rulebook is append-only: a rule's defining fields never change once released, which
``rulebook.lock.json`` pins. Every rule cites at least one source.
"""

import functools
import hashlib
import re
import tomllib
from dataclasses import dataclass
from importlib import resources
from typing import Any, Literal

from pydantic import ValidationError

from growbridge.archive.ids import content_digest
from growbridge.archive.models import Model
from growbridge.codes import CODES

RULE_ID = re.compile(r"R-\d{3}")
SOURCE_ID = re.compile(r"S\d{2}")
TEXT_MAX = 400
CITATION_MAX = 500
LOCATOR_MAX = 200
MODEL_TEXT_MAX = 6000


class RulebookError(ValueError):
    pass


class Locator(Model):
    source: str
    locator: str


class Source(Model):
    id: str
    citation: str
    url: str = ""
    role: Literal["rules", "lookup"]


class Rule(Model):
    id: str
    layer: Literal["protocol", "run_sheet"]
    enforcement: Literal["code", "review", "guidance"]
    text_en: str
    text_zh: str
    sources: tuple[Locator, ...]
    checked_by: tuple[str, ...] = ()
    replaced_by: str | None = None

    def defining_digest(self) -> str:
        return content_digest(
            {
                "id": self.id,
                "layer": self.layer,
                "text_en": self.text_en,
                "sources": [s.model_dump() for s in self.sources],
            }
        )


@dataclass(frozen=True)
class Rulebook:
    version: int
    digest: str
    sources: tuple[Source, ...]
    rules: tuple[Rule, ...]

    def current(self) -> tuple[Rule, ...]:
        return tuple(r for r in self.rules if r.replaced_by is None)

    def rules_for(self, code: str) -> tuple[str, ...]:
        return tuple(r.id for r in self.current() if code in r.checked_by)


def finding_groups() -> frozenset[str]:
    return frozenset(key.split(".")[0] for key in CODES["finding"])


def _build(model: type[Model], raw: Any, label: str) -> Any:
    if not isinstance(raw, dict):
        raise RulebookError(f"{label}: must be a table")
    try:
        return model(**raw)
    except (ValidationError, TypeError) as exc:
        raise RulebookError(f"{label}: {exc}") from exc


def _check_source(source: Source) -> None:
    if not SOURCE_ID.fullmatch(source.id):
        raise RulebookError(f"source id {source.id} does not match S followed by two digits")
    if not 0 < len(source.citation) <= CITATION_MAX:
        raise RulebookError(f"{source.id}: citation must be 1 to {CITATION_MAX} characters")


def _check_text(rule: Rule) -> None:
    for name in ("text_en", "text_zh"):
        if not 0 < len(getattr(rule, name)) <= TEXT_MAX:
            raise RulebookError(f"{rule.id}: {name} must be 1 to {TEXT_MAX} characters")


def _check_citations(rule: Rule, source_ids: set[str]) -> None:
    if not rule.sources:
        raise RulebookError(f"{rule.id}: sources must name at least one source")
    for cited in rule.sources:
        if cited.source not in source_ids:
            raise RulebookError(f"{rule.id}: source {cited.source} is not defined")
        if not 0 < len(cited.locator) <= LOCATOR_MAX:
            raise RulebookError(
                f"{rule.id}: locator for {cited.source} must be 1 to {LOCATOR_MAX} characters"
            )


def _check_enforcement(rule: Rule) -> None:
    if rule.enforcement == "code" and not rule.checked_by:
        raise RulebookError(f"{rule.id}: enforcement code needs a non-empty checked_by")
    unknown = [code for code in rule.checked_by if code not in finding_groups()]
    if unknown:
        raise RulebookError(f"{rule.id}: checked_by {unknown[0]} is not a finding group")


def _check_rule(rule: Rule, source_ids: set[str]) -> None:
    if not RULE_ID.fullmatch(rule.id):
        raise RulebookError(f"rule id {rule.id} does not match R- followed by three digits")
    _check_text(rule)
    _check_citations(rule, source_ids)
    _check_enforcement(rule)


def _check_replacements(rules: tuple[Rule, ...]) -> None:
    by_id = {r.id: r for r in rules}
    for rule in rules:
        if rule.replaced_by is not None and rule.replaced_by not in by_id:
            raise RulebookError(f"{rule.id}: replaced_by names unknown rule {rule.replaced_by}")
    for rule in rules:
        seen, step = {rule.id}, rule.replaced_by
        while step is not None:
            if step in seen:
                raise RulebookError(f"{rule.id}: replaced_by forms a cycle through {step}")
            seen.add(step)
            step = by_id[step].replaced_by


def _check_unique(kind: str, ids: list[str]) -> None:
    for item in ids:
        if ids.count(item) > 1:
            raise RulebookError(f"{item}: duplicate {kind} id")


def _tables(data: dict[str, Any], key: str) -> list[Any]:
    tables = data.get(key, [])
    if not isinstance(tables, list):
        raise RulebookError(f"{key} must be an array of tables")
    return tables


def _parse(text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RulebookError(f"rulebook is not valid TOML: {exc}") from exc


def _version(data: dict[str, Any]) -> int:
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise RulebookError("rulebook version must be a positive integer")
    return version


def _check_book(sources: tuple[Source, ...], rules: tuple[Rule, ...]) -> None:
    _check_unique("source", [s.id for s in sources])
    _check_unique("rule", [r.id for r in rules])
    for source in sources:
        _check_source(source)
    source_ids = {s.id for s in sources}
    for rule in rules:
        _check_rule(rule, source_ids)
    _check_replacements(rules)
    if sum(len(r.text_en) for r in rules if r.replaced_by is None) > MODEL_TEXT_MAX:
        raise RulebookError(f"text_en of current rules exceeds {MODEL_TEXT_MAX} characters")


def load_rulebook(text: str) -> Rulebook:
    data = _parse(text)
    version = _version(data)
    sources = tuple(
        _build(Source, raw, f"source {n}") for n, raw in enumerate(_tables(data, "source"), 1)
    )
    rules = tuple(_build(Rule, raw, f"rule {n}") for n, raw in enumerate(_tables(data, "rule"), 1))
    _check_book(sources, rules)
    return Rulebook(version, hashlib.sha256(text.encode("utf-8")).hexdigest(), sources, rules)


def packaged_text() -> str:
    return resources.files("growbridge.planning").joinpath("rulebook.toml").read_text("utf-8")


@functools.cache
def packaged_rulebook() -> Rulebook:
    return load_rulebook(packaged_text())
