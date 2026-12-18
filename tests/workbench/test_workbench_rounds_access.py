"""Who may call the round endpoints of the workbench: never a model token, never without a
session, writes only from the workbench page, and only through the entry that made the session."""

import pytest
from fastapi.testclient import TestClient
from test_workbench_rounds import COOKIE, GOAL, ROUTES, WRITES, detail, footprint, send, set_budget
from workbench_support import LAN_HOST, LAN_PORT, ROLE_TOKENS

from growbridge.api import create_app
from growbridge.archive.models import Budget
from growbridge.workbench.api import create_workbench


@pytest.mark.parametrize("name", ROUTES)
def test_model_token_cannot_call_any_round_endpoint(bench, name):
    bench.pending()
    before = footprint(bench)

    response = send(bench, bench.lan, name, headers=bench.model())

    assert response.status_code == 403 and detail(response)["code"] == "model_role"
    assert footprint(bench) == before


def test_identity_fields_in_a_goal_body_do_not_promote_a_model(bench):
    bench.pending()
    bench.budget.set(bench.project_id, Budget(max_calls=5, max_cost=1.0))
    body = {
        "project_id": bench.project_id,
        "goal": GOAL,
        "operator": "alice",
        "actor": {"kind": "operator", "id": "alice"},
    }

    response = bench.post(bench.lan, "/wb/goals", body, headers=bench.model("analyst"))

    assert response.status_code == 403 and detail(response)["code"] == "model_role"
    assert bench.tasks.list(bench.project_id) == ()


@pytest.mark.parametrize("name", ROUTES)
def test_round_endpoints_need_a_session(bench, name):
    bench.pending()
    before = footprint(bench)

    response = send(bench, bench.lan, name)

    assert response.status_code == 401 and detail(response)["code"] == "session"
    assert footprint(bench) == before


@pytest.mark.parametrize("name", WRITES)
def test_round_writes_need_the_workbench_origin_and_header(bench, operator, name):
    bench.pending()
    before = footprint(bench)

    no_header = send(bench, operator, name, ui=False)
    foreign = send(bench, operator, name, headers={"Origin": "http://evil.test"})

    for response in (no_header, foreign):
        assert response.status_code == 403 and detail(response)["code"] == "entry"
    assert footprint(bench) == before


@pytest.mark.parametrize("name", ROUTES)
def test_a_session_of_the_other_entry_is_refused(bench, operator, name):
    bench.pending()
    before = footprint(bench)
    bench.overlay.cookies.set(COOKIE, operator.cookies.get(COOKIE))

    response = send(bench, bench.overlay, name)

    assert response.status_code == 403 and detail(response)["code"] == "entry"
    assert footprint(bench) == before


def test_goal_and_budget_routes_are_absent_without_a_task_board_and_a_budget(bench):
    args = (bench.workflow, bench.control, bench.archive, bench.operators, bench.settings)
    app = create_app(
        bench.settings, bridge=object(), workbench=create_workbench(*args, ROLE_TOKENS)
    )
    bare = TestClient(app, base_url=f"http://{LAN_HOST}:{LAN_PORT}")
    assert bench.login(bare).status_code == 200
    project_id = bench.post(bare, "/wb/projects", {"name": "series"}).json()["project_id"]

    assert (
        bench.post(bare, "/wb/goals", {"project_id": project_id, "goal": GOAL}).status_code == 404
    )
    assert set_budget(bench, bare, project_id).status_code == 404
