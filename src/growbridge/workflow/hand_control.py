"""Devices by hand (design 2026-12-07, 5.1): the lock holder's hand session on an idle greenhouse.

On an idle greenhouse (no stage started since its last release) the holder takes the devices by
hand: the server grants a HAND write right bound to the operator for light, exhaust, fan and pump,
and holds idle care back (its right handed back, none granted) until the session ends. A session
ends by hand back, by the greenhouse's release, or on the runtime tick once its right is no longer
valid (a restart revokes every right: reason ``right_lost``). Nothing is written back when a
session ends: the device stays as the operator set it until idle care aligns it again.

Switching the pump off needs no session: ``operator_pump_off.py``.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.ids import new_id
from growbridge.archive.models import ActionRecord, Channel, Model, RightKind
from growbridge.config import Greenhouse
from growbridge.control.outlet_roles import switchable
from growbridge.control.rights import not_switchable, persons_pump_off_record
from growbridge.ports import ActionRequest, Actor, ControlPort, Denied, RightScope
from growbridge.workflow import device_test_denials
from growbridge.workflow import hand_denials as denials
from growbridge.workflow.access import Access
from growbridge.workflow.idle import IdleCare
from growbridge.workflow.late_interventions import require_writable
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.service_rounds import withdraw
from growbridge.workflow.states import STAGE_TERMINAL, StageState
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
RECENT = 20


class WriteContext(NamedTuple):
    """What a write of the caller goes under: the stage they took over, or their hand session."""

    right: int
    trigger: str  # hand:<session_id> or manual; a note follows as ": <note>"
    stage_id: str | None
    experiment_id: str | None
    session_id: str | None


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
        *,
        control_for: Callable[[str], ControlPort] | None = None,
        idle_for: Callable[[str], IdleCare | None] | None = None,
    ):
        self.db, self.clock, self.control = db, clock, control
        self.locks, self.access, self.store, self.idle = locks, access, store, idle
        self._control_for = control_for
        self._idle_for = idle_for
        # bound at assembly (runtime_access): the device tests and the executor's protections
        self.tests: Any = None
        self.protected: Callable[[], frozenset[Channel]] = frozenset
        self.protected_for: Callable[[str], frozenset[Channel]] | None = None
        self._lock = asyncio.Lock()  # one take, hand back or end at a time
        self._taking: dict[str, str] = {}  # device id -> greenhouse id of a take in progress
        db.migrate(NAMESPACE, STEPS)

    def _control(self, device_id: str) -> ControlPort:
        return self.control if self._control_for is None else self._control_for(device_id)

    def _idle(self, device_id: str) -> IdleCare | None:
        return self.idle if self._idle_for is None else self._idle_for(device_id)

    def _protected(self, device_id: str) -> frozenset[Channel]:
        return self.protected() if self.protected_for is None else self.protected_for(device_id)

    def protected_channels(self, device_id: str) -> frozenset[Channel]:
        """Protected channels currently held by a protection rule on ``device_id``."""
        return self._protected(device_id)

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

    def rights_in_use(self, device_id: str | None = None) -> tuple[int, ...]:
        """The write rights of the open sessions (``settle_rights.py``)."""
        if device_id is None:
            rows = self.db.query("SELECT right_number FROM hand_controls WHERE ended_at IS NULL")
        else:
            rows = self.db.query(
                "SELECT right_number FROM hand_controls WHERE ended_at IS NULL AND device_id = ?",
                (device_id,),
            )
        return tuple(row["right_number"] for row in rows)

    # --- checks (every refusal comes before anything is written or stored) ---------------------

    def check_house(self, greenhouse_id: str, actor: Actor) -> Greenhouse:
        """The caller holds the greenhouse and this server drives its device."""
        house = self.locks.greenhouse(greenhouse_id)
        if self.locks.holder_of_device(house.device_id) != actor.id:
            raise device_test_denials.not_held(greenhouse_id)
        if not self.access.is_local(house.device_id):
            raise denials.not_local(greenhouse_id)
        return house

    def check_idle(self, house: Greenhouse) -> None:
        """No stage since the last release, none starting, and no device test open."""
        last = self.store.last_started_on(house.device_id)
        if last is not None and not last.care_released:
            if last.state not in STAGE_TERMINAL:
                raise denials.stage_running(house.id, last.stage_id)
            raise denials.not_idle(house.id)
        idle = self._idle(house.device_id)
        if idle is not None and idle.stage_starting:
            raise denials.not_idle(house.id)
        if self.tests is None:
            return
        running = self.tests.running(house.device_id)
        if running is not None:
            raise device_test_denials.running(house.id, running.channel.value)
        unsettled = self.tests.unsettled(house.device_id)
        if unsettled is not None:
            raise device_test_denials.unsettled(house.id, unsettled.test_id)

    def check_free(self, device_id: str) -> None:
        """A stage start or a device test: refused while a session is open or being taken (the
        take awaits the idle hand-over before its session is stored)."""
        session = self.open_session(device_id)
        if session is not None:
            raise denials.hand_open(session.greenhouse_id)
        if device_id in self._taking:
            raise denials.hand_open(self._taking[device_id])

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
            self._taking[house.device_id] = house.id
            try:
                return await self._open(house, actor)
            finally:
                self._taking.pop(house.device_id, None)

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
                if not self._valid(session.device_id, session.right_number):
                    await self._end(session, "right_lost", None, hand_over=False)

    # --- writes (design 5.1, 5.6) --------------------------------------------------------------

    def context(self, greenhouse_id: str, actor: Actor) -> WriteContext:
        """The stage the caller took over on this device, else the caller's open session; the
        refusal otherwise (design 5.2)."""
        house = self.check_house(greenhouse_id, actor)
        stage = self.store.last_started_on(house.device_id)
        if (
            stage is not None
            and stage.state is StageState.MANUAL
            and stage.manual_operator == actor.id
            and stage.manual_right is not None
        ):
            return WriteContext(
                stage.manual_right, "manual", stage.stage_id, stage.experiment_id, None
            )
        self.check_idle(house)
        session = self.open_session(house.device_id)
        if session is None:
            raise denials.not_taken(greenhouse_id)
        if session.operator != actor.id:
            raise denials.taken(greenhouse_id)
        trigger = f"hand:{session.session_id}"
        return WriteContext(session.right_number, trigger, None, None, session.session_id)

    def refusal(self, greenhouse_id: str, actor: Actor) -> Denied | None:
        try:
            self.context(greenhouse_id, actor)
        except Denied as error:
            return error
        return None

    async def set_level(
        self,
        greenhouse_id: str,
        channel: Channel,
        level: int,
        request_id: str,
        note: str,
        actor: Actor,
    ) -> ActionRecord:
        context, control = self._writable(greenhouse_id, channel, actor)
        request = self._request(context, request_id, channel, level, note, actor)
        return await self._write(context, control, request, lambda: control.submit(request))

    async def switch_outlet(
        self,
        greenhouse_id: str,
        number: int,
        on: bool,
        request_id: str,
        note: str,
        actor: Actor,
    ) -> ActionRecord:
        house = self.check_house(greenhouse_id, actor)
        control = self._control(house.device_id)
        capabilities = control.capabilities()
        role = switchable(capabilities, number)
        if role is None or role.channel is None:
            raise not_switchable(capabilities, number)
        context, control = self._writable(greenhouse_id, role.channel, actor)
        level = 1 if on else 0
        request = self._request(context, request_id, role.channel, level, note, actor, number)
        return await self._write(context, control, request, lambda: control.submit(request))

    async def run_pump(
        self, greenhouse_id: str, seconds: float, request_id: str, note: str, actor: Actor
    ) -> ActionRecord:
        context, control = self._writable(greenhouse_id, Channel.PUMP, actor)
        request = self._request(context, request_id, Channel.PUMP, 1, note, actor)
        return await self._write(
            context, control, request, lambda: control.irrigate(request, seconds)
        )

    def recent_actions(self, session_id: str, limit: int = RECENT) -> list[ActionRecord]:
        """The session's writes, newest first, as the control ledger has them now. A request id
        is the caller's choice, so only a record under the session's right and trigger shows."""
        session = self.record(session_id)
        if session is None:
            return []
        control = self._control(session.device_id)
        rows = self.db.query(
            "SELECT request_id FROM hand_control_actions WHERE session_id = ?"
            " ORDER BY at DESC, rowid DESC LIMIT ?",
            (session_id, limit),
        )
        found = (control.receipt(row["request_id"]) for row in rows)
        return [record for record in found if record is not None and _own(session, record)]

    def _writable(
        self, greenhouse_id: str, channel: Channel, actor: Actor
    ) -> tuple[WriteContext, ControlPort]:
        house = self.locks.greenhouse(greenhouse_id)
        context = self.context(greenhouse_id, actor)
        if channel in self._protected(house.device_id):
            raise denials.protected(greenhouse_id, channel.value)
        return context, self._control(house.device_id)

    def _request(
        self,
        context: WriteContext,
        request_id: str,
        channel: Channel,
        level: int,
        note: str,
        actor: Actor,
        outlet: int | None = None,
    ) -> ActionRequest:
        note = note.strip()
        return ActionRequest(
            request_id=request_id,
            right_number=context.right,
            channel=channel,
            level=level,
            trigger=f"{context.trigger}: {note}" if note else context.trigger,
            experiment_id=context.experiment_id,
            stage_id=context.stage_id,
            operator=actor.id,
            outlet=outlet,
        )

    async def _write(
        self,
        context: WriteContext,
        control: ControlPort,
        request: ActionRequest,
        send: Callable[[], Awaitable[ActionRecord]],
    ) -> ActionRecord:
        """A session's write is linked to it before it is sent, so a write cut off by a lost
        connection still shows; a refusal that stored nothing under the session's right removes
        the link again."""
        if context.session_id is None:
            return await send()
        linked = self.link(context.session_id, request.request_id)
        try:
            return await send()
        except Denied:
            stored = control.receipt(request.request_id)
            if linked and (stored is None or stored.right_number != context.right):
                self.unlink(context.session_id, request.request_id)
            raise

    def unlink(self, session_id: str, request_id: str) -> None:
        self.db.execute(
            "DELETE FROM hand_control_actions WHERE session_id = ? AND request_id = ?",
            (session_id, request_id),
        )

    def link(self, session_id: str, request_id: str) -> bool:
        """Whether this call added the link (a repeated request id is already linked)."""
        known = self.db.one(
            "SELECT 1 FROM hand_control_actions WHERE session_id = ? AND request_id = ?",
            (session_id, request_id),
        )
        if known is not None:
            return False
        self.db.execute(
            "INSERT INTO hand_control_actions(session_id, request_id, at) VALUES (?, ?, ?)",
            (session_id, request_id, self.clock.now()),
        )
        return True

    async def _open(self, house: Greenhouse, actor: Actor) -> HandSession:
        require_writable(self.db)  # idle care keeps its right when no session can be stored
        control = self._control(house.device_id)
        idle = self._idle(house.device_id)
        if idle is not None:
            await idle.hold()
        scope = RightScope(device_id=house.device_id, channels=CHANNELS)
        try:
            require_writable(self.db)  # again: the hand-over waited
            right = control.grant(RightKind.HAND, scope, actor.id)
        except BaseException:
            self._unhold(house.device_id)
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
            try:  # logged when it fails: the caller gets the first error
                await withdraw(control, (right,), HANDOVER)
            finally:
                self._unhold(house.device_id)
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
            require_writable(self.db)  # a session that cannot be ended keeps its right
            await self._control(session.device_id).handover(session.right_number, HANDOVER)
        with self.db.transaction():
            self.db.execute(
                "UPDATE hand_controls SET ended_at = ?, end_reason = ?, ended_by = ?"
                " WHERE session_id = ?",
                (self.clock.now(), reason, by, session.session_id),
            )
            self.locks.note_event(session.greenhouse_id, "hand_back", by or SYSTEM, reason)
        self._unhold(session.device_id)
        return self.record(session.session_id) or session

    def _unhold(self, device_id: str | None = None) -> None:
        idle = self.idle if device_id is None else self._idle(device_id)
        if idle is not None:
            idle.unhold()

    def _valid(self, device_id: str, number: int) -> bool:
        control = self._control(device_id)
        right = control.right(number)
        if right is None or right.revoked_at is not None:
            return False
        return right.recovery_number == control.recovery_number()


def _own(session: HandSession, record: ActionRecord) -> bool:
    """A write of this session: its right, and its trigger with or without a note. A pump-off
    goes under no write right (``operator_pump_off.py``) and carries the trigger alone."""
    trigger = f"hand:{session.session_id}"
    named = record.trigger == trigger or record.trigger.startswith(f"{trigger}: ")
    return named and (
        record.right_number == session.right_number or persons_pump_off_record(record)
    )
