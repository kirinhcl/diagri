"""How the executor submits one write and reports one stage event, and what a tick leaves behind.

``ExecutorEngine`` inherits ``WritesAndReports``; its methods read and update the engine's state.
"""

import logging
from typing import Literal

from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    Model,
    RightKind,
    RuleAction,
)
from growbridge.ports import ActionRequest, Denied, StageEvent, StageRuntime
from growbridge.ports import StageEventKind as Kind
from growbridge.workflow.states import StageState

WriteKind = Literal["experiment_action", "care", "protection"]
RETRYABLE = (ActionState.FAILED, ActionState.VOID)
MAX_FAILED_WRITES = 3  # consecutive failed readbacks per channel before the executor gives up


class WriteRefusal(Model):
    """One write the executor wanted to make and did not get through."""

    stage_id: str | None
    channel: Channel
    code: str
    cause: str
    reason: str | None = None  # the denial's finer reason, e.g. ``unknown_result``


class TickReport(Model):
    at: float
    writes: tuple[str, ...] = ()  # request ids of writes sent in this tick
    reported: tuple[Kind, ...] = ()  # stage events handed to the workflow service
    denied: tuple[str, ...] = ()  # writes that were refused or held back, with the reason
    gap_seconds: float | None = None  # a link outage that ended in this tick
    refusals: tuple[WriteRefusal, ...] = ()  # structured form of the refused writes
    written: tuple[tuple[str | None, Channel], ...] = ()  # stage and channel written this tick


class _Tick:
    def __init__(self) -> None:
        self.writes: list[str] = []
        self.reported: list[Kind] = []
        self.denied: list[str] = []
        self.refusals: list[WriteRefusal] = []
        self.written: list[tuple[str | None, Channel]] = []
        self.gap: float | None = None
        self.unread = False  # the stage could not be read: ``stage`` is None, but not "no stage"
        self.failed: Exception | None = None

    def fail(self, message: str, error: Exception) -> None:
        """Log a failure and keep the first: it is raised once the protection rules have run."""
        log.exception(message)
        self.failed = self.failed or error


log = logging.getLogger("growbridge.executor.engine")  # a tick's failures: the engine's log


class WritesAndReports:
    async def _write(
        self,
        tick: _Tick,
        stage: StageRuntime | None,
        right: int | None,
        kind: WriteKind,
        action: RuleAction,
        cause: str,
        slot: str,
    ) -> ActionRecord | None:
        """Submit one deterministic write; ``None`` when it was refused or held back."""
        if right is None:
            return None
        if action.channel is Channel.PUMP and action.level != 0:
            tick.denied.append(f"{cause}: the executor never switches the pump on")
            return None
        if self._allow is not None and not self._allow(kind):
            tick.denied.append(f"{cause}: storage guard blocks {kind}")
            self._refused(tick, stage, action, "storage_guard", cause)
            return None
        if kind != "protection" and self._failed.get(action.channel, 0) >= MAX_FAILED_WRITES:
            tick.denied.append(
                f"{cause}: readback keeps failing; left alone until the phase changes"
            )
            self._refused(tick, stage, action, "readback_failing", cause)
            return None
        owner = "device" if stage is None else f"{stage.stage_id}.v{stage.run_sheet.version}"
        base = f"{owner}:{cause}:{action.channel.value}:{action.level}:{slot}"
        request_id, replaced = self._free_id(base)
        request = ActionRequest(
            request_id=request_id,
            right_number=right,
            channel=action.channel,
            level=action.level,
            trigger=cause,
            experiment_id=None if stage is None else stage.experiment_id,
            stage_id=None if stage is None else stage.stage_id,
            supersedes=replaced,
        )
        try:
            record = await self.control.submit(request)
        except Denied as error:
            tick.denied.append(f"{request_id}: {error.code}")
            self._refused(tick, stage, action, error.code, cause, error.reason)
            return None
        tick.writes.append(request_id)  # the id was unused, so this call created the receipt
        await self._note_outcome(tick, stage, action, record)
        if record.state not in RETRYABLE:
            tick.written.append((None if stage is None else stage.stage_id, action.channel))
        return record

    @staticmethod
    def _refused(
        tick: _Tick,
        stage: StageRuntime | None,
        action: RuleAction,
        code: str,
        cause: str,
        reason: str | None = None,
    ) -> None:
        stage_id = None if stage is None else stage.stage_id
        refusal = WriteRefusal(
            stage_id=stage_id, channel=action.channel, code=code, cause=cause, reason=reason
        )
        tick.refusals.append(refusal)

    async def _note_outcome(
        self, tick: _Tick, stage: StageRuntime | None, action: RuleAction, record: ActionRecord
    ) -> None:
        """Baseline a confirmed level; count failed readbacks and give up after a few. A failed
        protection write the stage could not be told of is not counted, so the next is reported."""
        channel = action.channel
        if channel is Channel.PUMP and record.state is not ActionState.CONFIRMED:
            self._pump_off.forget()  # a pump-off just failed: the interlock's goes out next tick
        if record.state is ActionState.CONFIRMED and record.confirmed_level == action.level:
            self._applied = {**self._applied, channel: action.level}
            self._failed = {k: v for k, v in self._failed.items() if k is not channel}
        elif record.state is ActionState.FAILED:
            count = self._failed.get(channel, 0) + 1
            if tick.unread and count >= MAX_FAILED_WRITES:
                return
            before, self._failed = self._failed, {**self._failed, channel: count}
            if count >= MAX_FAILED_WRITES and stage is not None:
                detail = {"channel": channel.value, "level": action.level, "failed": count}
                try:
                    await self._report(tick, stage, Kind.EXTERNAL_CHANGE, "stuck", detail)
                except Exception as error:
                    if record.right_kind is not RightKind.PROTECTION:
                        raise
                    self._failed = before
                    tick.fail("a channel that takes no write could not be reported", error)

    def _free_id(self, base: str) -> tuple[str, str | None]:
        """The first unused id for this target, derived from the ledger, not from memory.

        Earlier receipts (also from before a restart) are never answered as if they were a new
        write; a failed or voided latest attempt is superseded.
        """
        replaced, generation = None, 0
        while (found := self.control.receipt(request_id := f"{base}.g{generation}")) is not None:
            replaced = request_id if found.state in RETRYABLE else None
            generation += 1
        return request_id, replaced

    async def _report(
        self,
        tick: _Tick,
        stage: StageRuntime,
        kind: Kind,
        key: str,
        detail: dict | None = None,
    ) -> None:
        """Report once per phase: the same event id advances the stage at most once."""
        event_id = f"{kind.value}:{stage.stage_id}:{key}:{int(self._phase_mono * 1000)}"
        if event_id in self._sent:
            return
        detail = dict(detail or {})
        if stage.state is StageState.RUNNING:
            detail["right_number"] = stage.right_number  # lets the workflow drop stale events
        event = StageEvent(
            event_id=event_id,
            kind=kind,
            stage_id=stage.stage_id,
            at=self.clock.now(),
            detail=detail,
        )
        await self.stages.report(event)
        self._sent = self._sent | {event_id}
        tick.reported.append(kind)
