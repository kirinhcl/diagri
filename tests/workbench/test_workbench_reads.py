import pytest

from growbridge.archive.models import Budget, ResearchTask, SampleRecord
from growbridge.sim.clock import FakeClock
from growbridge.sim.fixtures import make_safety
from growbridge.workbench.reads import ReadingsCache
from growbridge.workflow.states import StageState, TaskState

READS = [
    "/wb/inbox",
    "/wb/projects",
    "/wb/projects/p",
    "/wb/stages/s/readings",
    "/wb/stages/s/measurements",
    "/wb/stages/s/history",
    "/wb/safety",
    "/wb/capabilities",
]


@pytest.mark.parametrize("path", READS)
def test_reads_need_a_logged_in_operator(bench, path):
    response = bench.lan.get(path)
    assert response.status_code == 401 and response.json()["detail"]["code"] == "session"


@pytest.mark.parametrize("path", READS)
def test_reads_refuse_model_tokens(bench, path):
    response = bench.lan.get(path, headers=bench.model())
    assert response.status_code == 403 and response.json()["detail"]["code"] == "model_role"


def test_inbox_shows_a_stage_waiting_for_review(bench, operator):
    bench.pending()
    kinds = {(i["kind"], i["id"]) for i in operator.get("/wb/inbox").json()["items"]}
    assert ("stage_review", "stage-1") in kinds


def test_the_project_read_shows_used_and_total_budget(bench, operator):
    bench.seed_round()
    bench.budget.set(bench.project_id, Budget(max_calls=10, max_cost=5.0))
    bench.budget.reserve(bench.project_id, 3)
    bench.budget.charge(bench.project_id, 1.25)
    shown = operator.get(f"/wb/projects/{bench.project_id}").json()["budget"]
    assert shown == {
        "calls_left": 7,
        "cost_left": 3.75,
        "used_calls": 3,
        "used_cost": 1.25,
        "max_calls": 10,
        "max_cost": 5.0,
    }


def test_used_cost_can_exceed_the_total_and_is_shown_as_it_is(bench, operator):
    bench.seed_round()
    bench.budget.set(bench.project_id, Budget(max_calls=10, max_cost=1.0))
    bench.budget.charge(bench.project_id, 1.5)
    shown = operator.get(f"/wb/projects/{bench.project_id}").json()["budget"]
    assert (shown["used_cost"], shown["max_cost"], shown["cost_left"]) == (1.5, 1.0, 0.0)


def test_budget_usage_is_none_without_a_budget(bench):
    assert bench.budget.usage(bench.project_id) is None


def test_inbox_caps_each_kind_at_fifty(bench, operator):
    bench.seed_round()
    protocol_id = bench.workflow.store.db.one("SELECT id FROM wf_protocols")["id"]
    for _ in range(51):
        round_id = bench.workflow.create_round(bench.project_id, protocol_id, bench.designer)
        bench.workflow.store.update_round(round_id, awaiting_choice="stage-1")
    body = operator.get("/wb/inbox").json()
    assert sum(i["kind"] == "round_choice" for i in body["items"]) == 50
    assert body["truncated"]["round_choice"] == 1


def test_projects_and_project_detail(bench, operator):
    bench.seed_round()
    assert operator.get("/wb/projects").json()["projects"][0]["project_id"] == bench.project_id
    detail = operator.get(f"/wb/projects/{bench.project_id}").json()
    assert detail["rounds"][0]["round_id"] == bench.round_id and detail["budget"] is None
    assert detail["tasks"] == []


def _project_task(bench, task_id: str, role: str, **fields) -> ResearchTask:
    return bench.tasks.create(
        ResearchTask(
            id=task_id,
            project_id=bench.project_id,
            question=f"question of {task_id}",
            owner_role=role,
            budget=Budget(max_calls=5, max_cost=1.0),
            trigger_event_id=f"ev-{task_id}",
            correlation_id="corr-1",
            **fields,
        )
    )


def test_project_detail_names_what_each_task_waits_for(bench, operator):
    bench.seed_round()
    lit = _project_task(bench, "task-lit", "literature", deadline=bench.clock.now() + 3600)
    _project_task(bench, "task-plan", "planner", depends_on=(lit.id,))

    detail = operator.get(f"/wb/projects/{bench.project_id}").json()

    shown = {task["id"]: task["waiting_for"] for task in detail["tasks"]}
    assert shown["task-plan"] == [
        {
            "task_id": lit.id,
            "owner_role": "literature",
            "state": "in_progress",
            "deadline": lit.deadline,
        }
    ]
    assert shown["task-lit"] == []


def test_an_unknown_project_is_a_state_refusal(operator):
    response = operator.get("/wb/projects/nope")
    assert response.status_code == 409 and response.json()["detail"]["code"] == "state"


def test_readings_of_a_stage_not_started_are_empty(bench, operator):
    bench.pending()
    body = operator.get("/wb/stages/stage-1/readings").json()
    assert body["samples"] == [] and body["window"] is None


@pytest.mark.parametrize("points", [1, 2001])
def test_readings_points_out_of_range_are_rejected(bench, operator, points):
    bench.pending()
    assert operator.get(f"/wb/stages/stage-1/readings?points={points}").status_code == 422


def test_readings_cover_only_the_stage_window(bench, operator):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), started_at=100.0)
    for name, at in (("a", 50.0), ("b", 150.0)):
        bench.archive.append_sample(
            SampleRecord(
                id=name,
                experiment_id="experiment-stage-1",
                stage_id="stage-1",
                device_id="d1",
                captured_at=at,
                received_at=at,
                clock_synced=True,
                data={"temperature_c": 20.0},
            )
        )
    bench.clock.wall = 200.0
    stamps = [s["timestamp"] for s in operator.get("/wb/stages/stage-1/readings").json()["samples"]]
    assert stamps == [150]


def test_stage_readings_draw_an_unpowered_light_as_off(bench, operator, monkeypatch):
    caps = bench.control.capabilities().model_copy(update={"light_power_outlet": 1})
    monkeypatch.setattr(bench.control, "capabilities", lambda: caps)
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), started_at=100.0)
    bench.archive.append_sample(
        SampleRecord(
            id="dark",
            experiment_id="experiment-stage-1",
            stage_id="stage-1",
            device_id="d1",
            captured_at=150.0,
            received_at=150.0,
            clock_synced=True,
            data={"light": {"level": 50, "on": 1}, "outlet": {"O1": {"on": 0}}},
        )
    )
    bench.clock.wall = 200.0

    samples = operator.get("/wb/stages/stage-1/readings").json()["samples"]

    assert [s["data"]["light"] for s in samples] == [{"level": 0, "on": 0}]


def _sample(bench, name, at):
    bench.archive.append_sample(
        SampleRecord(
            id=name,
            experiment_id="experiment-stage-1",
            stage_id="stage-1",
            device_id="d1",
            captured_at=at,
            received_at=at,
            clock_synced=True,
            data={"temperature_c": 20.0},
        )
    )


def _stamps(operator, points=600):
    body = operator.get(f"/wb/stages/stage-1/readings?points={points}").json()
    return [sample["timestamp"] for sample in body["samples"]]


def test_a_finished_stage_shows_readings_only_up_to_when_it_finished(bench, operator):
    bench.pending()
    store = bench.workflow.store
    row = store.find_stage("stage-1")
    store.update_stage(row, started_at=100.0, state=StageState.ENDED, state_at=200.0)
    for name, at in (("a", 150.0), ("b", 250.0)):
        _sample(bench, name, at)
    bench.clock.wall = 300.0
    assert _stamps(operator) == [150]


def test_readings_are_kept_for_fifteen_seconds_per_stage_and_points(bench, operator):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), started_at=100.0)
    _sample(bench, "a", 150.0)
    bench.clock.wall = 200.0
    assert _stamps(operator) == [150]
    _sample(bench, "b", 190.0)
    bench.clock.advance(14)
    assert _stamps(operator) == [150]  # the same answer within the poll interval
    assert _stamps(operator, points=2000) == [150, 190]  # another point count is its own entry
    bench.clock.advance(1)
    assert _stamps(operator) == [150, 190]  # fresh once fifteen seconds have passed


def test_a_reading_cached_before_the_stage_finished_is_not_served_after(bench, operator):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), started_at=100.0)
    for name, at in (("a", 150.0), ("b", 250.0)):
        _sample(bench, name, at)
    bench.clock.wall = 300.0
    assert _stamps(operator) == [150, 250]  # running: the window runs up to now
    store.update_stage(store.find_stage("stage-1"), state=StageState.ENDED, state_at=200.0)
    bench.clock.advance(1)  # well inside the cache lifetime
    assert _stamps(operator) == [150]  # the finished window, not the running one


def test_the_operator_stage_names_when_it_reached_its_state(bench, operator):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(
        store.find_stage("stage-1"), started_at=100.0, state=StageState.ENDED, state_at=200.0
    )

    assert operator.get("/wb/stages/stage-1").json()["state_at"] == 200.0


PAUSES = {  # the history rows of a paused stage, and whether it resumes by itself
    "outage": ([("disconnect_affects", "running", "paused", {})], True),
    "person": ([("pause", "running", "paused", {})], False),
    "kept": (
        [("disconnect_affects", "running", "paused", {}), ("pause", "paused", "paused", {})],
        False,
    ),
    "alert": ([("alert_pause", "running", "paused", {})], False),
    "awaits the edge": (
        [
            ("pump_off_unconfirmed", "running", "recovery_check", {}),
            ("recovery_exit", "recovery_check", "paused", {"clearance": "readback_only"}),
        ],
        True,
    ),
}


@pytest.mark.parametrize("name", PAUSES)
def test_the_operator_stage_says_whether_its_pause_ends_by_itself(bench, operator, name):
    bench.pending()
    assert operator.get("/wb/stages/stage-1").json()["resumes_by_itself"] is None
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), state=StageState.PAUSED, state_at=200.0)
    rows, expected = PAUSES[name]
    for at, (event, before, after, detail) in enumerate(rows, start=5):
        store.add_history("stage-1", float(at), before, after, event, detail)

    assert operator.get("/wb/stages/stage-1").json()["resumes_by_itself"] is expected
    seen = bench.lan.get("/wb/stages/stage-1", headers=bench.model())
    assert seen.status_code == 200 and "resumes_by_itself" not in seen.json()


def test_pressing_pause_keeps_an_outage_pause_and_a_model_cannot(bench, operator):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), state=StageState.PAUSED, state_at=200.0)
    store.add_history("stage-1", 5.0, "running", "paused", "disconnect_affects", {})
    path = "/wb/stages/stage-1/pause"

    refused = bench.lan.post(path, json={}, headers=bench.model())
    assert refused.status_code == 403
    assert operator.get("/wb/stages/stage-1").json()["resumes_by_itself"] is True

    assert bench.post(operator, path, {"reason": "roots"}).status_code == 200
    assert operator.get("/wb/stages/stage-1").json()["resumes_by_itself"] is False
    last = operator.get("/wb/stages/stage-1/history").json()["history"][-1]
    assert (last["event"], last["from"], last["to"]) == ("pause", "paused", "paused")
    assert last["detail"] == {"by": "alice", "reason": "roots"}


def _answers(value):
    async def read():
        return value

    return read


async def test_the_cache_hands_out_copies_that_cannot_change_the_shared_entry():
    cache = ReadingsCache(FakeClock(), seconds=15.0, size=2)
    first = await cache.get(("s1",), _answers({"samples": [1]}))
    first["samples"].append(99)
    second = await cache.get(("s1",), _answers({"samples": ["read again"]}))
    second["samples"].append(100)

    assert await cache.get(("s1",), _answers({})) == {"samples": [1]}


async def test_the_readings_cache_holds_a_bounded_number_of_entries():
    clock = FakeClock()
    cache = ReadingsCache(clock, seconds=15.0, size=2)
    computed = []

    def compute(key):
        async def run():
            computed.append(key)
            return {"key": key}

        return run

    for key in (("s1", 600), ("s2", 600), ("s1", 600), ("s3", 600), ("s1", 600), ("s2", 600)):
        await cache.get(key, compute(key))
    assert computed == [("s1", 600), ("s2", 600), ("s3", 600), ("s2", 600)]
    assert len(cache) == 2


def test_round_choice_is_dated_by_when_its_stage_stopped(bench, operator):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), state=StageState.STOPPED, state_at=4321.0)
    store.update_round(bench.round_id, awaiting_choice="stage-1")
    items = [i for i in operator.get("/wb/inbox").json()["items"] if i["kind"] == "round_choice"]
    assert [(i["since"], i["detail"]["since_from"]) for i in items] == [(4321.0, "stage_stopped")]


def test_round_choice_without_a_stopped_stage_is_dated_by_the_round_and_says_so(bench, operator):
    bench.seed_round()
    created = store_round_created(bench)
    bench.workflow.store.update_round(bench.round_id, awaiting_choice="stage-gone")
    items = [i for i in operator.get("/wb/inbox").json()["items"] if i["kind"] == "round_choice"]
    assert [(i["since"], i["detail"]["since_from"]) for i in items] == [(created, "round_created")]


def store_round_created(bench):
    return bench.workflow.store.db.one(
        "SELECT created_at FROM wf_rounds WHERE id = ?", (bench.round_id,)
    )["created_at"]


def test_history_of_a_stage_lists_its_transitions(bench, operator):
    bench.pending()  # a submitted stage has no transition yet; record one
    bench.workflow.store.add_history("stage-1", 5.0, "pending_review", "running", "start", {})
    body = operator.get("/wb/stages/stage-1/history").json()
    assert [entry["to"] for entry in body["history"]] == ["running"]
    assert body["interventions"] == []


def test_an_unknown_stage_is_a_state_refusal(operator):
    response = operator.get("/wb/stages/nope/history")
    assert response.status_code == 409 and response.json()["detail"]["code"] == "state"


def test_safety_is_null_until_approved(bench, operator):
    bench.control.safety_config = None  # the recording control starts out approved
    assert operator.get("/wb/safety").json()["safety"] is None
    bench.control.approve_safety(make_safety(version=2), "alice")
    assert operator.get("/wb/safety").json()["safety"] is not None


def test_safety_names_the_highest_version_approved_also_when_none_is_in_force(bench, operator):
    """After a recovery nothing is in force, yet a new approval must still go above every
    version approved before: the console numbers its next set from this."""
    bench.control.safety_config = None
    bench.control.highest_version = 4

    assert operator.get("/wb/safety").json() == {"safety": None, "highest_version": 4}

    bench.control.approve_safety(make_safety(version=5), "alice")
    assert operator.get("/wb/safety").json()["highest_version"] == 5


def test_me_reports_the_timezone(operator):
    assert operator.get("/wb/me").json()["timezone"] == "UTC"


def test_reads_work_on_the_overlay_entry(bench):
    assert bench.login(bench.overlay).status_code == 200
    assert bench.overlay.get("/wb/inbox").status_code == 200


def test_inbox_drops_alerts_an_operator_has_read(bench, operator):
    alert = bench.alerts.raise_alert("threshold", "too_hot", "critical", "31 C")
    kinds = [i["kind"] for i in operator.get("/wb/inbox").json()["items"]]
    assert kinds.count("alert") == 1
    assert bench.post(operator, f"/wb/alerts/{alert.event_id}/read").status_code == 200
    kinds = [i["kind"] for i in operator.get("/wb/inbox").json()["items"]]
    assert "alert" not in kinds


def test_a_task_item_is_dated_by_its_last_state_change(bench, operator):
    task = ResearchTask(
        id="task-1",
        project_id="p1",
        question="does more light help?",
        owner_role="researcher",
        budget=Budget(max_calls=5, max_cost=1.0),
        trigger_event_id="ev-1",
        correlation_id="corr-1",
    )
    bench.tasks.create(task)
    bench.clock.wall = 777.0
    bench.tasks.transition("task-1", TaskState.NEEDS_ATTENTION, "ev-2", "stuck")
    bench.clock.wall = 900.0
    items = [i for i in operator.get("/wb/inbox").json()["items"] if i["kind"] == "task"]
    assert [(i["id"], i["since"]) for i in items] == [("task-1", 777.0)]


def test_inbox_shows_an_alert_raised_again_after_it_was_read(bench, operator):
    alert = bench.alerts.raise_alert("threshold", "too_hot", "warning", "31 C")
    assert bench.post(operator, f"/wb/alerts/{alert.event_id}/read").status_code == 200
    assert "alert" not in [i["kind"] for i in operator.get("/wb/inbox").json()["items"]]
    bench.clock.advance(60)
    bench.alerts.raise_alert("threshold", "too_hot", "critical", "35 C")
    items = operator.get("/wb/inbox").json()["items"]
    assert [i["id"] for i in items if i["kind"] == "alert"] == [alert.event_id]


def _re_asked(bench, operator, key, read_at, now):
    """An alert read at one severity and then raised at a worse one: it asks to be read again."""
    alert = bench.alerts.raise_alert("threshold", key, read_at, "31 C")
    assert bench.post(operator, f"/wb/alerts/{alert.event_id}/read").status_code == 200
    bench.alerts.raise_alert("threshold", key, now, "35 C")
    return alert.event_id


def _never_read(bench, severity, count):
    return {
        bench.alerts.raise_alert("data_gap", f"s{number}", severity, "no data").event_id
        for number in range(count)
    }


def test_inbox_cap_keeps_a_re_asked_critical_alert_over_never_read_info_alerts(bench, operator):
    critical = _re_asked(bench, operator, "hot", "warning", "critical")
    _never_read(bench, "info", 50)

    body = operator.get("/wb/inbox").json()

    kept = {item["id"] for item in body["items"] if item["kind"] == "alert"}
    assert critical in kept and len(kept) == 50 and body["truncated"]["alert"] == 1


def test_inbox_cap_within_one_severity_keeps_never_read_ahead_of_re_asked(bench, operator):
    re_asked = _re_asked(bench, operator, "hot", "info", "warning")
    fresh = _never_read(bench, "warning", 50)

    body = operator.get("/wb/inbox").json()

    kept = {item["id"] for item in body["items"] if item["kind"] == "alert"}
    assert kept == fresh and re_asked not in kept and body["truncated"]["alert"] == 1


def test_inbox_asks_again_when_the_clock_is_not_synced(bench, operator):
    alert = bench.alerts.raise_alert("data_gap", "temperature", "warning", "no data")
    assert bench.post(operator, f"/wb/alerts/{alert.event_id}/read").status_code == 200
    assert "alert" not in [i["kind"] for i in operator.get("/wb/inbox").json()["items"]]
    bench.clock.synced = False

    assert "alert" in [i["kind"] for i in operator.get("/wb/inbox").json()["items"]]


def test_inbox_keeps_a_read_alert_hidden_while_it_is_raised_again_at_the_same_severity(
    bench, operator
):
    alert = bench.alerts.raise_alert("data_gap", "temperature", "warning", "no data")
    assert bench.post(operator, f"/wb/alerts/{alert.event_id}/read").status_code == 200
    for _ in range(3):  # the observer raises an ongoing gap again on every tick
        bench.clock.advance(5)
        bench.alerts.raise_alert("data_gap", "temperature", "warning", "no data")
    assert "alert" not in [i["kind"] for i in operator.get("/wb/inbox").json()["items"]]


def test_inbox_keeps_a_new_critical_alert_when_alerts_overflow(bench, operator):
    for number in range(50):
        bench.alerts.raise_alert("threshold", f"key-{number}", "warning", "warm")
    bench.clock.advance(60)
    critical = bench.alerts.raise_alert("threshold", "fresh", "critical", "35 C")
    body = operator.get("/wb/inbox").json()
    alerts = [i["id"] for i in body["items"] if i["kind"] == "alert"]
    assert len(alerts) == 50 and critical.event_id in alerts
    assert body["truncated"] == {"alert": 1}


def test_inbox_reports_no_truncation_when_nothing_is_cut(bench, operator):
    bench.pending()
    assert operator.get("/wb/inbox").json()["truncated"] == {}


def test_inbox_lists_fifty_tasks_counts_the_rest_and_dates_only_those(bench, operator, monkeypatch):
    for number in range(60):
        task = ResearchTask(
            id=f"task-{number}",
            project_id="p1",
            question="does more light help?",
            owner_role="researcher",
            budget=Budget(max_calls=5, max_cost=1.0),
            trigger_event_id=f"ev-{number}",
            correlation_id="corr-1",
        )
        bench.tasks.create(task)
        bench.tasks.transition(task.id, TaskState.NEEDS_ATTENTION, f"mv-{number}", "stuck")
    asked: list[int] = []
    original = bench.tasks.state_since
    monkeypatch.setattr(
        bench.tasks, "state_since", lambda ids: asked.append(len(list(ids))) or original(ids)
    )
    body = operator.get("/wb/inbox").json()
    assert sum(i["kind"] == "task" for i in body["items"]) == 50
    assert body["truncated"]["task"] == 10
    assert asked and max(asked) <= 50


def test_capabilities_answers_level_ranges_sensors_and_the_pump_cap(bench, operator):
    from growbridge.archive.models import LEVEL_RANGES

    body = operator.get("/wb/capabilities").json()

    assert body["level_ranges"] == {c.value: list(r) for c, r in LEVEL_RANGES.items()}
    assert body["sensors"] == bench.control.capabilities().sensors
    assert body["max_pump_seconds"] == bench.settings.max_pump_seconds
    assert body["min_running_levels"] == {}


def test_capabilities_answer_the_controller_minimums(bench, operator):
    from growbridge.archive.models import Channel

    bench.control.min_running_levels = {Channel.EXHAUST: 25}

    body = operator.get("/wb/capabilities").json()

    assert body["min_running_levels"] == {"exhaust": 25}


def test_a_review_says_whether_the_current_run_sheet_is_approved(bench, operator):
    bench.pending()
    assert operator.get("/wb/stages/stage-1/run-sheet").json()["approval"] is None

    approved = bench.approve(operator).json()
    body = operator.get("/wb/stages/stage-1/run-sheet").json()
    assert body["approval"] == {"approved_at": approved["approved_at"], "run_sheet_version": 1}

    bench.workflow.submit_run_sheet(bench.round_id, bench.sheet(version=2), bench.designer)
    assert operator.get("/wb/stages/stage-1/run-sheet").json()["approval"] is None


@pytest.mark.parametrize("change", ["capability_version", "recovery"])
def test_an_approval_start_would_refuse_is_not_reported_as_approved(bench, operator, change):
    bench.pending()
    bench.approve(operator)
    assert operator.get("/wb/stages/stage-1/run-sheet").json()["approval"] is not None

    if change == "recovery":
        bench.control.bump_recovery("test")
        bench.login(operator)  # a session is bound to the recovery number
    else:
        bench.control.capability_version = "changed"

    assert operator.get("/wb/stages/stage-1/run-sheet").json()["approval"] is None
    # the read changed nothing: the approval is still stored as valid
    assert bench.workflow.store.valid_approval("stage-1") is not None


def test_project_protocol_rows_carry_endpoint_and_method(bench, operator):
    bench.seed_round()
    row = operator.get(f"/wb/projects/{bench.project_id}").json()["protocols"][0]
    protocol = bench.workflow.store.protocol(row["protocol_id"], row["version"])

    assert row["primary_endpoint"] == protocol.analysis.primary_endpoint
    assert row["method"] == protocol.analysis.method
    assert row["primary_endpoint"] and row["method"]
