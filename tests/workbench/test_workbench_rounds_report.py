"""Reading the published report of a round through the workbench: only from its verified file,
with the primary endpoint of its protocol."""

import json

from test_workbench_rounds import _published


def test_the_report_of_a_round_is_read_from_its_verified_file(bench, operator):
    report = {"label": "descriptive", "conclusion": "uncertain", "limitations": ["one round"]}
    round_id, _ = _published(bench, report)

    body = operator.get(f"/wb/rounds/{round_id}/report").json()

    assert body["artifact_id"] == "artifact-1" and body["label"] == "descriptive"
    assert body["report"] == report


def test_a_report_file_changed_after_publishing_is_refused(bench, operator):
    round_id, path = _published(bench, {"conclusion": "uncertain"})
    path.write_text(json.dumps({"conclusion": "supported"}), encoding="utf-8")

    response = operator.get(f"/wb/rounds/{round_id}/report")

    assert response.status_code == 409 and "digest" in response.text


def test_a_round_without_a_report_has_none_to_read(bench, operator):
    round_id = bench.seed_round()

    response = operator.get(f"/wb/rounds/{round_id}/report")

    assert response.status_code == 409 and "no published report" in response.text


def test_the_report_read_names_the_primary_endpoint(bench, operator):
    round_id, _ = _published(bench, {"label": "descriptive"})

    body = operator.get(f"/wb/rounds/{round_id}/report").json()

    assert body["primary_endpoint"] == "canopy_area_growth"


def test_a_report_whose_protocol_is_gone_has_no_primary_endpoint(bench, operator):
    round_id, _ = _published(bench, {"label": "descriptive"})
    bench.workflow.store.db.execute("DELETE FROM wf_protocols")  # test database only

    body = operator.get(f"/wb/rounds/{round_id}/report").json()

    assert body["primary_endpoint"] is None
