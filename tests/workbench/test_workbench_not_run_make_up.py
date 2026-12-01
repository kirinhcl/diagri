"""An automatic irrigation the system did not run stays open to a person while its deadline allows.

The task list gives each occurrence its deadline (``deadline_at``: the stage end plus the on-time
window for a task that may be made up, otherwise its due time plus that window), and the stage
page offers "start watering" on a ``not_run`` row up to then. The server agrees: a ``not_run``
record has no ``irrigation_request_id``, so the run is refused only by the deadline.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from growbridge.archive.ids import new_id
from growbridge.archive.models import Channel, ManualTask, RuleAction, TaskRecord
from growbridge.planning.manual_tasks import ON_TIME_SECONDS
from growbridge.sim.fixtures import make_run_sheet
from growbridge.workflow.states import StageState

ZONE = ZoneInfo("Europe/Helsinki")
STARTED = datetime(2026, 11, 14, 8, 0, tzinfo=ZONE).timestamp()
WATER_DUE = datetime(2026, 11, 14, 9, 0, tzinfo=ZONE).timestamp()
PHOTO_DUE = datetime(2026, 11, 14, 12, 0, tzinfo=ZONE).timestamp()
PATH = "/wb/stages/stage-1/manual-tasks"


def running(bench, make_up_allowed: bool) -> None:
    bench.seed_round()
    water = ManualTask(
        id="water",
        kind="irrigation",
        at="09:00",
        seconds=5,
        automatic=True,
        make_up_allowed=make_up_allowed,
    )
    sheet = make_run_sheet(
        id="sheet-stage-1",
        project_id=bench.project_id,
        experiment_id="experiment-stage-1",
        stage_id="stage-1",
        duration_seconds=2 * 86400,
        manual_tasks=(water, ManualTask(id="photo", kind="photo", at="12:00")),
        end_actions=(RuleAction(channel=Channel.LIGHT, level=0),),
    )
    bench.workflow.submit_run_sheet(bench.round_id, sheet, bench.designer)
    store = bench.workflow.store
    store.update_stage(
        store.find_stage("stage-1"), state=StageState.RUNNING, started_at=STARTED, right_number=7
    )


def not_run(bench) -> None:
    """The system's record: the automatic run did not happen within its on-time window."""
    bench.archive.add_task_record(
        TaskRecord(
            id=new_id("taskrec"),
            experiment_id="experiment-stage-1",
            stage_id="stage-1",
            task_id="water",
            kind="irrigation",
            due_at=WATER_DUE,
            outcome="not_run",
            operator="system:auto-irrigation",
            recorded_at=WATER_DUE + ON_TIME_SECONDS + 1,
            not_run_reason="link_down",
        )
    )


def irrigate(bench, client):
    return bench.post(client, f"{PATH}/irrigate", {"task_id": "water", "due_at": WATER_DUE})


def test_each_listed_occurrence_has_its_deadline(bench, operator):
    running(bench, make_up_allowed=True)
    bench.clock.wall = WATER_DUE

    rows = operator.get(PATH).json()["occurrences"]

    end = bench.workflow.stage("stage-1").window_end()
    deadlines = {(r["task_id"], r["due_at"]): r["deadline_at"] for r in rows}
    assert deadlines[("water", WATER_DUE)] == end + ON_TIME_SECONDS  # may be made up
    assert deadlines[("photo", PHOTO_DUE)] == PHOTO_DUE + ON_TIME_SECONDS


def test_a_person_may_run_a_not_run_irrigation_that_may_be_made_up(bench, operator):
    running(bench, make_up_allowed=True)
    not_run(bench)
    bench.clock.wall = WATER_DUE + ON_TIME_SECONDS + 3600

    response = irrigate(bench, operator)

    assert response.status_code == 200, response.text
    task = response.json()["task"]
    assert task["status"] == "done" and task["record"]["operator"] == "alice"
    assert len(bench.control.irrigated) == 1


def test_a_not_run_irrigation_past_its_deadline_cannot_be_run(bench, operator):
    running(bench, make_up_allowed=False)
    not_run(bench)
    bench.clock.wall = WATER_DUE + ON_TIME_SECONDS + 3600

    response = irrigate(bench, operator)

    assert response.json()["detail"]["reason"] == "irrigation_past_deadline"
    assert bench.control.irrigated == []
