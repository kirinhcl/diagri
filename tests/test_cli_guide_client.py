"""``serve`` builds the model client before the workbench so the guide can use it."""

from types import SimpleNamespace

import pytest

from growbridge import cli
from growbridge.config import RoleModel, Settings


class StopHere(ValueError):
    """Raised by the fake runtime so that ``serve`` ends right after the workbench call."""


SENTINEL = object()


@pytest.fixture
def served(monkeypatch, tmp_path):
    seen = {}
    runtime = SimpleNamespace(
        compute=None,
        workflow=None,
        control=None,
        archive=SimpleNamespace(root=tmp_path),
        tasks=None,
        clock=None,
        holdout=None,
    )

    def workbench(role_tokens=None, client=None):
        seen["client"] = client
        raise StopHere("stop")

    runtime.workbench = workbench
    monkeypatch.setattr("growbridge.runtime.build_runtime", lambda *a, **k: runtime)
    monkeypatch.setattr(cli, "model_client_or_none", lambda rt: SENTINEL)
    return seen


def settings(tmp_path, **changes):
    return Settings(
        device="SIMULATED", token="x" * 32, data_dir=tmp_path / "d", auto_research=True, **changes
    )


async def test_serve_builds_the_client_before_the_workbench(served, tmp_path):
    config = settings(tmp_path, roles={"planner": RoleModel()})

    with pytest.raises(SystemExit):
        await cli._serve_auto_research(config)

    assert served["client"] is SENTINEL


async def test_serve_without_roles_passes_no_client(served, tmp_path):
    with pytest.raises(SystemExit):
        await cli._serve_auto_research(settings(tmp_path))

    assert served["client"] is None
