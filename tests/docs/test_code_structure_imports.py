"""The code-structure page names every package and top-level module, and lists every import that
departs from the dependency rule.

The page's package and module tables are compared with the folders and files under
``src/growbridge``. The dependency table is read per package: a row's "Where" cell names the
package it is about, and every code span in its "What it imports" cell that is a package path
(``planning/``, ``archive/store.py``) or a top-level module (``service.py``) names a target. The
targets a package's rows name must be exactly the packages and top-level modules that package
imports, found with ``ast``, other than its own modules, the two contract modules and the shared
infrastructure. Both languages are checked. Nothing is imported or run.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from wiki_pages import LANGUAGES, ROOT, code_spans, table_rows, wiki_section

SOURCE = ROOT / "src" / "growbridge"
PAGE = "Code-Structure-and-Extension-Points.md"
BRIDGE = "The bridge: top-level modules"
PACKAGES = "The rest of DiAGRI: one package per service"
RULE = "The dependency rule"

# The rule allows these everywhere: the package itself, the contracts and the shared
# infrastructure that the page names.
ALLOWED = {
    "growbridge",
    "growbridge.ports",
    "growbridge.archive.models",
    "growbridge.archive.clock",
    "growbridge.archive.db",
    "growbridge.archive.ids",
    "growbridge.workflow.states",
    "growbridge.config",
    "growbridge.outlets",
    "growbridge.codes",
    "growbridge.denial_codes",
}
PACKAGE_DIR = re.compile(r"[a-z_]+/")
MODULE_FILE = re.compile(r"[a-z_]+\.py")


def code_packages() -> set[str]:
    return {p.name for p in SOURCE.iterdir() if (p / "__init__.py").is_file()}


def code_modules() -> set[str]:
    return {p.name for p in SOURCE.glob("*.py") if p.name != "__init__.py"}


def imported_modules(path: Path) -> set[str]:
    """The dotted ``growbridge`` modules a file imports, relative imports resolved. A name
    imported from a package counts as its module when it is one (``from growbridge.workflow
    import denials``), and as the package otherwise."""
    package = ["growbridge", *path.relative_to(SOURCE).parts[:-1]]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.split(".")[0] == "growbridge"}
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join(base + ([node.module] if node.module else []))
            if module.split(".")[0] != "growbridge":
                continue
            folder = SOURCE.joinpath(*module.split(".")[1:])
            for alias in node.names:
                child = folder / alias.name
                is_module = child.with_suffix(".py").is_file() or (child / "__init__.py").is_file()
                found.add(f"{module}.{alias.name}" if is_module else module)
    return found


def actual_departures(package: str) -> set[str]:
    """What ``package`` imports against the rule, as ``other/`` or ``module.py``."""
    targets = set()
    for path in (SOURCE / package).rglob("*.py"):
        for module in imported_modules(path) - ALLOWED:
            name = module.split(".")[1]
            if name == package:
                continue
            is_package = (SOURCE / name / "__init__.py").is_file()
            targets.add(f"{name}/" if is_package else f"{name}.py")
    return targets


def target_of(span: str, packages: set[str], modules: set[str]) -> str | None:
    """The package or top-level module a code span names, if it names one."""
    head = span.split("/")[0]
    if "/" in span and head in packages:
        return f"{head}/"
    return span if span in modules else None


def documented_departures(body: str) -> dict[str, set[str]]:
    """Per package, the packages and top-level modules the dependency table says it imports."""
    packages, modules = code_packages(), code_modules()
    rows = table_rows(body)[1:]
    assert rows, "the dependency table is missing"
    claimed: dict[str, set[str]] = {}
    for where, what, _why in rows:
        sources = {span.split("/")[0] for span in code_spans(where) if "/" in span}
        assert len(sources) == 1, f"a row must be about exactly one package: {where}"
        (source,) = sources
        assert source in packages, f"not a package: {source}"
        targets = {target_of(span, packages, modules) for span in code_spans(what)} - {None}
        assert targets, f"a row names no package or module it imports: {where}"
        claimed.setdefault(source, set()).update(targets - {f"{source}/"})
    return claimed


def first_cells(body: str) -> list[str]:
    """The code spans in the first cell of every table row in ``body``."""
    return [span for row in table_rows(body)[1:] for span in code_spans(row[0])]


@pytest.mark.parametrize("language", LANGUAGES)
def test_package_table_lists_every_package(language):
    body = wiki_section(PAGE, PACKAGES)[language]
    listed = {span.rstrip("/") for span in first_cells(body) if PACKAGE_DIR.fullmatch(span)}
    assert listed == code_packages()


@pytest.mark.parametrize("language", LANGUAGES)
def test_module_tables_list_every_top_level_module(language):
    spans = first_cells(wiki_section(PAGE, BRIDGE)[language])
    spans += first_cells(wiki_section(PAGE, PACKAGES)[language])
    listed = {span for span in spans if MODULE_FILE.fullmatch(span)}
    assert listed == code_modules()


@pytest.mark.parametrize("language", LANGUAGES)
def test_dependency_table_matches_imports(language):
    claimed = documented_departures(wiki_section(PAGE, RULE)[language])
    actual = {p: t for p in code_packages() if (t := actual_departures(p))}
    wrong = {
        package: {
            "missing from page": sorted(actual.get(package, set()) - claimed.get(package, set())),
            "not in code": sorted(claimed.get(package, set()) - actual.get(package, set())),
        }
        for package in actual.keys() | claimed.keys()
        if actual.get(package) != claimed.get(package)
    }
    assert not wrong, wrong


def test_scanner_resolves_relative_and_package_imports():
    assert "growbridge.agents.replay" in imported_modules(SOURCE / "replay_runtime.py")
    assert "growbridge.workflow.denials" in imported_modules(SOURCE / "export" / "service.py")
    assert "growbridge.vocab" in imported_modules(SOURCE / "planning" / "validate.py")
