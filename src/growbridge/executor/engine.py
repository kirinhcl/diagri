"""Deterministic executor: each tick evaluates the approved run sheet and writes through control.

No model is involved. The engine decides from the run sheet, the safety config, the readings and
the clock, and every write goes through ``ControlPort.submit``; it has no call that can switch the
pump on (the only pump action is the dedicated switch-off interlock path).

Tick order (plan Task 12): interlock pump-off, protection rules, link accounting and the
disconnect decision, RUNNING (external change, timed actions, feedback rules, end condition, end
actions), care rules when the stage is not running or under takeover, and the longest-wait check
of a paused stage. A stage that changes state during a tick is acted on at the next tick. With no
current stage, the idle levels instead (design 2026-11-24), aligned like care rules.
"""

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Literal, NamedTuple

from growbridge.archive.clock import Clock
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    Model,
    RightKind,
    RuleAction,
    RunSheet,
)
from growbridge.executor.freshness import newest_valid, readings_fresh
from growbridge.executor.interlock import InterlockPumpOff
from growbridge.executor.outage import ClockTrust, LinkWatch, Outage, outage_reasons, total_seconds
from growbridge.executor.rules import (
    Decision,
    RuleState,
    evaluate_feedback,
    evaluate_protection,
    resolve,
)
from growbridge.executor.schedule import care_steps, due_action, slot_day
from growbridge.executor.watchdog import PumpWatchdog
from growbridge.ports import (
    ActionRequest,
    ControlPort,
    Denied,
    Difference,
    IdleRuntime,
    StageEvent,
    StagePort,
    StageRuntime,
)
from growbridge.ports import StageEventKind as Kind
from growbridge.workflow.states import StageState

WriteKind = Literal["experiment_action", "care", "protection"]
DEFAULT_MAX_GAP_SECONDS = 120.0  # continuity limit for protection when no stage is active
RETRYABLE = (ActionState.FAILED, ActionState.VOID)
MAX_FAILED_WRITES = 3  # consecutive failed readbacks per channel before the executor gives up
# A protection level the device has not shown since it was last written (its read-back failed or
# is unknown, or the state cannot be read) is re-sent at most this often per channel and level,
# counted from that write. It is the length of the shortest protection window (validity 20 s,
# duration 30 s): re-asserting once per window keeps the protection effective while a 1 Hz tick
# adds at most 120 records an hour for such a level. A level the device has shown is corrected
# at once whenever a read shows another one, and an attempt that never left the host is retried
# at once, up to MAX_FAILED_WRITES attempts in a row.
PROTECTION_RESEND_SECONDS = 30.0
NOT_SENT = "not_sent"  # the error code of a write that never left the host
SKIPPED_FOR_CARE = (StageState.RUNNING, StageState.MANUAL)
TRANSPORT_STATES = (StageState.RUNNING, StageState.PAUSED, StageState.MANUAL)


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


class _Sent(NamedTuple):
    """The last protection write of one level on one channel."""

    at: float  # monotonic time it was sent
    shown: bool  # the device has shown the level since: that write's read-back or a later read
    unsent: int = 0  # attempts in a row, ending with this one, that never left the host


def _sent(record: ActionRecord, level: int, last: _Sent | None, mono: float) -> _Sent:
    """What a protection write left behind: confirmed or not, and whether it left the host."""
    shown = record.state is ActionState.CONFIRMED and record.confirmed_level == level
    unsent = 0
    if record.error_code == NOT_SENT:
        unsent = 1 + (0 if last is None else last.unsent)
    return _Sent(at=mono, shown=shown, unsent=unsent)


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


log = logging.getLogger(__name__)


class ExecutorEngine:
    def __init__(
        self,
        control: ControlPort,
        stages: StagePort,
        clock: Clock,
        allow: Callable[[str], bool] | None = None,
        idle: Callable[[], IdleRuntime | None] | None = None,
    ):
        self.control = control
        self.stages = stages
        self.clock = clock
        self._allow = allow  # storage guard: "experiment_action", "care" or "protection"
        self._idle_source = idle  # the idle right and levels while there is no current stage
        self._trust = ClockTrust(clock)
        # stages the clock anomaly paused -> the stage right they were paused under
        self._clock_paused: dict[str, int | None] = {}
        self._link = LinkWatch(self._trust)
        self.watchdog = PumpWatchdog(control, stages, clock)
        self._pump_off = InterlockPumpOff(control, clock)
        self._lock = asyncio.Lock()
        self._beat: float | None = None
        self._gaps: tuple[float, ...] = ()
        self._applied: dict[Channel, int] = {}  # what this phase last confirmed on the device
        self._failed: dict[Channel, int] = {}  # consecutive failed readbacks in this phase
        self._unreadable_since: float | None = None  # monotonic start of a failing state read
        self._resent: dict[tuple[Channel, int], _Sent] = {}  # last protection write of a level
        self._feedback: dict[str, RuleState] = {}
        self._protection: dict[str, RuleState] = {}
        self._phase: tuple[object, ...] | None = None
        self._phase_mono = 0.0
        self._sent: frozenset[str] = frozenset()  # event ids already reported in this phase
        self._max_gap = DEFAULT_MAX_GAP_SECONDS  # as of the last tick that read the stage

    def heartbeat(self) -> float | None:
        """Monotonic time at which the last tick completed; ``None`` before the first."""
        return self._beat

    @property
    def gaps(self) -> tuple[float, ...]:
        """Seconds of every link outage that did not affect the run."""
        return self._gaps

    async def tick(self) -> TickReport:
        async with self._lock:
            tick = _Tick()
            await self._tick(tick)
            self._beat = self.clock.monotonic()
            return TickReport(
                at=self.clock.now(),
                writes=tuple(tick.writes),
                reported=tuple(tick.reported),
                denied=tuple(tick.denied),
                gap_seconds=tick.gap,
                refusals=tuple(tick.refusals),
                written=tuple(tick.written),
            )

    async def _tick(self, tick: _Tick) -> None:
        stage, now, mono, online = None, None, self.clock.monotonic(), False
        try:
            stage = self.stages.active_stage()
            self._clock_checked(stage)
            self._trust.observe()  # not without the stage: a new clock step must outlast the check
            now = self._trust.now()
            self._enter_phase(stage, mono)
            sampling = stage.run_sheet.sampling if stage else None
            self._max_gap = sampling.max_gap_seconds if sampling else DEFAULT_MAX_GAP_SECONDS
        except Exception as error:  # unknown: the last phase, its baseline and events stay
            tick.fail("the stage could not be read; only pump-off and protection run", error)
            stage, tick.unread = None, True
        link = None
        try:
            online = link = self.control.connected()
        except Exception as error:  # unknown: nothing is sent over it, and it is no outage
            tick.fail("the link state could not be read", error)
        self._link.observe(link, mono, stage)  # also when this tick fails
        await self._interlock(tick, stage)  # 1
        if online:
            try:
                await self.watchdog.step(stage)
            except Exception as error:  # the watchdog never blocks protection
                log.exception("pump watchdog step failed")
                self.watchdog.step_failed(error)
        if online:
            await self._protect(tick, stage, mono)  # 2
        if tick.failed is not None:  # no stage, care or idle write; the runtime alerts on it
            raise tick.failed
        if self._link.ended and await self._after_outage(tick, stage, online, now, mono):  # 3
            return
        if stage is None:
            await self._idle(tick, online)
            return
        if await self._transport_unconfirmed(tick, stage):
            pass  # no stage or care writes until the old write path is confirmed stopped
        elif stage.state is StageState.RUNNING and online:
            await self._run(tick, stage, now, mono)  # 4, 7
        elif online and stage.state not in SKIPPED_FOR_CARE:
            await self._care(tick, stage, now)  # 5
        if stage.state is StageState.PAUSED:
            await self._max_wait(tick, stage, now, mono)  # 6

    def _clock_checked(self, stage: StageRuntime | None) -> None:
        """Forget a clock step only when an operator has acknowledged it for the stage it paused.

        The workflow lets only an operator move a paused or manual stage back to RUNNING (resume,
        hand back); so a stage that the anomaly paused and that runs again under a different
        stage right has been looked at by an operator, who was told about the clock. A different
        stage that starts, or any stage the anomaly did not pause, proves nothing about the
        clock and leaves the suspicion in place. Called before the clock is observed, so a step
        since the last tick still counts (§7.7).
        """
        if not self._clock_paused or stage is None or stage.state is not StageState.RUNNING:
            return
        if stage.stage_id in self._clock_paused:
            if stage.right_number != self._clock_paused[stage.stage_id]:
                self._trust.accept()
                self._clock_paused = {}

    def _enter_phase(self, stage: StageRuntime | None, mono: float) -> None:
        """A new stage, state or stage write right restarts rule timing and the baseline.

        The external-change baseline is only valid under the right it was taken under; after a
        start, resume, handback or run-sheet switch the channels are first aligned and only then
        does the confirmed state become the new baseline.
        """
        key = self._phase_key(stage)
        if key == self._phase:
            return
        self._phase, self._phase_mono = key, mono
        self._applied, self._feedback, self._failed = {}, {}, {}
        self._unreadable_since = None
        self._sent = frozenset()

    def _phase_key(self, stage: StageRuntime | None) -> tuple[object, ...]:
        """A stage, its state and stage right; with no stage, the idle right (a new one after a
        restart or a refused start realigns the device)."""
        if stage is not None:
            return (stage.stage_id, stage.state, stage.right_number)
        idle = self._idle_runtime()
        return ("idle", None if idle is None else idle.right)

    def _idle_runtime(self) -> IdleRuntime | None:
        return None if self._idle_source is None else self._idle_source()

    async def _idle(self, tick: _Tick, online: bool) -> None:
        """No current stage: bring each idle channel to its level, skipping protected ones."""
        idle = self._idle_runtime()
        if not online or idle is None:
            return
        held = self._protected()
        for action in idle.levels:
            if action.channel in held or self._applied.get(action.channel) == action.level:
                continue
            cause = f"idle:{action.channel.value}"
            await self._write(tick, None, idle.right, "care", action, cause, str(idle.right))

    # --- 1. interlock -------------------------------------------------------------------------

    async def _interlock(self, tick: _Tick, stage: StageRuntime | None) -> None:
        """The pump-off, and the stage's report when it was not confirmed. A failure is kept, not
        raised, so that the protection rules run before the tick fails."""
        unconfirmed = False  # none sent, or the interlock not readable: says nothing
        try:
            if self._pump_off.due():
                unconfirmed = True  # also when the call raises
                unconfirmed = not await self._pump_off.send()
        except Exception as error:
            tick.fail("the interlock step failed; the next tick tries again", error)
        if unconfirmed and stage is not None:
            try:
                await self._report(tick, stage, Kind.PUMP_OFF_UNCONFIRMED, "interlock")
            except Exception as error:
                tick.fail("the unconfirmed pump-off could not be reported to the stage", error)

    # --- 2. protection ------------------------------------------------------------------------

    async def _protect(self, tick: _Tick, stage: StageRuntime | None, mono: float) -> None:
        safety, right = self.control.safety(), self.control.protection_right()
        if safety is None or right is None:
            return
        readings = {reading.sensor: reading for reading in self.control.readings()}
        # with the stage unread, the longer limit: a shorter one could restart a rule's timer
        gap = max(self._max_gap, DEFAULT_MAX_GAP_SECONDS) if tick.unread else self._max_gap
        for rule in safety.rules:
            try:
                old = self._protection.get(rule.id, RuleState())
                decision = evaluate_protection(rule, readings.get(rule.sensor), old, mono, gap)
                self._protection = {**self._protection, rule.id: decision.state}
                if decision.action is not None:
                    await self._hold_protection(tick, stage, right, rule.id, decision, mono)
            except Exception as error:  # one rule never holds back the others
                tick.fail(f"protection rule {rule.id} failed", error)
        held = {
            (rule.action.channel, rule.action.level)
            for rule in safety.rules
            if self._protection.get(rule.id, RuleState()).active
        }
        # a level no rule holds any more is forgotten: the first write of the next trip goes out
        self._resent = {key: sent for key, sent in self._resent.items() if key in held}

    async def _hold_protection(
        self,
        tick: _Tick,
        stage: StageRuntime | None,
        right: int,
        rule_id: str,
        decision: Decision,
        mono: float,
    ) -> None:
        """Keep the device at the rule's level. The first write goes out at once. Once the device
        has shown the level, it is read in every tick, across stage changes too, and a
        successful read showing another level is corrected at once. An attempt that never left
        the host is retried at once, up to ``MAX_FAILED_WRITES`` in a row. Any other re-send
        (read-back failed or unknown, state unreadable) waits ``PROTECTION_RESEND_SECONDS`` from
        the last write of the level on the channel."""
        action = decision.action
        assert action is not None
        channel, key = action.channel, (action.channel, action.level)
        last = self._resent.get(key)
        shown = last is not None and last.shown
        known = shown or self._applied.get(channel) == action.level  # worth reading back
        verified = await self._verified(action) if known else False
        if verified:
            if self._applied.get(channel) != action.level:  # after a stage change: confirmed
                self._applied = {**self._applied, channel: action.level}
            if last is not None and not shown:
                self._resent = {**self._resent, key: last._replace(shown=True)}
            return
        if last is not None and mono - last.at < PROTECTION_RESEND_SECONDS:
            changed = verified is False and shown  # a successful read shows another level
            if not changed and not 0 < last.unsent < MAX_FAILED_WRITES:
                return
        since = decision.state.since if decision.state.since is not None else mono
        slot = str(int(since * 1000))
        cause = f"protect:{rule_id}"
        record = await self._write(tick, stage, right, "protection", action, cause, slot)
        if record is None:
            return
        # this write moves the channel off its other protection levels: seeing one of them gone
        # is then no outside change to correct at once
        moved = {k: v._replace(shown=False) for k, v in self._resent.items() if k[0] is channel}
        self._resent = {**self._resent, **moved, key: _sent(record, action.level, last, mono)}

    def _protecting(self) -> dict[Channel, str]:
        """Each channel an active protection rule holds, with that rule's id. Timed schedules,
        care, feedback rules and end actions all leave these channels alone (spec 7.4)."""
        safety = self.control.safety()
        rules = () if safety is None else safety.rules
        active = (r for r in rules if self._protection.get(r.id, RuleState()).active)
        return {rule.action.channel: rule.id for rule in active}

    def protected_channels(self) -> frozenset[Channel]:
        """The channels an active protection rule holds now (read by device tests)."""
        return self._protected()

    def _protected(self) -> frozenset[Channel]:
        """The channels in ``_protecting``."""
        return frozenset(self._protecting())

    async def _verified(self, action: RuleAction) -> bool | None:
        """Does the device show the level now? ``None`` when the state cannot be read: that is
        not a confirmation, so the caller re-asserts the level (rate limited)."""
        try:
            return not await self.control.differences({action.channel: action.level})
        except Denied:
            return None

    # --- 3. link accounting -------------------------------------------------------------------

    async def _after_outage(
        self, tick: _Tick, stage: StageRuntime | None, online: bool, now: float | None, mono: float
    ) -> bool:
        """Handle every finished outage since the last good tick: one report, and True, when they
        affect the running stage, else each is a gap. If this fails, the next tick tries again;
        with the link down again a running stage waits for it, to compare the device."""
        affected: tuple[Outage, ...] = ()
        if stage is not None and stage.state is StageState.RUNNING:
            if not online:
                return False
            mine = self._link.ended_during(stage)
            if mine and await self._report_outages(tick, stage, mine, now, mono):
                affected = mine
        gaps = (outage.seconds for outage in self._link.ended if outage not in affected)
        self._gaps = (*self._gaps, *gaps)
        tick.gap = total_seconds(self._link.settle())
        return bool(affected)

    async def _report_outages(
        self,
        tick: _Tick,
        stage: StageRuntime,
        outages: Sequence[Outage],
        now: float | None,
        mono: float,
    ) -> bool:
        unsettled = bool(self.control.unsettled_actions())
        found = await self._differences()
        differs = found is None or bool(found)  # an unreadable state is not "no difference"
        reasons = outage_reasons(stage.run_sheet, outages, now, mono, unsettled, differs)
        if not reasons:
            return False
        detail = {"reasons": list(reasons), "seconds": total_seconds(outages)}
        detail["state_unreadable"] = found is None
        await self._report(tick, stage, Kind.DISCONNECT_AFFECTS, f"{outages[0].start_mono}", detail)
        return True

    async def _differences(self) -> tuple[Difference, ...] | None:
        """Differences to what was applied; ``None`` when the device state cannot be read.

        While an irrigation runs the pump is on by design (a planned one runs while the stage
        keeps running), so the pump is left out of the comparison until it is over."""
        expected = self._applied
        if self.control.irrigating():
            expected = {c: level for c, level in expected.items() if c is not Channel.PUMP}
        if not expected:
            return ()
        try:
            return await self.control.differences(expected)
        except Denied:
            return None

    async def _transport_unconfirmed(self, tick: _Tick, stage: StageRuntime) -> bool:
        if stage.state not in TRANSPORT_STATES or self.control.transport_stopped():
            return False
        await self._report(tick, stage, Kind.TRANSPORT_UNCONFIRMED, "transport")
        return True

    # --- 4. running stage ---------------------------------------------------------------------

    async def _run(self, tick: _Tick, stage: StageRuntime, now: float | None, mono: float) -> None:
        if await self._unknown(tick, stage):
            return
        if now is None or not self._trust.trusted:
            await self._report(tick, stage, Kind.CLOCK_ANOMALY, "clock")
            self._clock_paused = {**self._clock_paused, stage.stage_id: stage.right_number}
            return
        if await self._readings_stale(tick, stage, mono):
            return
        if await self._external_change(tick, stage, mono):
            return
        if not stage.end_pending:
            await self._experiment(tick, stage, now, mono)
            if await self._unknown(tick, stage):
                return
            if await self._end_condition(tick, stage, now):
                stage = self.stages.active_stage() or stage
        await self._finish(tick, stage)  # 7

    async def _unknown(self, tick: _Tick, stage: StageRuntime) -> bool:
        records = self.control.unsettled_actions()
        if not records:
            return False
        ids = sorted(record.request_id for record in records)
        await self._report(tick, stage, Kind.RESULT_UNKNOWN, ids[0], {"request_ids": ids})
        return True

    async def _readings_stale(self, tick: _Tick, stage: StageRuntime, mono: float) -> bool:
        """Connected, but no valid reading within the run sheet's gap limit (monotonic)."""
        readings = self.control.readings()
        if readings_fresh(readings, mono, stage.run_sheet.sampling.max_gap_seconds):
            return False
        newest = newest_valid(readings)
        key = "none" if newest is None else str(int(newest * 1000))  # one per occurrence
        await self._report(tick, stage, Kind.READINGS_STALE, key)
        return True

    async def _external_change(self, tick: _Tick, stage: StageRuntime, mono: float) -> bool:
        found = await self._differences()
        if found is None:
            return await self._state_unreadable(tick, stage, mono)
        self._unreadable_since = None
        if not found:
            return False
        detail = {"differences": [item.model_dump(mode="json") for item in found]}
        await self._report(tick, stage, Kind.EXTERNAL_CHANGE, "panel", detail)
        return True

    async def _state_unreadable(self, tick: _Tick, stage: StageRuntime, mono: float) -> bool:
        """Connected with fresh telemetry, but the state read-back fails. A short failure is
        tolerated; one that outlasts the run sheet's gap limit is reported like stale data."""
        if self._unreadable_since is None:
            self._unreadable_since = mono
        seconds = mono - self._unreadable_since
        if seconds <= stage.run_sheet.sampling.max_gap_seconds:
            return False
        key = f"state-unreadable:{int(self._unreadable_since * 1000)}"
        detail = {"reason": "state_unreadable", "seconds": seconds}
        await self._report(tick, stage, Kind.READINGS_STALE, key, detail)
        return True

    async def _experiment(self, tick: _Tick, stage: StageRuntime, now: float, mono: float) -> None:
        held = self._protected() | self._overridden(stage.run_sheet)
        await self._align(tick, stage, now, held, care=False)
        await self._feedback_rules(tick, stage, mono)

    def _overridden(self, sheet: RunSheet) -> frozenset[Channel]:
        """Channels an active feedback rule holds away from the timed schedule."""
        active = (
            rule.action.channel
            for rule in sheet.feedback_rules
            if self._feedback.get(rule.id, RuleState()).active
        )
        return frozenset(active)

    async def _align(
        self, tick: _Tick, stage: StageRuntime, now: float, held: frozenset[Channel], care: bool
    ) -> None:
        """Bring each channel to what its (care or timed) schedule says at ``now``."""
        sheet = stage.run_sheet
        if care:
            levels, kind, right = sheet.care_levels(now), "care", stage.care_right
            actions = care_steps(sheet)
        else:
            levels, kind = sheet.expected_levels(now), "experiment_action"
            right, actions = stage.right_number, list(sheet.timed_actions)
        for channel, level in levels.items():
            if channel in held or self._applied.get(channel) == level:
                continue
            action, back = due_action(actions, channel, sheet.local_minute(now))
            slot = slot_day(sheet, now, back)
            target = RuleAction(channel=channel, level=level)
            await self._write(tick, stage, right, kind, target, f"{kind}:{action.id}", slot)

    async def _feedback_rules(self, tick: _Tick, stage: StageRuntime, mono: float) -> None:
        sheet = stage.run_sheet
        readings = {reading.sensor: reading for reading in self.control.readings()}
        judged = []
        for rule in sheet.feedback_rules:
            old = self._feedback.get(rule.id, RuleState())
            reading = readings.get(rule.sensor)
            decision = evaluate_feedback(rule, reading, old, mono, sheet.sampling.max_gap_seconds)
            judged.append((rule, old, decision))
        chosen = resolve([(rule, decision) for rule, _, decision in judged])
        for rule, old, decision in judged:
            state = await self._apply_decision(tick, stage, rule.id, old, decision, chosen)
            self._feedback = {**self._feedback, rule.id: state}
        paused = [rule.id for rule, _, decision in judged if decision.pause]
        if paused:
            await self._report(tick, stage, Kind.RULE_PAUSE, paused[0], {"rules": paused})

    async def _apply_decision(
        self,
        tick: _Tick,
        stage: StageRuntime,
        rule_id: str,
        old: RuleState,
        decision: Decision,
        chosen: Mapping[Channel, RuleAction],
    ) -> RuleState:
        """Write what a rule decided and return the rule's next state. A write that did not
        happen keeps the old state, so the rule acts again on the next tick."""
        action = decision.action
        if action is None:
            return decision.state
        outside = action.channel not in stage.run_sheet.host_channels()
        if outside or chosen.get(action.channel) != action:
            return decision.state  # not a channel the executor may move, or a rule won
        if self._applied.get(action.channel) == action.level:
            return decision.state
        holder = self._protecting().get(action.channel)
        if holder is not None:
            cause = f"rule:{rule_id}: {action.channel.value} held by protection {holder}"
            tick.denied.append(cause)
            # the reading was seen: a long hold must not look like a gap that restarts the timer
            return old.model_copy(update={"last_seen": decision.state.last_seen})
        since = old.since if old.since is not None else self.clock.monotonic()
        slot = str(int(since * 1000))
        cause = f"rule:{rule_id}"
        record = await self._write(
            tick, stage, stage.right_number, "experiment_action", action, cause, slot
        )
        confirmed = record is not None and record.state is ActionState.CONFIRMED
        return decision.state if confirmed else old

    async def _end_condition(self, tick: _Tick, stage: StageRuntime, now: float) -> bool:
        if stage.started_at is None or now - stage.started_at < stage.run_sheet.duration_seconds:
            return False
        await self._report(tick, stage, Kind.END_CONDITION_MET, "duration")
        return True

    # --- 7. end actions -----------------------------------------------------------------------

    async def _finish(self, tick: _Tick, stage: StageRuntime) -> None:
        if not stage.end_pending or stage.right_number is None:
            return
        hosted = stage.run_sheet.host_channels()
        actions = [
            a
            for a in stage.run_sheet.end_actions
            if a.channel in hosted and a.channel is not Channel.PUMP
        ]
        protecting = self._protecting()
        held = [a.channel for a in actions if a.channel in protecting]
        tick.denied.extend(f"end:{c.value}: held by protection {protecting[c]}" for c in held)
        results = [
            await self._end_action(tick, stage, action)
            for action in actions
            if action.channel not in protecting
        ]
        if any(result is None for result in results):
            return  # refused or held back: try again next tick
        confirmed = all(results)  # a held end action counts as done: the stage ends on time
        key = "confirmed" if confirmed else "unconfirmed"
        detail = {"confirmed": confirmed, **({"held": [c.value for c in held]} if held else {})}
        await self._report(tick, stage, Kind.END_ACTIONS, key, detail)

    async def _end_action(
        self, tick: _Tick, stage: StageRuntime, action: RuleAction
    ) -> bool | None:
        """True when confirmed, False when the device did not take it, None when not sent."""
        if self._applied.get(action.channel) == action.level:
            return True
        cause = f"end:{action.channel.value}"
        record = await self._write(
            tick, stage, stage.right_number, "experiment_action", action, cause, "end"
        )
        if record is None:
            return None
        return record.state is ActionState.CONFIRMED

    # --- 5. care ------------------------------------------------------------------------------

    async def _care(self, tick: _Tick, stage: StageRuntime, now: float | None) -> None:
        """Care rules keep running; with an untrusted clock ``now`` is derived from monotonic."""
        if stage.care_right is None or now is None:
            return
        await self._align(tick, stage, now, self._protected(), care=True)

    # --- 6. longest wait ----------------------------------------------------------------------

    async def _max_wait(
        self, tick: _Tick, stage: StageRuntime, now: float | None, mono: float
    ) -> None:
        if stage.paused_at is None:
            return
        elapsed = mono - self._phase_mono if now is None else now - stage.paused_at
        if elapsed > stage.run_sheet.max_wait_seconds:
            await self._report(tick, stage, Kind.MAX_WAIT_EXPIRED, "max-wait")

    # --- writing and reporting ----------------------------------------------------------------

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
