"""The workbench serves the design rulebook and carries each protocol's design check."""

from fastapi.testclient import TestClient
from test_workbench_rounds import protocol_json
from workbench_support import LAN_HOST, LAN_PORT, Bench

from growbridge.archive.models import Allocation


def no_control_protocol(project_id: str) -> dict:
    protocol = protocol_json(project_id)
    protocol["allocations"] = [
        Allocation(round=n, block=1 + n // 3, unit="tent-1", treatment_id="high").model_dump(
            mode="json"
        )
        for n in (1, 2, 3, 4)
    ]
    return protocol


def project(bench, operator) -> str:
    return bench.post(operator, "/wb/projects", {"name": "lettuce"}).json()["project_id"]


def test_operator_reads_the_rulebook(bench, operator):
    body = operator.get("/wb/rulebook").json()

    assert set(body) == {"version", "sha256", "sources", "rules"}


def test_the_rulebook_needs_a_signed_in_operator(bench):
    visitor = TestClient(bench.app, base_url=f"http://{LAN_HOST}:{LAN_PORT}")

    assert visitor.get("/wb/rulebook").status_code in (401, 403)


def test_a_model_role_token_is_refused_the_rulebook(bench):
    response = bench.lan.get("/wb/rulebook", headers=bench.model("planner"))

    assert response.status_code == 403 and response.json()["detail"]["code"] == "model_role"


def test_a_model_role_token_is_refused_the_rulebook_with_several_operators(tmp_path):
    bench = Bench.full(tmp_path)
    try:
        bench.user("alice", "user")
        response = bench.lan.get("/wb/rulebook", headers=bench.model("planner"))
        assert response.status_code == 403 and response.json()["detail"]["code"] == "model_role"
    finally:
        bench.db.close()


def test_every_operator_reads_the_same_rulebook_with_several_operators(tmp_path):
    bench = Bench.full(tmp_path)
    try:
        bench.user("alice", "user")
        bench.user("bob", "user")
        alice = bench.user("alice").get("/wb/rulebook").json()
        bob = bench.user("bob").get("/wb/rulebook").json()
        assert alice == bob and set(alice) == {"version", "sha256", "sources", "rules"}
    finally:
        bench.db.close()


def test_a_hidden_project_shows_no_protocol_check(tmp_path):
    bench = Bench.full(tmp_path)
    try:
        bench.user("alice", "user")
        bench.user("bob", "user")
        alice, bob = bench.user("alice"), bench.user("bob")
        project_id = project(bench, alice)
        bench.post(alice, "/wb/protocols", {"protocol": protocol_json(project_id)})
        hidden = bob.get(f"/wb/projects/{project_id}")
        missing = bob.get("/wb/projects/project-none")
        assert hidden.status_code == missing.status_code != 200
        assert hidden.json()["detail"]["reason"] == missing.json()["detail"]["reason"]
        assert "protocol_saved" not in hidden.text
    finally:
        bench.db.close()


def test_the_save_answer_carries_the_design_check(bench, operator):
    body = {"protocol": no_control_protocol(project(bench, operator))}

    answer = bench.post(operator, "/wb/protocols", body).json()

    assert answer["check"]["event"] == "protocol_saved"
    assert "missing_control" in [f["code"] for f in answer["check"]["findings"]]


def test_resaving_answers_with_the_first_check(bench, operator):
    body = {"protocol": protocol_json(project(bench, operator))}

    first = bench.post(operator, "/wb/protocols", body).json()
    again = bench.post(operator, "/wb/protocols", body).json()

    assert first["check"]["at"] == again["check"]["at"]


def test_project_protocol_rows_carry_their_check(bench, operator):
    project_id = project(bench, operator)
    bench.post(operator, "/wb/protocols", {"protocol": protocol_json(project_id)})

    detail = operator.get(f"/wb/projects/{project_id}").json()

    assert detail["protocols"][0]["check"]["findings"] == []
