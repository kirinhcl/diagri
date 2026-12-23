"""The deploy procedure names every file the Pi's program loads.

Section 2 of deploy.md puts the Pi in a deploy only when one of the listed files changed. A file
missing from that list would leave old code on the Pi, so the list is compared with what Python
really loads for ``python -m growbridge.remote_ble``.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src"
PACKAGE = "src/growbridge/"
DEPLOY = REPO / ".claude" / "skills" / "team-shift" / "deploy.md"

# Runs in a fresh interpreter and only imports: no session starts and no radio opens. The program
# imports transport.py inside main(), so imports written inside functions are followed as well,
# in every loaded module and on both sides of a platform check: the answer is the same on Linux
# and macOS, and at worst names a file the Pi would not reach.
LOADED = """
import ast, importlib, importlib.util, json, sys

def ours(name):
    return name == "growbridge" or name.startswith("growbridge.")

def imports(module):
    with open(module.__file__, encoding="utf-8") as file:
        tree = ast.parse(file.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names if ours(alias.name))
        elif isinstance(node, ast.ImportFrom):
            target = "." * node.level + (node.module or "")
            base = importlib.util.resolve_name(target, module.__spec__.parent)
            if not ours(base):
                continue
            yield base
            if hasattr(importlib.import_module(base), "__path__"):
                names = (f"{base}.{alias.name}" for alias in node.names)
                yield from (name for name in names if importlib.util.find_spec(name))

importlib.import_module("growbridge.remote_ble")
followed = set()
while waiting := {name for name in sys.modules if ours(name)} - followed:
    for name in waiting:
        for target in list(imports(sys.modules[name])):
            importlib.import_module(target)
    followed |= waiting
print(json.dumps(sorted(sys.modules[name].__file__ for name in followed)))
"""


def files_the_pi_loads() -> set[str]:
    done = subprocess.run(
        [sys.executable, "-c", LOADED],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return {Path(name).resolve().relative_to(REPO).as_posix() for name in json.loads(done.stdout)}


def pi_rule() -> tuple[str, set[str]]:
    """Section 2's sentence about the Pi, and the paths its git command compares."""
    text = DEPLOY.read_text(encoding="utf-8")
    section = text.partition("\n## 2. ")[2].partition("\n## 3. ")[0]
    sentence, _, rest = section.partition("```sh\n")
    commands = re.findall(r"diff --name-only <pi-previous> <sha> -- (.+)", rest)
    assert len(commands) == 1, "deploy.md section 2 has no single diff command for the Pi"
    return sentence, set(commands[0].split())


def test_the_pi_diff_command_lists_exactly_the_files_the_pi_loads():
    loaded = files_the_pi_loads()
    listed = {path for path in pi_rule()[1] if path.startswith("src/")}
    assert loaded == listed, (
        f"deploy.md section 2: missing {sorted(loaded - listed)}, "
        f"no longer loaded {sorted(listed - loaded)}"
    )


def test_the_pi_sentence_names_every_file_the_pi_loads():
    sentence, _ = pi_rule()
    names = {path.removeprefix(PACKAGE) for path in files_the_pi_loads()}
    missing = sorted(name for name in names if f"`{name}`" not in sentence)
    assert not missing, f"deploy.md section 2 does not name {missing}"


def test_the_pi_diff_command_covers_the_dependency_files():
    assert {"pyproject.toml", "constraints-tested.txt"} <= pi_rule()[1]
