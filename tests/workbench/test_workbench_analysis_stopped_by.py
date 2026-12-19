"""The workbench answer to a confirmatory analysis run says which sandbox limit stopped the
script, if one did, so the operator need not read it out of the error output."""

import pytest
from test_workbench_analysis import freeze, run, snapshot_of

from growbridge.research.sandbox import SandboxResult


@pytest.fixture
def seeded(bench, operator):
    bench.pending()
    return bench


@pytest.mark.parametrize("limit", ["timeout", "memory", "cpu"])
def test_a_run_stopped_by_a_limit_names_the_limit(seeded, operator, limit):
    seeded.sandbox.result = SandboxResult(-9, "", "killed", limit == "timeout", stopped_by=limit)
    freeze(seeded, operator)

    response = run(seeded, operator, snapshot_of(seeded).id)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed" and body["stopped_by"] == limit


def test_a_run_no_limit_stopped_carries_a_null_stopped_by(seeded, operator):
    freeze(seeded, operator)

    body = run(seeded, operator, snapshot_of(seeded).id).json()

    assert body["status"] == "succeeded" and body["stopped_by"] is None
