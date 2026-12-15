import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "workbench"))

from workbench_support import SECRET, Bench  # noqa: E402


@pytest.fixture
def bench(tmp_path):
    instance = Bench(tmp_path)
    instance.operators.add("alice", SECRET)
    yield instance
    instance.db.close()
