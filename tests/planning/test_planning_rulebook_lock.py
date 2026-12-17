import json
import tomllib
from pathlib import Path

import growbridge.planning
from growbridge.planning.rulebook import packaged_rulebook

LOCK = Path(growbridge.planning.__file__).with_name("rulebook.lock.json")
PYPROJECT = Path(__file__).parents[2] / "pyproject.toml"


def test_rulebook_version_is_locked():
    lock, book = json.loads(LOCK.read_text()), packaged_rulebook()
    assert lock["versions"].get(str(book.version)) == book.digest, (
        "rulebook.toml changed: bump `version` and add "
        f'"{book.version}": "{book.digest}" to "versions" in rulebook.lock.json'
    )
    assert len(set(lock["versions"].values())) == len(lock["versions"])


def test_defining_fields_never_change():
    rules, book = json.loads(LOCK.read_text())["rules"], packaged_rulebook()
    for rule in book.rules:
        expected = rule.defining_digest()
        assert rules.get(rule.id) == expected, (
            f'{rule.id}: add "{rule.id}": "{expected}" to "rules" if it is new; '
            "an existing rule's id, layer, text_en and sources never change"
        )


def test_rules_and_sources_are_never_removed():
    lock, book = json.loads(LOCK.read_text()), packaged_rulebook()
    assert set(lock["rules"]) <= {r.id for r in book.rules}, "rules are never removed"
    assert set(lock["sources"]) <= {s.id for s in book.sources}, "sources are never removed"


def test_rulebook_is_package_data():
    config = tomllib.loads(PYPROJECT.read_text())
    assert "planning/*.toml" in config["tool"]["setuptools"]["package-data"]["growbridge"]
