"""What the workflow service does while another program holds the workflow database's write lock.

Nothing waits for that lock (``Database.never_wait``): the pump's switch-off runs on the same event
loop. Whatever is about to change a stage asks for the lock before it hands back or grants a write
right (``_require_writable``), so a refusal leaves the rights and the stage as they were. A person
presses again; the executor and the frozen-reading check report again while the cause lasts.

Two kinds of records have nobody who would repeat them. They stay in memory, and the runtime's
recovery step stores them once the lock is over (``catch_up``):

- system interventions, such as the pump watchdog's, with the time they happened;
- the stage events whose reporter says them only once (``said_once``), which pause the stage then,
  or are recorded as dropped when it runs under another write right by then.

A crash forgets both; the log names what a stop could not store. Only a lock keeps anything here:
any other error is raised as before.

``LateRecords`` is a mixin of ``WorkflowService``.
"""

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database, is_busy
from growbridge.ports import StageEvent, StageEventKind
from growbridge.workflow.store import Plan, StageRow, WorkflowStore

log = logging.getLogger(__name__)


def require_writable(db: Database) -> None:
    """Raises the lock's own error (``is_busy``) while another program holds ``db``. Whoever hands
    a write right back and then records it here calls this directly before the hand-over."""
    with db.transaction():
        pass


@dataclass
class Late:
    """What waits for the lock, oldest first."""

    interventions: list[dict[str, Any]] = field(default_factory=list)
    events: dict[str, StageEvent] = field(default_factory=dict)  # by event id


def said_once(event: StageEvent) -> bool:
    """Whether the reporter of ``event`` would not report it again: an alert rule when it fires,
    and the executor when it gives up a channel (``failed`` writes). The frozen-reading check
    names its ``period`` and repeats itself, as the executor does with everything else."""
    if event.kind is StageEventKind.ALERT_PAUSE:
        return "period" not in event.detail
    return event.kind is StageEventKind.EXTERNAL_CHANGE and "failed" in event.detail


class LateRecords:
    db: Database
    store: WorkflowStore
    clock: Clock
    late: Late
    _unsent: list[dict]
    _hand_on_interventions: Callable[[], None]
    _take: Callable[[StageEvent], Awaitable[None]]
    _plan_event: Callable[[StageRow, StageEvent], Plan | None]
    _drop: Callable[[StageEvent, StageRow], None]
    _commit: Callable[[StageRow, Plan, StageEvent | None, dict[str, int]], StageRow]

    def _require_writable(self) -> None:
        require_writable(self.db)

    # --- system interventions ------------------------------------------------------------------

    def record_intervention(self, stage_id: str, kind: str, detail: dict[str, Any]) -> None:
        """A system intervention (no operator), e.g. the pump watchdog's; handed on after commit.
        During a lock it is kept in memory and nothing is raised."""
        json.dumps(detail)  # one that can never be stored is refused now, not kept
        item = {
            "experiment_id": self.store.stage(stage_id).experiment_id,
            "stage_id": stage_id,
            "at": self.clock.now(),
            "kind": kind,
            "operator": None,
            "detail": detail,
        }
        self.late.interventions.append(item)
        try:
            self._store_interventions()
        except Exception as error:
            if is_busy(error):
                log.warning("the %s intervention of stage %s waits in memory", kind, stage_id)
                return
            self.late.interventions.pop()
            raise

    def _store_interventions(self) -> None:
        """All that wait, in one transaction, then hand them on."""
        waiting = self.late.interventions
        if not waiting:
            return
        names = ("experiment_id", "stage_id", "at", "kind", "operator", "detail")
        with self.db.transaction():
            for item in waiting:
                self.store.add_intervention(*(item[name] for name in names))
        self._unsent.extend(waiting)
        waiting.clear()
        self._hand_on_interventions()

    # --- stage events --------------------------------------------------------------------------

    def _keep_event(self, event: StageEvent) -> None:
        """Keep it with the write right it was seen under (0: none), so that it never pauses a
        stage a person has started or resumed since."""
        stage = self.store.stage(event.stage_id)
        detail = {"right_number": stage.right_number or 0, **event.detail}
        self.late.events.setdefault(event.event_id, event.model_copy(update={"detail": detail}))
        log.warning("the %s event of stage %s waits in memory", event.kind.value, event.stage_id)

    # --- afterwards ----------------------------------------------------------------------------

    async def catch_up(self) -> None:
        """Each runtime tick: store what waits, unless the lock still lasts. Each item is tried on
        its own, so one that fails holds up no other; the first error is raised at the end."""
        failed: Exception | None = None
        try:
            self._store_interventions()
        except Exception as error:
            if is_busy(error):
                return
            failed = error
        for event in tuple(self.late.events.values()):
            try:
                await self._take(event)
            except Exception as error:
                if is_busy(error):
                    break
                failed = failed or error
                continue
            self.late.events.pop(event.event_id, None)
        if failed is not None:
            raise failed

    def _waits_in_memory(self, stage_id: str) -> bool:
        """Whether an event of the stage has yet to be stored: until then the database does not
        show that a person has to look at it, so the stage does not resume by itself."""
        return any(event.stage_id == stage_id for event in self.late.events.values())

    def close_late(self) -> None:
        """The last try before the process stops; it never raises."""
        try:
            self._store_interventions()
        except Exception as error:
            log.error("the interventions kept in memory are lost: %s", type(error).__name__)
        for event in tuple(self.late.events.values()):
            try:
                self._store_at_stop(event)
            except Exception as error:
                log.error("a stage event kept in memory is lost: %s", type(error).__name__)
                continue
            self.late.events.pop(event.event_id, None)
        lost = [(item["kind"], item["stage_id"], item["at"]) for item in self.late.interventions]
        lost += [(e.kind.value, e.stage_id, e.at) for e in self.late.events.values()]
        for kind, stage_id, at in lost:
            log.error("%s of stage %s at %.0f was not stored", kind, stage_id, at)

    def _store_at_stop(self, event: StageEvent) -> None:
        """Pause the stage in the records alone, so that the next process does not resume it by
        itself: nothing is sent any more, and its start voids every write right."""
        stage = self.store.stage(event.stage_id)
        if self.store.event_seen(event.event_id):
            return
        plan = self._plan_event(stage, event)
        if plan is None:
            self._drop(event, stage)
        else:
            self._commit(stage, replace(plan, handover=()), event, {})
