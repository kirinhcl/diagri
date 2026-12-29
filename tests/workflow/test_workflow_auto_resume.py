import pytest

from growbridge.archive.models import Channel, ManualTask
from growbridge.ports import Denied, Difference, StageEventKind
from growbridge.workflow.auto_resume import (
    AUTO_EVENTS,
    auto_resume_reason,
    before_kept,
    evidence_entry,
    may_end_by_itself,
    pause_cause,
    paused_by_operator,
)

DIFF = Difference(channel=Channel.LIGHT, field="level", expected=60, actual=0)


def row(event, frm, to, **detail):
    return {"at": 0.0, "from": frm, "to": to, "event": event, "detail": detail}


START = row("start", "pending_review", "running")


def test_auto_events_are_the_outage_pauses():
    assert AUTO_EVENTS == {"disconnect_affects", "readings_stale"}


def test_reason_for_disconnect_pause():
    assert auto_resume_reason([START, row("disconnect_affects", "running", "paused")]) == (
        "disconnect_affects"
    )


def test_reason_for_readings_stale_pause():
    assert auto_resume_reason([START, row("readings_stale", "running", "paused")]) == (
        "readings_stale"
    )


def test_reason_none_for_operator_pause():
    assert auto_resume_reason([START, row("pause", "running", "paused")]) is None


def test_reason_none_for_external_change():
    assert auto_resume_reason([START, row("external_change", "running", "paused")]) is None


def test_reason_restart_from_running():
    rows = [
        START,
        row("restart", "running", "recovery_check"),
        row("recovery_exit", "recovery_check", "paused"),
    ]
    assert auto_resume_reason(rows) == "restart"


def test_reason_restart_twice_from_running():
    rows = [
        START,
        row("restart", "running", "recovery_check"),
        row("restart", "recovery_check", "recovery_check"),
        row("recovery_exit", "recovery_check", "paused"),
    ]
    assert auto_resume_reason(rows) == "restart"


def test_reason_none_after_pump_off_unconfirmed_recovery_despite_old_restart():
    rows = [
        START,
        row("restart", "running", "recovery_check"),
        row("recovery_exit", "recovery_check", "paused"),
        row("resume", "paused", "running"),
        row("pump_off_unconfirmed", "running", "recovery_check"),
        row("recovery_exit", "recovery_check", "paused"),
    ]
    assert auto_resume_reason(rows) is None


def test_reason_none_after_restart_on_top_of_pump_off_unconfirmed():
    rows = [
        START,
        row("pump_off_unconfirmed", "running", "recovery_check"),
        row("restart", "recovery_check", "recovery_check"),
        row("recovery_exit", "recovery_check", "paused"),
    ]
    assert auto_resume_reason(rows) is None


CLEARED = row("recovery_exit", "recovery_check", "paused", clearance="edge_confirmed")


def test_reason_pump_off_cleared_when_the_edge_confirmed_a_running_stage_recovery():
    rows = [START, row("pump_off_unconfirmed", "running", "recovery_check"), CLEARED]
    assert auto_resume_reason(rows) == "pump_off_cleared"
    assert pause_cause(rows) == "pump_off_cleared"


def test_reason_pump_off_cleared_also_after_a_restart_on_top_of_it():
    rows = [
        START,
        row("pump_off_unconfirmed", "running", "recovery_check"),
        row("restart", "recovery_check", "recovery_check"),
        CLEARED,
    ]
    assert auto_resume_reason(rows) == "pump_off_cleared"


@pytest.mark.parametrize("clearance", ["readback_only", None])
def test_reason_none_after_a_pump_off_recovery_without_the_edge(clearance):
    exit_row = row("recovery_exit", "recovery_check", "paused")
    if clearance is not None:
        exit_row = row("recovery_exit", "recovery_check", "paused", clearance=clearance)
    rows = [START, row("pump_off_unconfirmed", "running", "recovery_check"), exit_row]
    assert auto_resume_reason(rows) is None


@pytest.mark.parametrize(
    ("pause", "reason"), [("disconnect_affects", "disconnect_affects"), ("pause", None)]
)
def test_an_edge_confirmed_recovery_of_a_paused_stage_defers_to_its_pause(pause, reason):
    rows = [
        START,
        row(pause, "running", "paused"),
        row("pump_off_unconfirmed", "paused", "recovery_check"),
        CLEARED,
    ]
    assert auto_resume_reason(rows) == reason


def test_an_edge_clearance_on_a_restart_recovery_changes_nothing():
    rows = [START, row("restart", "running", "recovery_check"), CLEARED]
    assert auto_resume_reason(rows) == "restart"


# --- a recovery left on the read-back alone: the evidence is looked at again ----------------------

READBACK_ONLY = row("recovery_exit", "recovery_check", "paused", clearance="readback_only")
ENTRY = {**row("pump_off_unconfirmed", "running", "recovery_check"), "at": 40.0}


class Evidence:
    """The ``cleared`` callback: whether the evidence now holds; records what it was asked."""

    def __init__(self, holds: bool):
        self.holds = holds
        self.asked: list[dict] = []

    def __call__(self, entry) -> bool:
        self.asked.append(entry)
        return self.holds


def test_a_readback_only_pause_counts_as_pump_off_cleared_once_the_evidence_holds():
    rows = [START, ENTRY, READBACK_ONLY]
    evidence = Evidence(True)

    assert auto_resume_reason(rows, evidence) == "pump_off_cleared"
    assert pause_cause(rows, evidence) == "pump_off_cleared"
    assert evidence.asked[-1] is ENTRY  # asked since the stage entered recovery
    assert evidence_entry(rows) is ENTRY


def test_a_readback_only_pause_waits_for_a_person_while_the_evidence_does_not_hold():
    rows = [START, ENTRY, READBACK_ONLY]

    assert auto_resume_reason(rows, Evidence(False)) is None
    assert pause_cause(rows, Evidence(False)) is None
    assert auto_resume_reason(rows) is None  # no evidence asked: as before


def test_the_evidence_is_asked_since_the_first_entry_of_a_chain_of_recoveries():
    rows = [START, ENTRY, row("restart", "recovery_check", "recovery_check"), READBACK_ONLY]
    evidence = Evidence(True)

    assert auto_resume_reason(rows, evidence) == "pump_off_cleared"
    assert evidence.asked == [ENTRY]


@pytest.mark.parametrize(
    ("pause", "reason"), [("disconnect_affects", "disconnect_affects"), ("pause", None)]
)
def test_a_readback_only_recovery_of_a_paused_stage_defers_to_its_pause(pause, reason):
    entry = {**row("pump_off_unconfirmed", "paused", "recovery_check"), "at": 40.0}
    rows = [START, row(pause, "running", "paused"), entry, READBACK_ONLY]

    assert auto_resume_reason(rows, Evidence(True)) == reason
    assert auto_resume_reason(rows, Evidence(False)) is None
    assert evidence_entry(rows) == (entry if reason is not None else None)


@pytest.mark.parametrize(
    "rows",
    [
        [START, ENTRY, CLEARED],  # the edge's report was there at the exit already
        [START, ENTRY, row("recovery_exit", "recovery_check", "paused")],  # no read-back
        [START, row("restart", "running", "recovery_check"), READBACK_ONLY],
        [START, row("transport_unconfirmed", "running", "recovery_check"), READBACK_ONLY],
        [START, ENTRY, READBACK_ONLY, row("max_wait_expired", "paused", "paused")],
        [START, row("disconnect_affects", "running", "paused")],
    ],
    ids=["edge-confirmed", "no-readback", "restart", "transport", "expired", "outage"],
)
def test_only_a_readback_only_pause_waits_for_the_evidence(rows):
    evidence = Evidence(True)

    assert evidence_entry(rows) is None
    auto_resume_reason(rows, evidence)
    assert evidence.asked == []


def test_reason_restart_from_disconnect_pause():
    rows = [
        START,
        row("disconnect_affects", "running", "paused"),
        row("restart", "paused", "recovery_check"),
        row("recovery_exit", "recovery_check", "paused"),
    ]
    assert auto_resume_reason(rows) == "disconnect_affects"


def test_reason_none_for_restart_from_external_change_pause():
    rows = [
        START,
        row("external_change", "running", "paused"),
        row("restart", "paused", "recovery_check"),
        row("recovery_exit", "recovery_check", "paused"),
    ]
    assert auto_resume_reason(rows) is None


def test_reason_none_after_max_wait_expired():
    rows = [
        START,
        row("disconnect_affects", "running", "paused"),
        row("max_wait_expired", "paused", "paused"),
    ]
    assert auto_resume_reason(rows) is None


def test_reason_none_without_a_pause():
    assert auto_resume_reason([START]) is None


EXPIRED = [
    START,
    row("disconnect_affects", "running", "paused"),
    row("max_wait_expired", "paused", "paused"),
]
EXPIRED_THEN_RESTART = [
    *EXPIRED,
    row("restart", "paused", "recovery_check"),
    row("recovery_exit", "recovery_check", "paused"),
]


def test_the_cause_of_an_expired_outage_pause_is_still_the_outage():
    assert pause_cause(EXPIRED) == "disconnect_affects"
    assert pause_cause(EXPIRED_THEN_RESTART) == "disconnect_affects"


def test_automatic_resume_stays_off_after_expiry_also_across_a_restart():
    assert auto_resume_reason(EXPIRED) is None
    assert auto_resume_reason(EXPIRED_THEN_RESTART) is None


def test_the_cause_lookup_agrees_with_the_strict_reason_without_an_expiry():
    cases = [
        [START, row("disconnect_affects", "running", "paused")],
        [START, row("pause", "running", "paused")],
        [START, row("external_change", "running", "paused")],
        [
            START,
            row("external_change", "running", "paused"),
            row("max_wait_expired", "paused", "paused"),
        ],
        [
            START,
            row("restart", "running", "recovery_check"),
            row("recovery_exit", "recovery_check", "paused"),
        ],
        [START],
    ]
    for rows in cases:
        if rows[-1]["event"] != "max_wait_expired":
            assert pause_cause(rows) == auto_resume_reason(rows)
    assert pause_cause(cases[3]) is None


# --- a person's pause of a stage that is already paused -------------------------------------------

OUTAGE = [START, row("disconnect_affects", "running", "paused")]
KEPT = row("pause", "paused", "paused")
RESTART = [
    row("restart", "paused", "recovery_check"),
    row("recovery_exit", "recovery_check", "paused"),
]
EXPIRY = row("max_wait_expired", "paused", "paused")


@pytest.mark.parametrize("after", [[], RESTART, [*RESTART, *RESTART], [EXPIRY], [EXPIRY, *RESTART]])
def test_a_kept_pause_waits_for_a_person_and_keeps_its_cause(after):
    rows = [*OUTAGE, KEPT, *after]
    assert auto_resume_reason(rows) is None and not may_end_by_itself(rows)
    assert paused_by_operator(rows)
    assert pause_cause(rows) == "disconnect_affects"  # what the outage changed is put back


def test_a_kept_pause_no_longer_waits_for_the_pump_off_evidence():
    rows = [START, ENTRY, READBACK_ONLY]
    assert may_end_by_itself(rows)  # the evidence may still come

    evidence = Evidence(True)
    assert auto_resume_reason([*rows, KEPT], evidence) is None and evidence.asked == []
    assert evidence_entry([*rows, KEPT]) is None and not may_end_by_itself([*rows, KEPT])


@pytest.mark.parametrize("event", ["pause", "alert_pause", "right_lost", "external_change"])
def test_a_pause_that_waits_for_a_person_cannot_end_by_itself(event):
    assert not may_end_by_itself([START, row(event, "running", "paused")])


def test_a_pause_is_kept_from_the_persons_row_until_the_stage_moves():
    assert before_kept(OUTAGE) is None and before_kept([*OUTAGE, EXPIRY]) is None
    assert before_kept([*OUTAGE, KEPT]) == before_kept([*OUTAGE, KEPT, EXPIRY]) == OUTAGE
    assert before_kept([*OUTAGE, KEPT, *RESTART]) is None
    assert before_kept([START, row("pause", "running", "paused")]) is None  # its own row says it


async def outage_pause(world, **detail):
    await world.running()
    await world.report(StageEventKind.DISCONNECT_AFFECTS, detail=detail)
    assert world.state() == "paused"


async def test_resume_realigns_after_disconnect_pause(world):
    await outage_pause(world)
    world.control.diffs = (DIFF,)
    runtime = await world.svc.resume_stage("stage-1", world.op)
    assert runtime.state.value == "running"
    last = world.svc.history("stage-1")[-1]
    assert last["event"] == "resume"
    assert last["detail"]["differences"] == [DIFF.model_dump(mode="json")]
    realigned = [
        r for r in world.svc.interventions("experiment-stage-1") if r["kind"] == "realigned"
    ]
    assert len(realigned) == 1 and realigned[0]["operator"] == "op-1"


async def test_resume_still_refuses_after_external_change(world):
    await world.running()
    await world.report(StageEventKind.EXTERNAL_CHANGE)
    world.control.diffs = (DIFF,)
    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op)
    assert caught.value.reason == "device_differs_from_run_sheet"
    assert world.state() == "paused"


async def test_resume_without_differences_records_no_intervention(world):
    await outage_pause(world)
    await world.svc.resume_stage("stage-1", world.op)
    assert world.svc.interventions("experiment-stage-1") == ()


async def test_auto_resume_records_system_intervention(world):
    await outage_pause(world, seconds=12300)
    world.control.diffs = (DIFF,)
    runtime = await world.svc.auto_resume_stage("stage-1", 300.0)
    assert runtime.state.value == "running"
    last = world.svc.history("stage-1")[-1]
    assert last["event"] == "auto_resume"
    assert last["detail"]["by"] == "auto-resume"
    assert last["detail"]["reason"] == "disconnect_affects"
    assert last["detail"]["window_seconds"] == 300.0
    assert last["detail"]["gap_seconds"] == 12300
    assert last["detail"]["differences"] == [DIFF.model_dump(mode="json")]
    rows = [
        r for r in world.svc.interventions("experiment-stage-1") if r["kind"] == "outage_realign"
    ]
    assert len(rows) == 1 and rows[0]["operator"] is None


async def test_auto_resume_refused_for_operator_pause(world):
    await world.running()
    await world.svc.pause_stage("stage-1", world.op, "check")
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert caught.value.code == "state" and caught.value.reason == "not_auto_resumable"


async def test_auto_resume_refused_when_taken_over(world):
    await outage_pause(world)
    await world.svc.takeover("stage-1", world.op)
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert caught.value.reason == "not_auto_resumable"


async def test_auto_resume_refused_when_controls_disabled(world, control):
    await outage_pause(world)
    control.controls = False
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert caught.value.reason == "controls_disabled"
    assert world.state() == "paused"


async def test_resume_still_refuses_differences_after_an_operator_pause(world):
    await world.running()
    await world.svc.pause_stage("stage-1", world.op, "check")
    world.control.diffs = (DIFF,)
    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op)
    assert caught.value.reason == "device_differs_from_run_sheet"
    assert world.state() == "paused"


WATER = ManualTask(id="water", kind="irrigation", at="09:00", seconds=5, automatic=True)


async def automatic_irrigation_switched_off_after_the_start(world, takeover: bool = False):
    world.control.auto_irrigation = True  # on when the stage started
    await world.running(manual_tasks=(WATER,))
    if takeover:
        await world.svc.takeover("stage-1", world.op)
    else:
        await world.report(StageEventKind.DISCONNECT_AFFECTS)
    world.control.auto_irrigation = False  # the service came back with it off


async def test_resume_refused_while_automatic_irrigation_is_switched_off(world):
    await automatic_irrigation_switched_off_after_the_start(world)
    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op)
    assert caught.value.reason == "auto_irrigation_disabled"
    assert world.state() == "paused"


async def test_auto_resume_refused_while_automatic_irrigation_is_switched_off(world):
    await automatic_irrigation_switched_off_after_the_start(world)
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert caught.value.reason == "auto_irrigation_disabled"
    assert world.state() == "paused"


async def test_handback_refused_while_automatic_irrigation_is_switched_off(world):
    await automatic_irrigation_switched_off_after_the_start(world, takeover=True)
    with pytest.raises(Denied) as caught:
        await world.svc.handback("stage-1", world.op, accept_as_intervention=False)
    assert caught.value.reason == "auto_irrigation_disabled"
    assert world.state() == "manual"


# --- pause signals dropped while the stage was not running -------------------------------------


async def test_auto_resume_refused_after_a_dropped_alert_pause(world):
    await outage_pause(world)
    await world.report(StageEventKind.ALERT_PAUSE)
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert caught.value.code == "state" and caught.value.reason == "not_auto_resumable"
    assert world.state() == "paused"


async def test_manual_resume_with_differences_refused_after_a_dropped_pause_event(world):
    await outage_pause(world)
    await world.report(StageEventKind.ALERT_PAUSE)
    world.control.diffs = (DIFF,)
    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op)
    assert caught.value.reason == "device_differs_from_run_sheet"
    assert world.state() == "paused"


async def test_dropped_non_pause_event_does_not_block(world):
    await outage_pause(world)
    await world.report(StageEventKind.END_CONDITION_MET)
    runtime = await world.svc.auto_resume_stage("stage-1", 300.0)
    assert runtime.state.value == "running"


async def test_events_dropped_before_the_stage_left_running_do_not_count(world):
    await outage_pause(world)
    await world.report(StageEventKind.ALERT_PAUSE)  # dropped in the first pause
    world.clock.advance(60)
    await world.svc.resume_stage("stage-1", world.op)
    world.clock.advance(60)
    await world.report(StageEventKind.DISCONNECT_AFFECTS)
    assert world.state() == "paused"
    runtime = await world.svc.auto_resume_stage("stage-1", 300.0)
    assert runtime.state.value == "running"


async def expired_outage_pause(world):
    await outage_pause(world)
    await world.report(StageEventKind.MAX_WAIT_EXPIRED)
    assert world.state() == "paused"
    assert world.svc.history("stage-1")[-1]["event"] == "max_wait_expired"


async def test_operator_resume_after_an_expired_outage_pause_realigns(world):
    await expired_outage_pause(world)
    world.control.diffs = (DIFF,)
    runtime = await world.svc.resume_stage("stage-1", world.op)
    assert runtime.state.value == "running"
    realigned = [
        r for r in world.svc.interventions("experiment-stage-1") if r["kind"] == "realigned"
    ]
    assert len(realigned) == 1 and realigned[0]["operator"] == "op-1"


async def test_automatic_resume_stays_refused_after_expiry(world):
    await expired_outage_pause(world)
    assert world.svc.auto_resume_reason_for("stage-1") is None
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert caught.value.reason == "not_auto_resumable"


async def test_after_expiry_and_a_restart_recovery_exits_but_automatic_resume_stays_off(world):
    await expired_outage_pause(world)
    await world.svc.on_restart()
    world.control.diffs = (DIFF,)
    assert (await world.svc.try_exit_recovery("stage-1")).state.value == "paused"
    assert world.svc.auto_resume_reason_for("stage-1") is None
    with pytest.raises(Denied):
        await world.svc.auto_resume_stage("stage-1", 300.0)
    runtime = await world.svc.resume_stage("stage-1", world.op)  # the operator may realign
    assert runtime.state.value == "running"


async def test_operator_resume_after_expiry_still_refuses_after_a_dropped_pause_event(world):
    await expired_outage_pause(world)
    await world.report(StageEventKind.ALERT_PAUSE)  # dropped: the stage is paused
    world.control.diffs = (DIFF,)
    with pytest.raises(Denied) as caught:
        await world.svc.resume_stage("stage-1", world.op)
    assert caught.value.reason == "device_differs_from_run_sheet"


async def test_late_delivered_pause_event_still_blocks_auto_resume(world):
    await world.running()
    seen_at = world.clock.now()
    world.clock.advance(120)
    await world.report(StageEventKind.DISCONNECT_AFFECTS)
    world.clock.advance(60)
    # the alert was observed before the pause but reached the service only now
    await world.report(StageEventKind.ALERT_PAUSE, at=seen_at)
    with pytest.raises(Denied) as caught:
        await world.svc.auto_resume_stage("stage-1", 300.0)
    assert caught.value.reason == "not_auto_resumable"


MAIN_EVENT_COLUMNS = ["event_id", "stage_id", "round_id", "kind", "at", "outcome"]


def test_an_existing_database_gains_the_arrivals_table_and_old_rows_count_by_at(tmp_path):
    from growbridge.archive.db import Database
    from growbridge.workflow.store import STEPS, WorkflowStore

    db = Database(tmp_path / "old.db")
    db.migrate("workflow", STEPS[:-1])  # made before events were dated on arrival
    db.execute(
        "INSERT INTO wf_events VALUES ('ev-old', 's-1', 'r-1', 'alert_pause', 50.0, 'dropped')"
    )

    store = WorkflowStore(db)

    tables = {row["name"] for row in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "wf_event_arrivals" in tables
    assert store.dropped_events_since("s-1", {"alert_pause"}, 40.0) == ("alert_pause",)
    assert store.dropped_events_since("s-1", {"alert_pause"}, 60.0) == ()
    store.record_event("ev-new", "s-1", "r-1", "alert_pause", 50.0, "dropped", 90.0)
    assert store.dropped_events_since("s-1", {"alert_pause"}, 60.0) == ("alert_pause",)
    db.close()


def test_the_events_table_keeps_its_shape_so_a_code_rollback_still_records_events(tmp_path):
    from growbridge.archive.db import Database
    from growbridge.workflow.store import WorkflowStore

    db = Database(tmp_path / "new.db")
    store = WorkflowStore(db)
    store.record_event("ev-1", "s-1", "r-1", "alert_pause", 50.0, "dropped", 70.0)

    columns = [row["name"] for row in db.query("PRAGMA table_info(wf_events)")]
    assert columns == MAIN_EVENT_COLUMNS
    # the code before this change inserts six values by position
    db.execute(
        "INSERT INTO wf_events VALUES ('ev-2', 's-1', 'r-1', 'alert_pause', 80.0, 'dropped')"
    )
    arrivals = db.query("SELECT event_id, recorded_at FROM wf_event_arrivals")
    assert [(row["event_id"], row["recorded_at"]) for row in arrivals] == [("ev-1", 70.0)]
    assert store.dropped_events_since("s-1", {"alert_pause"}, 60.0) == (
        "alert_pause",
        "alert_pause",
    )
    db.close()


def test_a_duplicate_event_leaves_no_second_arrival(tmp_path):
    from growbridge.archive.db import Database
    from growbridge.workflow.store import DuplicateEvent, WorkflowStore

    db = Database(tmp_path / "dup.db")
    store = WorkflowStore(db)
    store.record_event("ev-1", "s-1", "r-1", "alert_pause", 50.0, "dropped", 70.0)
    with pytest.raises(DuplicateEvent):
        store.record_event("ev-1", "s-1", "r-1", "alert_pause", 50.0, "dropped", 99.0)
    arrivals = db.query("SELECT event_id, recorded_at FROM wf_event_arrivals")
    assert [(row["event_id"], row["recorded_at"]) for row in arrivals] == [("ev-1", 70.0)]
    db.close()
