"""Devices by hand (design 2026-12-07, 5.1): the lock holder's hand session on an idle greenhouse.

On an idle greenhouse (no stage started since its last release) the holder takes the devices by
hand: the server grants a HAND write right bound to the operator for light, exhaust, fan and pump,
and holds idle care back (its right handed back, none granted) until the session ends. A session
ends by hand back, by the greenhouse's release, or on the runtime tick once its right is no longer
valid (a restart revokes every right: reason ``right_lost``). Nothing is written back when a
session ends: the device stays as the operator set it until idle care aligns it again.
"""

import asyncio
from collections.abc import Callable
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.ids import new_id
from growbridge.archive.models import Channel, Model, RightKind
from growbridge.config import Greenhouse
from growbridge.ports import Actor, ControlPort, RightScope
from growbridge.workflow import device_test_denials
from growbridge.workflow import hand_denials as denials
from growbridge.workflow.access import Access
from growbridge.workflow.idle import IdleCare
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.states import STAGE_TERMINAL
from growbridge.workflow.store import WorkflowStore

NAMESPACE = "hand_controls"
STEPS = (
    "CREATE TABLE hand_controls(session_id TEXT PRIMARY KEY, greenhouse_id TEXT NOT NULL,"
    " device_id TEXT NOT NULL, operator TEXT NOT NULL, right_number INTEGER NOT NULL,"
    " started_at REAL NOT NULL, ended_at REAL, end_reason TEXT, ended_by TEXT)",
    "CREATE TABLE hand_control_actions(session_id TEXT NOT NULL, request_id TEXT NOT NULL,"
    " at REAL NOT NULL, PRIMARY KEY (session_id, request_id))",
)
CHANNELS = (Channel.LIGHT, Channel.EXHAUST, Channel.FAN, Channel.PUMP)
HANDOVER = "hand control"
SYSTEM = "system"  # the lock log's actor when the runtime ends a session (right_lost)


class HandSession(Model):
    session_id: str
    greenhouse_id: str
    device_id: str
    operator: str
    right_number: int
    started_at: float
    ended_at: float | None = None
    end_reason: str | None = None  # hand_back, release, right_lost
    ended_by: str | None = None


class HandControl:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        control: ControlPort,
        locks: GreenhouseLocks,
        access: Access,
        store: WorkflowStore,
        idle: IdleCare | None,
    ):
        self.db, self.clock, self.control = db, clock, control
        self.locks, self.access, self.store, self.idle = locks, access, store, idle
        # bound at assembly (runtime_access): the device tests and the executor's protections
        self.tests: Any = None
        self.protected: Callable[[], frozenset[Channel]] = frozenset
        self._lock = asyncio.Lock()  # one take, hand back or end at a time
        db.migrate(NAMESPACE, STEPS)

    # --- reading -------------------------------------------------------------------------------

    def open_session(self, device_id: str) -> HandSession | None:
        row = self.db.one(
            "SELECT * FROM hand_controls WHERE device_id = ? AND ended_at IS NULL"
            " ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (device_id,),
        )
        return None if row is None else HandSession.model_validate(dict(row))

    def record(self, session_id: str) -> HandSession | None:
        row = self.db.one("SELECT * FROM hand_controls WHERE session_id = ?", (session_id,))
        return None if row is None else HandSession.model_validate(dict(row))

    # --- checks (every refusal comes before anything is written or stored) ---------------------

    def check_house(self, greenhouse_id: str, actor: Actor) -> Greenhouse:
        """The caller holds the greenhouse and this server drives its device."""
        house = self.locks.greenhouse(greenhouse_id)
        if self.locks.holder_of_device(house.device_id) != actor.id:
            raise device_test_denials.not_held(greenhouse_id)
        if house.device_id != self.access.local_device:
            raise denials.not_local(greenhouse_id)
        return house

    def check_idle(self, house: Greenhouse) -> None:
        """No stage since the last release, none starting, and no device test open."""
        last = self.store.last_started_on(house.device_id)
        if last is not None and not last.care_released:
            if last.state not in STAGE_TERMINAL:
                raise denials.stage_running(house.id, last.stage_id)
            raise denials.not_idle(house.id)
        if self.idle is not None and self.idle.stage_starting:
            raise denials.not_idle(house.id)
        if self.tests is None:
            return
        running = self.tests.running(house.device_id)
        if running is not None:
            raise device_test_denials.running(house.id, running.channel.value)
        unsettled = self.tests.unsettled(house.device_id)
        if unsettled is not None:
            raise device_test_denials.unsettled(house.id, unsettled.test_id)

    # --- sessions ------------------------------------------------------------------------------

    async def take(self, greenhouse_id: str, actor: Actor) -> HandSession:
        """Open a hand session, or return the caller's open one."""
        async with self._lock:
            house = self.check_house(greenhouse_id, actor)
            self.check_idle(house)
            current = self.open_session(house.device_id)
            if current is not None:
                if current.operator == actor.id:
                    return current
                raise denials.taken(greenhouse_id)
            return await self._open(house, actor)

    async def back(self, greenhouse_id: str, actor: Actor) -> HandSession:
        async with self._lock:
            house = self.locks.greenhouse(greenhouse_id)
            if self.locks.holder_of_device(house.device_id) != actor.id:
                raise device_test_denials.not_held(greenhouse_id)
            session = self.open_session(house.device_id)
            if session is None or session.operator != actor.id:
                raise denials.not_taken(greenhouse_id)
            return await self._end(session, "hand_back", actor.id)

    async def end_for_release(self, device_id: str, actor_id: str) -> None:
        """A greenhouse release (the holder's or an administrator's) hands the session back."""
        async with self._lock:
            session = self.open_session(device_id)
            if session is not None:
                await self._end(session, "release", actor_id)

    async def resume(self) -> None:
        """Each runtime tick: a session whose right is no longer valid ends (``right_lost``)."""
        async with self._lock:
            rows = self.db.query("SELECT * FROM hand_controls WHERE ended_at IS NULL")
            for row in rows:
                session = HandSession.model_validate(dict(row))
                if not self._valid(session.right_number):
                    await self._end(session, "right_lost", None, hand_over=False)

    async def _open(self, house: Greenhouse, actor: Actor) -> HandSession:
        if self.idle is not None:
            await self.idle.hold()
        scope = RightScope(device_id=house.device_id, channels=CHANNELS)
        try:
            right = self.control.grant(RightKind.HAND, scope, actor.id)
        except BaseException:
            self._unhold()
            raise
        session = HandSession(
            session_id=new_id("hand"),
            greenhouse_id=house.id,
            device_id=house.device_id,
            operator=actor.id,
            right_number=right,
            started_at=self.clock.now(),
        )
        try:
            self._store(session)
        except BaseException:
            await self.control.handover(right, HANDOVER)
            self._unhold()
            raise
        return session

    def _store(self, session: HandSession) -> None:
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO hand_controls(session_id, greenhouse_id, device_id, operator,"
                " right_number, started_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session.session_id,
                    session.greenhouse_id,
                    session.device_id,
                    session.operator,
                    session.right_number,
                    session.started_at,
                ),
            )
            self.locks.note_event(session.greenhouse_id, "hand", session.operator, "")

    async def _end(
        self, session: HandSession, reason: str, by: str | None, *, hand_over: bool = True
    ) -> HandSession:
        if hand_over:
            await self.control.handover(session.right_number, HANDOVER)
        with self.db.transaction():
            self.db.execute(
                "UPDATE hand_controls SET ended_at = ?, end_reason = ?, ended_by = ?"
                " WHERE session_id = ?",
                (self.clock.now(), reason, by, session.session_id),
            )
            self.locks.note_event(session.greenhouse_id, "hand_back", by or SYSTEM, reason)
        self._unhold()
        return self.record(session.session_id) or session

    def _unhold(self) -> None:
        if self.idle is not None:
            self.idle.unhold()

    def _valid(self, number: int) -> bool:
        right = self.control.right(number)
        if right is None or right.revoked_at is not None:
            return False
        return right.recovery_number == self.control.recovery_number()
