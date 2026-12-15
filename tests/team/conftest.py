"""Shared fixtures for the team record tests (scripts/team_record.py)."""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "team_record.py"


@pytest.fixture(scope="module")
def rec():
    spec = importlib.util.spec_from_file_location("team_record", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture
def make_task(rec):
    def factory(root: Path, **fields):
        task_id = fields.pop("id", "T-0001")
        values = {
            "id": task_id,
            "title": "A task",
            "state": "ready",
            "created": "2026-12-15",
            "updated": "2026-12-15",
            "depends_on": (),
            "claims": (),
            "area": (),
            "branch": "",
            "worktree": "",
            "pr": 0,
            "decisions": (),
            "body": "## 为什么\n\n## 做完的标准\n\n## 历史\n",
            "path": root / "tasks" / f"{task_id}.md",
        }
        values.update(fields)
        return rec.Task(**values)

    return factory


CLI_SCRIPT = SCRIPT.with_name("team_record_cli.py")


GUARD_SCRIPT = SCRIPT.with_name("team_guard.py")


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("team_guard", GUARD_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture(scope="module")
def cli(rec):
    # `rec` registers the core as "team_record", so the CLI's import gets the same module.
    spec = importlib.util.spec_from_file_location("team_record_cli", CLI_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)
