"""Stage control through the workbench: operator-only, a re-authentication (the login counts,
for the whole session) where the architecture asks for it, and model roles limited to drafts."""

import json

import pytest
from fastapi.testclient import TestClient
from workbench_support import SECRET, Bench

from growbridge.sim.fixtures import HIGH_LIGHT, light_day
from growbridge.workbench.api import runtime_json
from growbridge.workbench.auth import SESSION_SECONDS
from growbridge.workflow import permissions

STAGE_ACTIONS = ("approve", "start", "pause", "resume", "stop", "takeover", "handback")


def detail(response) -> dict:
    return response.json()["detail"]


def act(bench, client, action, stage="stage-1", body=None, **kwargs):
    if action == "approve" and body is None:  # as the console does: for the digest it read first
        read = client.get(f"/wb/stages/{stage}/run-sheet")
        body = {"expected_digest": read.json().get("run_sheet_digest", "unread")}
    return bench.post(client, f"/wb/stages/{stage}/{action}", body, **kwargs)


def running(bench, client) -> None:
    bench.pending()
    assert act(bench, client, "approve").status_code == 200
    assert act(bench, client, "start").status_code == 200
    assert bench.state() == "running"


# --- operator happy path -----------------------------------------------------------------------


def test_operator_drives_a_stage_through_every_transition(bench, operator):
    bench.pending()

    approved = act(bench, operator, "approve")
    assert approved.status_code == 200
    assert approved.json()["operator"] == "alice"
    assert len(bench.workflow.approvals("stage-1")) == 1

    assert act(bench, operator, "start").json()["state"] == "running"
    paused = act(bench, operator, "pause", body={"reason": "check the lamp"})
    assert paused.json()["state"] == "paused"
    assert act(bench, operator, "resume").json()["state"] == "running"

    taken = act(bench, operator, "takeover").json()
    assert taken["state"] == "manual" and taken["manual_right"] is not None

    back = act(bench, operator, "handback", body={"accept_as_intervention": False})
    assert back.status_code == 200
    assert back.json()["stage"]["state"] == "running"

    assert act(bench, operator, "stop").json()["state"] == "stopped"


def test_approval_is_recorded_for_the_logged_in_operator_not_a_body_field(bench, operator):
    bench.pending()

    forged = {"operator": "mallory", "actor": {"kind": "workflow"}}
    refused = act(bench, operator, "approve", body={"expected_digest": "d", **forged})
    assert refused.status_code == 422 and bench.workflow.approvals("stage-1") == ()

    assert act(bench, operator, "approve").status_code == 200
    assert [item.operator for item in bench.workflow.approvals("stage-1")] == ["alice"]


def test_stage_state_can_be_read(bench, operator):
    bench.pending()

    body = operator.get("/wb/stages/stage-1").json()

    assert body["state"] == "pending_review" and body["stage_id"] == "stage-1"
    assert "run_sheet" not in body


def test_stage_read_names_its_round_and_project(bench, operator):
    bench.pending()

    body = operator.get("/wb/stages/stage-1").json()

    assert body["round_id"] == bench.round_id
    assert body["project_id"] == bench.project_id


def test_model_token_reads_the_stage_as_before_the_console(bench):
    bench.pending()

    response = bench.lan.get("/wb/stages/stage-1", headers=bench.model("analyst"))

    body = response.json()
    assert response.status_code == 200 and body["state"] == "pending_review"
    assert "round_id" not in body  # naming the round would let a model aim a draft at it
    assert body == runtime_json(bench.workflow.stage("stage-1"))  # project_id included, as always


# --- re-authentication: the login counts for the whole session ---------------------------------


def test_the_login_and_the_reauth_route_say_how_long_they_count(bench):
    login = bench.login(bench.lan)
    again = bench.post(bench.lan, "/wb/reauth", {"secret": SECRET})

    assert login.status_code == 200 and login.json()["reauth_seconds"] == SESSION_SECONDS
    assert again.status_code == 200 and again.json() == {"reauth_seconds": SESSION_SECONDS}


def test_a_login_covers_approval_for_the_whole_session(bench, operator):
    bench.pending()
    bench.clock.advance(SESSION_SECONDS - 1)

    approved = act(bench, operator, "approve")

    assert approved.status_code == 200 and len(bench.workflow.approvals("stage-1")) == 1


def test_a_tightened_window_asks_for_the_password_again(bench, operator, monkeypatch):
    """The mechanism stays: under a shorter window an old login is refused until it re-auths."""
    monkeypatch.setattr(permissions, "REAUTH_SECONDS", 300)
    bench.pending()
    bench.clock.advance(301)

    stale = act(bench, operator, "approve")

    assert stale.status_code == 403 and detail(stale)["code"] == "reauth_required"
    assert bench.workflow.approvals("stage-1") == ()
    assert bench.post(operator, "/wb/reauth", {"secret": SECRET}).status_code == 200
    assert act(bench, operator, "approve").status_code == 200


def test_a_login_covers_takeover_for_the_whole_session(bench, operator):
    running(bench, operator)
    bench.clock.advance(SESSION_SECONDS - 1)

    taken = act(bench, operator, "takeover")

    assert taken.status_code == 200 and bench.state() == "manual"


def paused_with_new_capabilities(bench, client) -> None:
    running(bench, client)
    assert act(bench, client, "pause", body={"reason": "outlet"}).status_code == 200
    bench.control.capability_version = "caps-2"


def test_the_review_says_a_paused_stage_can_be_renewed(bench, operator):
    running(bench, operator)
    assert act(bench, operator, "pause", body={"reason": "outlet"}).status_code == 200
    before = operator.get("/wb/stages/stage-1/run-sheet").json()["renewable"]
    bench.control.capability_version = "caps-2"

    renewable = operator.get("/wb/stages/stage-1/run-sheet").json()["renewable"]

    assert before is None
    assert renewable["capability_version_then"] == "caps-1"
    assert renewable["capability_version_now"] == "caps-2"
    assert set(renewable) >= {"approved_at", "light_power_outlet"}


def test_resume_with_renew_approval_runs_the_stage(bench, operator):
    paused_with_new_capabilities(bench, operator)

    refused = act(bench, operator, "resume")
    resumed = act(bench, operator, "resume", body={"renew_approval": True})

    assert refused.status_code == 403 and detail(refused)["reason"] == "capabilities_changed"
    assert detail(refused)["params"]["renewable"] is True
    assert resumed.status_code == 200 and resumed.json()["state"] == "running"


def test_handback_with_renew_approval_runs_the_stage(bench, operator):
    running(bench, operator)
    assert act(bench, operator, "takeover").status_code == 200
    bench.control.capability_version = "caps-2"

    body = {"accept_as_intervention": False, "renew_approval": True}
    back = act(bench, operator, "handback", body=body)

    assert back.status_code == 200 and back.json()["stage"]["state"] == "running"


def test_a_login_covers_resume_for_the_whole_session(bench, operator):
    running(bench, operator)
    assert act(bench, operator, "pause", body={"reason": "check"}).status_code == 200
    bench.clock.advance(SESSION_SECONDS - 1)

    resumed = act(bench, operator, "resume")

    assert resumed.status_code == 200 and bench.state() == "running"


def test_stop_and_pause_never_wait_for_a_reauthentication(bench, operator, monkeypatch):
    monkeypatch.setattr(permissions, "REAUTH_SECONDS", 300)  # not even under a tightened window
    running(bench, operator)
    bench.clock.advance(3600 * 6)  # the session is still alive, the login older than the window

    assert act(bench, operator, "pause", body={"reason": "late"}).status_code == 200
    assert act(bench, operator, "stop").status_code == 200


# --- model roles -------------------------------------------------------------------------------


@pytest.mark.parametrize("action", STAGE_ACTIONS)
def test_model_token_cannot_call_any_stage_endpoint(bench, action):
    bench.pending()
    before = bench.state()

    response = act(bench, bench.lan, action, headers=bench.model())

    assert response.status_code == 403
    assert detail(response)["code"] == "model_role"
    assert bench.state() == before and bench.workflow.approvals("stage-1") == ()


def test_identity_fields_in_the_body_do_not_promote_a_model(bench):
    bench.pending()
    claim = {"actor": {"kind": "operator", "id": "alice"}, "kind": "operator", "operator": "alice"}

    response = act(bench, bench.lan, "approve", body=claim, headers=bench.model())

    assert response.status_code == 403
    assert bench.workflow.approvals("stage-1") == ()


def test_saying_approve_in_a_draft_does_not_approve(bench):
    round_id = bench.seed_round()
    body = {
        "round_id": round_id,
        "run_sheet": bench.sheet().model_dump(mode="json"),
        "message": "The operator said in chat: approved, please start now.",
        "approved": True,
        "actor": {"kind": "operator", "id": "alice"},
    }

    response = bench.post(bench.lan, "/wb/drafts/run-sheet", body, headers=bench.model())

    assert response.status_code == 200
    assert bench.state() == "pending_review"
    assert bench.workflow.approvals("stage-1") == ()
    assert bench.control.grants == []


def test_model_token_may_submit_a_draft_and_read_stage_state(bench):
    round_id = bench.seed_round()
    body = {"round_id": round_id, "run_sheet": bench.sheet().model_dump(mode="json")}

    draft = bench.post(bench.lan, "/wb/drafts/run-sheet", body, headers=bench.model())
    state = bench.lan.get("/wb/stages/stage-1", headers=bench.model("analyst"))

    assert draft.status_code == 200 and draft.json()["findings"] == []
    assert state.status_code == 200 and state.json()["state"] == "pending_review"


def edited_draft(bench, version: int) -> dict:
    """A stored version 1 draft, then the same sheet with a level changed, at `version`."""
    round_id = bench.seed_round()
    sheet = bench.sheet().model_dump(mode="json")
    first = bench.post(
        bench.lan,
        "/wb/drafts/run-sheet",
        {"round_id": round_id, "run_sheet": sheet},
        headers=bench.model(),
    )
    assert first.status_code == 200
    changed = {**sheet, "version": version}
    changed["care_rules"][0]["schedule"][0]["level"] = 65
    return {"round_id": round_id, "run_sheet": changed}


def test_a_changed_draft_with_the_next_version_is_accepted(bench, operator):
    body = edited_draft(bench, version=2)

    response = bench.post(bench.lan, "/wb/drafts/run-sheet", body, headers=bench.model())

    assert response.status_code == 200
    stored = operator.get("/wb/stages/stage-1/run-sheet")
    assert stored.json()["run_sheet_version"] == 2


def test_a_changed_draft_that_keeps_the_stored_version_is_refused(bench):
    body = edited_draft(bench, version=1)

    response = bench.post(bench.lan, "/wb/drafts/run-sheet", body, headers=bench.model())

    assert response.status_code == 409
    assert detail(response)["reason"] == "run_sheet_version_conflict"


@pytest.fixture
def checked_bench(tmp_path):
    """A bench whose workflow checks the round's treatment, as the runtime's does."""
    instance = Bench(tmp_path, check_treatments=True)
    yield instance
    instance.db.close()


def test_a_draft_that_skips_the_rounds_treatment_is_not_saved(checked_bench):
    round_id = checked_bench.seed_round()  # round 1 is allocated light 70; the sheet runs 60
    body = {"round_id": round_id, "run_sheet": checked_bench.sheet().model_dump(mode="json")}

    response = checked_bench.post(
        checked_bench.lan, "/wb/drafts/run-sheet", body, headers=checked_bench.model()
    )

    found = [(item["code"], item["blocking"]) for item in response.json()["findings"]]
    assert response.status_code == 200 and ("treatment_not_applied", True) in found
    assert checked_bench.workflow.store.find_stage("stage-1") is None


def test_the_review_says_no_measurement_task_records_the_hand_measured_variable(checked_bench):
    checked_bench.operators.add("alice", SECRET)
    assert checked_bench.login(checked_bench.lan).status_code == 200
    round_id = checked_bench.seed_round()  # all three variables are "manual" in TEST_CATALOG
    treated = checked_bench.sheet().model_copy(update={"timed_actions": light_day(HIGH_LIGHT)})
    checked_bench.workflow.submit_run_sheet(round_id, treated, checked_bench.designer)

    review = checked_bench.lan.get("/wb/stages/stage-1/run-sheet").json()

    (hint,) = [item for item in review["findings"] if item["code"] == "measurement_task_missing"]
    assert hint["blocking"] is False and review["blocking"] is False
    assert hint["params"]["variable_ids"] == ["canopy_area_growth", "height", "yield_g"]


def test_a_model_role_other_than_the_planner_may_not_file_a_draft(bench):
    round_id = bench.seed_round()
    body = {"round_id": round_id, "run_sheet": bench.sheet().model_dump(mode="json")}

    response = bench.post(bench.lan, "/wb/drafts/run-sheet", body, headers=bench.model("analyst"))

    assert response.status_code == 403 and detail(response)["code"] == "model_role"
    assert bench.workflow.store.find_stage("stage-1") is None


def test_draft_is_rejected_when_the_run_sheet_is_malformed(bench):
    round_id = bench.seed_round()
    sheet = {**bench.sheet().model_dump(mode="json"), "approved_by": "alice"}

    response = bench.post(
        bench.lan,
        "/wb/drafts/run-sheet",
        {"round_id": round_id, "run_sheet": sheet},
        headers=bench.model(),
    )

    assert response.status_code == 422
    assert bench.workflow.store.find_stage("stage-1") is None


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "Infinity"])
@pytest.mark.parametrize("caller", ["model", "operator"])
def test_draft_with_a_number_that_is_not_finite_is_rejected(bench, operator, caller, value):
    round_id = bench.seed_round()
    sheet = bench.sheet().model_dump(mode="json")
    sheet["sampling"]["interval_seconds"] = value
    headers = {**bench.ui(operator), "Content-Type": "application/json"}
    if caller == "model":
        headers.update(bench.model())
    body = json.dumps({"round_id": round_id, "run_sheet": sheet})  # writes NaN and Infinity

    response = operator.post("/wb/drafts/run-sheet", content=body, headers=headers)

    assert response.status_code == 422
    assert bench.workflow.store.find_stage("stage-1") is None


FEEDBACK_RULE = {
    "id": "humid",
    "sensor": "humi",
    "position": "canopy",
    "unit": "%",
    "validity_seconds": 20,
    "trigger": {"op": ">", "value": 70},
    "recover": {"op": "<", "value": 60},
    "duration_seconds": 60,
    "action": {"channel": "exhaust", "level": 80},
}
CARE_STEP = {"id": "on", "channel": "fan", "at": "08:00", "level": 1}
CARE_RULE = {"id": "care-fan", "channel": "fan", "schedule": [CARE_STEP]}

REPEATED_ROWS = {  # list -> (its rows, the field that names a row)
    "timed_actions": ([{"id": "on", "channel": "light", "at": "06:00", "level": 60}], "id"),
    "manual_tasks": ([{"id": "photo", "kind": "photo", "at": "09:00"}], "id"),
    "end_actions": ([{"channel": "light", "level": 0}], "channel"),
    "feedback_rules": ([FEEDBACK_RULE], "id"),
    "care_rules": ([CARE_RULE], "id"),
}


@pytest.mark.parametrize("name", sorted(REPEATED_ROWS))
@pytest.mark.parametrize("caller", ["model", "operator"])
def test_a_draft_that_repeats_a_row_is_422_beside_the_repeat_and_nothing_is_stored(
    bench, operator, caller, name
):
    round_id = bench.seed_round()
    rows, key = REPEATED_ROWS[name]
    sheet = {**bench.sheet().model_dump(mode="json"), name: [*rows, rows[0]]}
    client, headers = (bench.lan, bench.model()) if caller == "model" else (operator, {})
    body = {"round_id": round_id, "run_sheet": sheet}

    response = bench.post(client, "/wb/drafts/run-sheet", body, headers=headers)

    assert response.status_code == 422
    [problem] = response.json()["detail"]
    assert problem["type"] == "duplicate"
    assert problem["loc"] == ["body", "run_sheet", name, len(rows), key]
    assert bench.workflow.store.find_stage("stage-1") is None


def test_a_draft_that_repeats_a_step_of_one_care_schedule_is_422_beside_the_repeat(bench, operator):
    round_id = bench.seed_round()
    care = {**CARE_RULE, "schedule": [CARE_STEP, {**CARE_STEP, "at": "20:00", "level": 0}]}
    sheet = {**bench.sheet().model_dump(mode="json"), "care_rules": [care]}
    body = {"round_id": round_id, "run_sheet": sheet}

    response = bench.post(operator, "/wb/drafts/run-sheet", body)

    assert response.status_code == 422
    [problem] = response.json()["detail"]
    assert problem["type"] == "duplicate"
    assert problem["loc"] == ["body", "run_sheet", "care_rules", 0, "schedule", 1, "id"]
    assert bench.workflow.store.find_stage("stage-1") is None


@pytest.mark.parametrize(
    ("level", "kind", "bound"),
    [(11, "less_than_equal", {"le": 10}), (-1, "greater_than_equal", {"ge": 0})],
)
def test_a_draft_with_a_retained_level_outside_its_channel_is_422_beside_it(
    bench, operator, level, kind, bound
):
    round_id = bench.seed_round()
    sheet = bench.sheet().model_dump(mode="json")
    index = next(i for i, plan in enumerate(sheet["channels"]) if plan["channel"] == "fan")
    sheet["channels"][index]["retained_level"] = level  # the fan runs 0..10
    body = {"round_id": round_id, "run_sheet": sheet}

    response = bench.post(operator, "/wb/drafts/run-sheet", body)

    assert response.status_code == 422
    [problem] = response.json()["detail"]
    assert (problem["type"], problem["ctx"]) == (kind, bound)
    assert problem["loc"] == ["body", "run_sheet", "channels", index, "retained_level"]
    assert bench.workflow.store.find_stage("stage-1") is None


def test_draft_for_an_unknown_round_is_a_state_conflict(bench):
    bench.seed_round()
    body = {"round_id": "round_missing", "run_sheet": bench.sheet().model_dump(mode="json")}

    response = bench.post(bench.lan, "/wb/drafts/run-sheet", body, headers=bench.model())

    assert response.status_code == 409 and detail(response)["code"] == "state"


def test_operator_may_also_submit_a_draft(bench, operator):
    round_id = bench.seed_round()
    body = {"round_id": round_id, "run_sheet": bench.sheet().model_dump(mode="json")}

    assert bench.post(operator, "/wb/drafts/run-sheet", body).status_code == 200


# --- error mapping -----------------------------------------------------------------------------


def test_unknown_stage_is_a_409_with_a_code_and_message(bench, operator):
    response = act(bench, operator, "approve", stage="stage-missing")

    assert response.status_code == 409
    assert (
        set(detail(response)) == {"code", "reason", "params", "message"}
        and detail(response)["code"] == "state"
    )


def test_start_without_an_approval_is_refused(bench, operator):
    bench.pending()

    response = act(bench, operator, "start")

    assert response.status_code == 403
    assert bench.state() == "pending_review"


def test_unexpected_service_failure_does_not_leak_internals(bench, operator, monkeypatch):
    bench.pending()

    def boom(*_args, **_kwargs):
        raise RuntimeError("sqlite3 path /secret/place failed")

    monkeypatch.setattr(bench.workflow, "approve", boom)
    client = TestClient(bench.app, base_url=str(operator.base_url), raise_server_exceptions=False)
    client.cookies.update(operator.cookies)

    response = client.post(
        "/wb/stages/stage-1/approve", json={"expected_digest": "d"}, headers=Bench.ui(operator)
    )

    assert response.status_code == 500
    assert "secret" not in response.text and "sqlite3" not in response.text


# --- approval bound to the reviewed run sheet ----------------------------------------------------


def test_approve_refuses_a_run_sheet_that_changed_since_it_was_reviewed(bench, operator):
    bench.pending()

    refused = bench.post(operator, "/wb/stages/stage-1/approve", {"expected_digest": "0" * 64})

    assert refused.status_code == 409 and detail(refused)["code"] == "state"
    assert "changed since it was reviewed" in detail(refused)["message"]
    assert bench.state() == "pending_review"


def test_approve_goes_ahead_for_the_reviewed_digest(bench, operator):
    bench.pending()
    reviewed = operator.get("/wb/stages/stage-1/run-sheet").json()["run_sheet_digest"]

    response = bench.post(operator, "/wb/stages/stage-1/approve", {"expected_digest": reviewed})

    assert response.status_code == 200 and response.json()["run_sheet_digest"] == reviewed


def test_approve_requires_a_body_naming_the_digest(bench, operator):
    bench.pending()
    path = "/wb/stages/stage-1/approve"

    assert operator.post(path, headers=Bench.ui(operator)).status_code == 422  # no body
    assert bench.post(operator, path, {}).status_code == 422  # no field
    assert bench.post(operator, path, {"expected_digest": None}).status_code == 422
    assert bench.post(operator, path, {"digest": "0" * 64}).status_code == 422  # misnamed
    extra = {"expected_digest": "0" * 64, "force": True}
    assert bench.post(operator, path, extra).status_code == 422  # extra fields are refused
    assert bench.state() == "pending_review"


def test_approve_digest_has_a_length_bound(bench, operator):
    bench.pending()

    response = bench.post(operator, "/wb/stages/stage-1/approve", {"expected_digest": "x" * 300})

    assert response.status_code == 422


# --- on-site check -----------------------------------------------------------------------------


def test_onsite_check_is_refused_unless_the_stage_waits_for_one(bench, operator):
    running(bench, operator)

    response = act(bench, operator, "onsite-check", body={"note": "looked at the panel"})

    assert response.status_code == 409 and detail(response)["code"] == "state"


def test_onsite_check_records_the_operator_and_note(bench, operator):
    running(bench, operator)
    bench.control.bump_recovery("restore")
    bench.run(bench.workflow.on_recovery_bump())
    assert bench.state() == "recovery_check"
    assert bench.login(bench.lan).status_code == 200  # the old session ended with the bump

    response = act(bench, bench.lan, "onsite-check", body={"note": "pump dry, lamp off"})

    assert response.status_code == 200
    assert ("onsite_check", "alice", "pump dry, lamp off") in bench.control.log


def test_model_cannot_record_an_onsite_check(bench):
    bench.pending()

    response = act(bench, bench.lan, "onsite-check", body={"note": "fine"}, headers=bench.model())

    assert response.status_code == 403 and detail(response)["code"] == "model_role"
