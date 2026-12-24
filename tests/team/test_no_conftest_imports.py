"""No file under tests/ imports from conftest.

Every folder's conftest.py is loaded under the same module name, so such an import gets whichever
was loaded last, and collecting two folders in one call can fail. Shared names belong in a helper
module with a unique name, such as tests/compute/compute_support.py.
"""

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[1]


def conftest_imports(source: str) -> list[int]:
    """The line numbers of the imports that name a conftest module."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or "", *(alias.name for alias in node.names)]
        else:
            continue
        if any("conftest" in name.split(".") for name in names):
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    "source",
    [
        "from conftest import x",
        "import conftest",
        "from tests.observer.conftest import x",
        "from . import conftest",
        "def f():\n    from conftest import x",
    ],
)
def test_a_conftest_import_is_found(source):
    assert conftest_imports(source)


def test_other_imports_and_mentions_are_not_found():
    assert conftest_imports("import pytest\nfrom compute_support import x  # not conftest") == []


def test_no_file_under_tests_imports_from_conftest():
    found = [
        f"{path.relative_to(TESTS)}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        for line in conftest_imports(path.read_text(encoding="utf-8"))
    ]

    assert found == [], "move the shared names to a uniquely named helper module"
