"""The literature role on the runtime: its default limits and the services its tools get."""

import sys
from pathlib import Path
from types import SimpleNamespace

from growbridge import runtime_agents
from growbridge.config import LiteratureLimits, RoleModel, Settings
from growbridge.literature.backends import LiteratureBackends
from growbridge.literature.store import SOURCES_DIR, SourceStore
from growbridge.runtime_agents import (
    LITERATURE_MAX_CALLS,
    LITERATURE_MAX_SECONDS,
    LITERATURE_ROLE,
    literature_deadline_seconds,
    literature_role,
    make_dispatcher,
)
from growbridge.sim.clock import FakeClock


def settings(tmp_path, **fields) -> Settings:
    return Settings(device="SIMULATED", token="t" * 32, data_dir=tmp_path, **fields)


def runtime(tmp_path, **fields) -> SimpleNamespace:
    services = dict.fromkeys(
        ("workflow", "control", "archive", "tasks", "compute", "runner", "sandbox", "holdout")
    )
    return SimpleNamespace(
        settings=settings(tmp_path, **fields),
        clock=FakeClock(),
        book=None,
        budget=object(),
        **services,
    )


def built_deps(monkeypatch, rig, **kwargs):
    seen = []
    monkeypatch.setattr(runtime_agents, "build_role_tools", lambda deps: seen.append(deps) or {})
    runtime_agents.role_tools(rig, Path("work"), **kwargs)
    return seen[0]


def test_the_literature_role_defaults_to_forty_calls_in_ten_minutes(tmp_path):
    role = literature_role(settings(tmp_path))
    assert (LITERATURE_ROLE, LITERATURE_MAX_CALLS, LITERATURE_MAX_SECONDS) == (
        "literature",
        40,
        600.0,
    )
    assert (role.max_calls, role.max_seconds) == (40, 600.0)


def test_a_configured_literature_role_is_used_as_configured(tmp_path):
    role = literature_role(settings(tmp_path, roles={"literature": RoleModel(max_calls=7)}))
    assert (role.max_calls, role.max_seconds) == (7, LITERATURE_MAX_SECONDS)


def test_an_empty_literature_table_keeps_the_default_limits(tmp_path):
    role = literature_role(settings(tmp_path, roles={"literature": {}}))
    assert (role.max_calls, role.max_seconds) == (40, 600.0)


def test_a_literature_table_with_only_an_effort_keeps_the_default_limits(tmp_path):
    role = literature_role(settings(tmp_path, roles={"literature": {"effort": "high"}}))
    assert (role.effort, role.max_calls, role.max_seconds) == ("high", 40, 600.0)


def test_explicit_literature_limits_are_honoured(tmp_path):
    table = {"max_calls": 5, "max_seconds": 30.0}
    role = literature_role(settings(tmp_path, roles={"literature": table}))
    assert (role.max_calls, role.max_seconds) == (5, 30.0)


def test_the_auditor_keeps_its_default_calls_unless_configured(monkeypatch, db, tmp_path):
    monkeypatch.setattr(runtime_agents, "role_tools", lambda *_, **__: {})
    rig = runtime(tmp_path, roles={"auditor": {"effort": "low"}})
    rig.agents_db = db
    dispatcher = make_dispatcher(rig, object(), Path("unused"), tracing=False)
    assert dispatcher.roles["auditor"].max_calls == runtime_agents.AUDIT_MAX_CALLS
    assert dispatcher.roles["auditor"].effort == "low"


def test_the_dispatcher_gives_the_literature_role_its_default(monkeypatch, db, tmp_path):
    monkeypatch.setattr(runtime_agents, "role_tools", lambda *_, **__: {})
    rig = SimpleNamespace(
        settings=settings(tmp_path), tasks=None, budget=None, clock=None, agents_db=db
    )

    dispatcher = make_dispatcher(rig, object(), Path("unused"))

    assert dispatcher.roles["literature"] == literature_role(rig.settings)


def test_the_dispatcher_writes_literature_follow_ups_from_the_runtime_archive(
    monkeypatch, db, tmp_path
):
    monkeypatch.setattr(runtime_agents, "role_tools", lambda *_, **__: {})
    archive = object()
    rig = SimpleNamespace(
        settings=settings(tmp_path), tasks=None, budget=None, clock=None, agents_db=db
    )
    rig.archive = archive

    dispatcher = make_dispatcher(rig, object(), Path("unused"))

    assert dispatcher.archive is archive


def test_the_literature_tools_get_their_services_from_the_settings(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "anthropic", None)  # building reaches no SDK
    limits = LiteratureLimits(fetches_per_run=3)
    rig = runtime(tmp_path, literature_limits=limits)

    deps = built_deps(monkeypatch, rig)

    assert isinstance(deps.literature, LiteratureBackends)
    assert deps.literature.web._model == literature_role(rig.settings).model
    assert deps.sources.path("a" * 64).parent == tmp_path / SOURCES_DIR
    assert deps.budget is rig.budget and deps.literature_limits == limits


def test_with_literature_search_off_the_tools_have_no_backends(monkeypatch, tmp_path):
    deps = built_deps(monkeypatch, runtime(tmp_path, literature_search=False))
    assert deps.literature is None and deps.sources is not None


def test_a_given_source_store_is_used(monkeypatch, tmp_path):
    store = SourceStore(tmp_path / "elsewhere", writable=False)
    deps = built_deps(monkeypatch, runtime(tmp_path, literature_search=False), sources=store)
    assert deps.sources is store


def test_the_dispatcher_follows_the_literature_search_setting(monkeypatch, db, tmp_path):
    monkeypatch.setattr(runtime_agents, "role_tools", lambda *_, **__: {})
    for on in (True, False):
        rig = runtime(tmp_path, literature_search=on)
        rig.agents_db = db
        dispatcher = make_dispatcher(rig, object(), Path("unused"), tracing=False)
        assert dispatcher.literature_available is on


def test_a_literature_task_may_wait_its_run_cap_plus_fifty_minutes(tmp_path):
    assert literature_deadline_seconds(settings(tmp_path)) == 600.0 + 3000.0


def test_a_longer_cap_gives_a_longer_deadline(tmp_path):
    longest = settings(tmp_path, roles={"literature": {"max_seconds": 3600}})

    assert literature_deadline_seconds(longest) == 3600.0 + 3000.0


def test_a_literature_role_without_a_cap_gives_no_deadline(tmp_path):
    uncapped = settings(tmp_path, roles={"literature": RoleModel(max_seconds=None)})

    assert literature_deadline_seconds(uncapped) is None


def test_the_tools_get_the_deadline_allowance_while_literature_is_on(monkeypatch, tmp_path):
    assert built_deps(monkeypatch, runtime(tmp_path)).literature_deadline_seconds == 3600.0


def test_the_tools_get_no_deadline_allowance_while_literature_is_off(monkeypatch, tmp_path):
    rig = runtime(tmp_path, literature_search=False)

    assert built_deps(monkeypatch, rig).literature_deadline_seconds is None
