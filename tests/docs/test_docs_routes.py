"""The route tables of the API reference list every route the bridge app and the workbench serve,
in both languages, with the counts the pages state."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import APIRouter
from starlette.routing import Mount
from wiki_pages import LANGUAGES, code_spans, stated_numbers, table_rows, wiki_section

from growbridge.api import create_app
from growbridge.config import Settings
from growbridge.workbench.api import create_workbench
from growbridge.workbench.autonomy import autonomy_view
from growbridge.workflow.autonomy import ProjectAutonomy, build_autonomy

# The workbench test bench builds every optional service the runtime passes.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workbench"))
from workbench_support import Bench, default_compute  # noqa: E402

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
MOUNT_WORDS = {"mount", "挂载"}
Route = tuple[str, str]  # (method or "mount", path)


def served(routes) -> set[Route]:
    """Every (method, path) in ``routes``, through included routers; a static mount is
    ``("mount", path)``."""
    found: set[Route] = set()
    for route in routes:
        if isinstance(route, Mount):
            found.add(("mount", route.path))
        elif (included := getattr(route, "original_router", None)) is not None:
            found |= served(included.routes)
        else:
            found |= {(method, route.path) for method in getattr(route, "methods", ())}
    return found


def documented(body: str) -> set[Route]:
    """Rows written as ``| `POST` | `/wb/login` |``, as ``| `GET /wb/greenhouses` |`` or, for a
    static mount, as ``| mount | `/assets` |`` (``挂载`` in Chinese)."""
    found: set[Route] = set()
    for row in table_rows(body):
        first = code_spans(row[0]) or (["mount"] if row[0] in MOUNT_WORDS else [])
        if not first:
            continue
        words = first[0].split()
        if len(words) == 2 and words[0] in METHODS:
            found.add((words[0], words[1]))
        elif words[0] in METHODS | {"mount"} and len(row) > 1 and code_spans(row[1]):
            found.add((words[0], code_spans(row[1])[0]))
    return found


def differences(on_page: set[Route], actual: set[Route]) -> dict[str, list[Route]]:
    missing = sorted(actual - on_page)
    extra = sorted(on_page - actual)
    return {k: v for k, v in (("missing from page", missing), ("not in code", extra)) if v}


@pytest.fixture(scope="module")
def workbench_routes(tmp_path_factory) -> dict[str, set[Route]]:
    """The routes with every optional service mounted, without and with ``multi_user``, and those
    that ``autonomy_enabled`` adds."""
    single = Bench(tmp_path_factory.mktemp("single"), compute_factory=default_compute)
    multi = Bench.full(tmp_path_factory.mktemp("multi"))
    try:
        routes = {"single": single.wb_routes(), "multi": multi.wb_routes()}
        without = served(plain_workbench(multi).routes)
        multi.workflow.autonomy = switch_of(multi)
        return routes | {"autonomy": served(plain_workbench(multi).routes) - without}
    finally:
        single.db.close()
        multi.db.close()


def switch_of(bench: Bench) -> ProjectAutonomy:
    """The autonomy switch as the runtime builds it with ``autonomy_enabled``."""
    settings = bench.settings.model_copy(update={"autonomy_enabled": True})
    switch = build_autonomy(settings, bench.workflow, bench.operators.active, False)
    assert switch is not None
    return switch


def plain_workbench(bench: Bench) -> APIRouter:
    """A workbench over the bench's workflow, without the optional services."""
    services = (bench.workflow, bench.control, bench.archive, bench.operators, bench.settings)
    return create_workbench(*services, {}, access=bench.access, locks=bench.locks)


def bridge_routes() -> set[Route]:
    settings = Settings(device="SIMULATED", token="t" * 32, data_dir="/nonexistent")
    return served(create_app(settings, bridge=object()).routes)


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_bridge_route_table_lists_every_bridge_route(language):
    body = wiki_section("API-Reference.md", "Bridge HTTP API")[language]

    assert differences(documented(body), bridge_routes()) == {}


@pytest.mark.parametrize(
    ("language", "pattern"),
    [
        ("en", r"There are (\d+) routes and one static mount"),
        ("zh-CN", r"共 (\d+) 个路由和一个静态挂载"),
    ],
)
def test_the_bridge_route_count_is_stated_correctly(language, pattern):
    body = wiki_section("API-Reference.md", "Bridge HTTP API")[language]
    routes = {route for route in bridge_routes() if route[0] != "mount"}

    assert stated_numbers(body, pattern) == (len(routes),)


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_workbench_route_tables_list_every_workbench_route(language, workbench_routes):
    body = wiki_section("API-Reference.md", "Workbench routes")[language]
    multi_user = wiki_section("API-Reference.md", "Multi-user routes")[language]
    single, multi = workbench_routes["single"], workbench_routes["multi"]

    assert differences(documented(body), single) == {}
    autonomy = workbench_routes["autonomy"]
    assert autonomy == {("POST", "/wb/projects/{project_id}/autonomy")}
    assert differences(documented(multi_user), (multi - single) | autonomy) == {}


@pytest.mark.parametrize(
    ("language", "pattern", "with_autonomy"),
    [
        (
            "en",
            r"There are (\d+) routes, and (\d+) more with `multi_user`",
            r"(\d+) more with `autonomy_enabled`",
        ),
        (
            "zh-CN",
            r"共 (\d+) 个路由；打开 `multi_user` 时再多 (\d+) 个",
            r"再打开 `autonomy_enabled` 时又多 (\d+) 个",
        ),
    ],
)
def test_the_workbench_route_counts_are_stated_correctly(
    language, pattern, with_autonomy, workbench_routes
):
    body = wiki_section("API-Reference.md", "Workbench routes")[language]
    single, multi = workbench_routes["single"], workbench_routes["multi"]

    assert stated_numbers(body, pattern) == (len(single), len(multi - single))
    assert stated_numbers(body, with_autonomy) == (len(workbench_routes["autonomy"]),)


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_autonomy_field_of_a_project_read_is_documented(language, tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    try:
        bench.user("alice")
        alice = bench.actor("alice")
        project_id = bench.workflow.create_project("light series", alice)
        fields = set(autonomy_view(switch_of(bench), project_id, alice))
    finally:
        bench.db.close()
    rows = table_rows(wiki_section("API-Reference.md", "Workbench routes")[language])
    project = [row for row in rows if row[:2] == ["`GET`", "`/wb/projects/{project_id}`"]]
    switches = table_rows(wiki_section("API-Reference.md", "Multi-user routes")[language])
    route = [row for row in switches if "/wb/projects/{project_id}/autonomy" in row[0]]

    assert any("autonomy" in code_spans(row[-1]) for row in project)
    assert len(route) == 1
    assert fields <= set(code_spans(route[0][3]))
