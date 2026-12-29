"""The event steps of the workflow service: what an event of the executor or the observer does to
its stage, and which events pause a stage or send it to the recovery check.

``WorkflowService`` inherits it; it reads its store and clock, commits through its ``_apply``, and
keeps what a locked database could not take through ``late_interventions.py``.
"""

import sqlite3

from growbridge.archive.db import is_busy
from growbridge.ports import Denied, StageEvent, StageEventKind
from growbridge.workflow.late_interventions import said_once
from growbridge.workflow.states import StageState
from growbridge.workflow.store import (
    DuplicateEvent,
    Plan,
    StageRow,
    end_actions_plan,
    expiry_plan,
    pause_plan,
    recovery_plan,
)

S = StageState
K = StageEventKind
PAUSE_KINDS = frozenset(
    {
        K.DISCONNECT_AFFECTS,
        K.READINGS_STALE,
        K.EXTERNAL_CHANGE,
        K.CLOCK_ANOMALY,
        K.RESULT_UNKNOWN,
        K.ALERT_PAUSE,
        K.RULE_PAUSE,
    }
)
UNCONFIRMED_KINDS = frozenset({K.PUMP_OFF_UNCONFIRMED, K.TRANSPORT_UNCONFIRMED})


class EventSteps:
    async def report(self, event: StageEvent) -> None:
        """Raises while another program holds the database, and the reporter says it again; an
        event nobody would repeat is kept instead (``late_interventions.py``)."""
        try:
            await self._take(event)
        except sqlite3.OperationalError as error:
            if not (is_busy(error) and said_once(event)):
                raise
            self._keep_event(event)

    async def _take(self, event: StageEvent) -> None:
        stage = self.store.find_stage(event.stage_id)
        if stage is None or self.store.event_seen(event.event_id):
            return
        plan = self._plan_event(stage, event)
        if plan is None:
            self._drop(event, stage)
            return
        try:
            await self._apply(stage, plan, event)
        except DuplicateEvent:
            return
        except Denied as error:
            if error.code != "state":  # "state" means the stage moved on: the event is stale
                raise

    def _drop(self, event: StageEvent, stage: StageRow) -> None:
        args = (event.event_id, stage.stage_id, stage.round_id, event.kind.value, event.at)
        try:
            self.store.record_event(*args, "dropped", self.clock.now())
        except DuplicateEvent:
            return

    def _plan_event(self, stage: StageRow, event: StageEvent) -> Plan | None:
        claimed = event.detail.get("right_number")
        if claimed is not None and claimed != stage.right_number:
            return None  # observed under a write right the stage no longer holds: stale
        kind, state = event.kind, stage.state
        if kind in PAUSE_KINDS:
            return pause_plan(stage, kind.value, self.clock.now()) if state is S.RUNNING else None
        if kind in UNCONFIRMED_KINDS:
            live = state in (S.RUNNING, S.PAUSED, S.MANUAL)
            return recovery_plan(stage, kind.value) if live else None
        if kind is K.END_CONDITION_MET:
            running = state is S.RUNNING and not stage.end_pending
            return Plan(S.RUNNING, kind.value, updates={"end_pending": True}) if running else None
        if kind is K.END_ACTIONS:
            return end_actions_plan(stage, event)
        if kind is K.MAX_WAIT_EXPIRED and state is S.PAUSED:
            return expiry_plan(S.STOPPED if self._sheet(stage).on_expiry == "stop" else S.PAUSED)
        return None
