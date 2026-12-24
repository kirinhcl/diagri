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
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database, is_busy
from growbridge.ports import StageEvent, StageEventKind
from growbridge.workflow.store import WorkflowStore

log = logging.getLogger(__name__)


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

    def _require_writable(self) -> None:
        """Raises the lock's own error (``is_busy``) while another program holds the database."""
        with self.db.transaction():
            pass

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
        """Each runtime tick: store what waits, unless the lock still lasts."""
        try:
            self._store_interventions()
            for event in tuple(self.late.events.values()):
                await self._take(event)
                self.late.events.pop(event.event_id, None)
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise

    def close_late(self) -> None:
        """The last try before the process stops; it never raises. An event is not tried: the next
        start checks every live stage anyway."""
        try:
            self._store_interventions()
        except Exception as error:
            log.error("the interventions kept in memory are lost: %s", type(error).__name__)
        lost = [(item["kind"], item["stage_id"], item["at"]) for item in self.late.interventions]
        lost += [(e.kind.value, e.stage_id, e.at) for e in self.late.events.values()]
        for kind, stage_id, at in lost:
            log.error("%s of stage %s at %.0f was not stored", kind, stage_id, at)
