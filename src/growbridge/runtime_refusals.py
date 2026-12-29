"""A write the executor keeps being refused is one alert, not seven silent hours.

``ExecutorEngine.tick`` reports each refused write in ``TickReport.refusals``. The runtime ticks
every second, so a refusal repeats every second; ``AlertBook`` merges those into one open row per
stage, channel and reason (its count grows). Only a lasting reason raises an alert: a link that is
down or an interlock passes by itself. The alert closes when that channel is written again, or when
the stage is no longer running; one quiet tick does not close it, because during an outage nothing
is attempted at all, and a stage that cannot be read is not known to have stopped.

A care or idle write held because an action on its own channel has an unknown result
(``unsettled``, reason ``unknown_result``) raises the same alert, also with no stage (key
``idle:<channel>:unsettled``, no scope). Other ``unsettled`` refusals raise none: an ordinary write
held because some channel's action is unknown, and ``still_starting`` or ``old_path_running``.
Nothing settles an unknown action by itself, so that alert closes only once no action on its
channel is unknown any more, whatever the stage does.

After a restart with device control off, ``check_on_start`` opens one alert for the stage (channel
``*``); while it is open, a ``controls_disabled`` refusal raises no alert of its own.
"""

import logging
from typing import Any

from growbridge.archive.models import Channel
from growbridge.control.rights import rules_below_minimum
from growbridge.executor.engine import TickReport, WriteRefusal
from growbridge.planning.writes import needs_device_writes
from growbridge.workflow.states import StageState

log = logging.getLogger(__name__)

CONTROLS_DISABLED = "controls_disabled"
PERSISTENT_CODES = frozenset(
    {
        CONTROLS_DISABLED,
        "storage_guard",
        "readback_failing",
        "right_invalid",
        "scope",
        "host_unregistered",
    }
)
UNSETTLED = "unsettled"  # a care or idle channel held until its unknown action is settled
UNKNOWN_RESULT = "unknown_result"  # the reason of an ``unsettled`` refusal that holds a channel
HELD_CAUSES = ("care:", "idle:")  # the causes of care and idle writes
IDLE = "idle"  # stands for the stage in the key of an idle write's alert
ALERT_KIND = "write_refused"
STARTUP_CHANNEL = "*"  # every channel: the console words it as such
STARTUP_SUFFIX = ":startup:controls_disabled"
_CHANNELS = frozenset(channel.value for channel in Channel)
_RESTART_STATES = (StageState.RUNNING, StageState.PAUSED, StageState.MANUAL)


SAFETY_KIND = "safety_below_minimum"
SAFETY_KEY = "safety"


def _cell_scope(runtime: Any, cell: Any) -> tuple[str, str] | None:
    if cell is not None and getattr(runtime, "is_multi_device", False):
        return ("device", cell.device_id)
    return None


def safety_minimum_step(runtime: Any, cell: Any = None) -> None:
    """One critical alert while the safety set in force has a rule the controller would not hold
    (design 2026-12-07-exhaust-minimum): its protection write would be refused, with no stage to
    raise ``write_refused`` for it. A set approved before the minimum was stated is the case;
    approval refuses new ones. Closes once a corrected set is in force."""
    control = runtime.control if cell is None else cell.control
    scope = _cell_scope(runtime, cell)
    minimums = control.capabilities().min_running_levels
    low = rules_below_minimum(control.safety(), minimums)
    already = any(
        alert.kind == SAFETY_KIND and alert.scope == scope for alert in runtime.book.open()
    )
    if not low:
        if already:
            runtime.resolve_alert(SAFETY_KIND, SAFETY_KEY, scope)
        return
    channel = low[0].action.channel
    names = [rule.id for rule in low]
    params = {"names": names, "channel": channel.value, "min": minimums[channel]}
    message = (
        f"Safety rules {', '.join(names)} set {channel.value} below the controller's "
        f"minimum {params['min']}: their protection writes would be refused"
    )
    if not already:
        log.warning("%s", message)
    runtime.alert(
        SAFETY_KIND, SAFETY_KEY, message, "critical", scope, code=SAFETY_KIND, params=params
    )


async def execute_step(runtime: Any, cell: Any = None) -> TickReport:
    """The runtime's executor step: tick, then turn lasting refusals into alerts, and flag safety
    rules whose protection writes would be refused (``safety_minimum_step``)."""
    executor = runtime.executor if cell is None else cell.executor
    report = await executor.tick()
    refusal_alerts(runtime, report, cell)
    safety_minimum_step(runtime, cell)
    return report


def refusal_alerts(runtime: Any, report: TickReport, cell: Any = None) -> None:
    """A lasting refusal raises its alert, except ``controls_disabled`` while the stage's startup
    alert (``check_on_start``) is open: that one already says it for every channel."""
    control = runtime.control if cell is None else cell.control
    device_id = None if cell is None else cell.device_id
    idle_scope = _cell_scope(runtime, cell)
    raised = set()
    open_keys = {alert.key for alert in runtime.book.open() if alert.kind == ALERT_KIND}
    unknown: set[str] | None = None  # channels with an unknown action, read once if needed
    for refusal in report.refusals:
        if refusal.code == UNSETTLED:
            if unknown is None:
                unknown = _unknown_channels(control)
            if not _held_here(refusal, unknown):
                continue
        elif refusal.code not in PERSISTENT_CODES or refusal.stage_id is None:
            continue
        startup = refusal.code == CONTROLS_DISABLED and _startup_key(refusal.stage_id) in open_keys
        if not startup:
            _raise(runtime, refusal, idle_scope)
            raised.add(_key(refusal))
    _close(runtime, report, raised, device_id)
    _close_settled(runtime, control, raised, device_id, idle_scope)


def _unknown_channels(control: Any) -> set[str]:
    return {record.channel.value for record in control.unsettled_actions()}


def _held_here(refusal: WriteRefusal, unknown: set[str]) -> bool:
    """A care or idle write held because an action on its own channel has an unknown result.

    Not an ordinary write held because some channel's action is unknown, and not a write refused
    ``unsettled`` while the service starts or the old write path runs: none of those holds the
    channel named in the alert, so the alert would point at the wrong place."""
    return (
        refusal.reason == UNKNOWN_RESULT
        and refusal.cause.startswith(HELD_CAUSES)
        and refusal.channel.value in unknown
    )


def _startup_key(stage_id: str) -> str:
    return f"{stage_id}{STARTUP_SUFFIX}"


def _key(refusal: WriteRefusal) -> str:
    return f"{refusal.stage_id or IDLE}:{refusal.channel.value}:{refusal.code}"


def _raise(runtime: Any, refusal: WriteRefusal, idle_scope: tuple[str, str] | None = None) -> None:
    key, channel = _key(refusal), refusal.channel.value
    scope = idle_scope if refusal.stage_id is None else ("stage", refusal.stage_id)
    first = not any(
        alert.kind == ALERT_KIND and alert.key == key and alert.scope == scope
        for alert in runtime.book.open()
    )
    owner = "Idle levels" if refusal.stage_id is None else f"Stage {refusal.stage_id}"
    message = f"{owner}: writes to {channel} are refused ({refusal.code}); cause {refusal.cause}"
    if refusal.code == UNSETTLED:
        message += "; an earlier write there has an unknown result: check the device"
    params = {
        "stage_id": refusal.stage_id,
        "channel": channel,
        "refusal": refusal.code,
        "cause": refusal.cause,
    }
    if first:
        log.warning("%s", message)
    runtime.alert(ALERT_KIND, key, message, "critical", scope, code="write_refused", params=params)


def _stage_on_device(runtime: Any, stage_id: str, device_id: str | None) -> bool:
    if device_id is None:
        return True
    try:
        return runtime.workflow.stage(stage_id).run_sheet.device_id == device_id
    except Exception:
        return False


def _stopped(runtime: Any, stage_id: str, known: dict[str, bool]) -> bool:
    """The stage was read and is not running. A stage that cannot be read is not known to have
    stopped, so its alert stays open (the error is logged, once per tick and stage)."""
    if stage_id not in known:
        try:
            known[stage_id] = runtime.workflow.stage(stage_id).state is not StageState.RUNNING
        except Exception:
            log.exception(
                "stage %s could not be read; its write_refused alerts stay open", stage_id
            )
            known[stage_id] = False
    return known[stage_id]


def _close(
    runtime: Any, report: TickReport, raised: set[str], device_id: str | None = None
) -> None:
    """Close what was not refused again in this tick and was written to or whose stage stopped."""
    written = {(stage, channel.value) for stage, channel in report.written}
    known: dict[str, bool] = {}
    for alert in runtime.book.open():
        if alert.kind != ALERT_KIND or alert.scope is None or alert.key in raised:
            continue
        if alert.scope[0] != "stage":
            continue
        stage_id, channel, code = alert.key.rsplit(":", 2)
        if channel not in _CHANNELS or code == UNSETTLED:  # closed elsewhere
            continue
        if not _stage_on_device(runtime, stage_id, device_id):
            continue
        if (stage_id, channel) in written or _stopped(runtime, stage_id, known):
            runtime.resolve_alert(ALERT_KIND, alert.key, alert.scope)


def _close_settled(
    runtime: Any,
    control: Any,
    raised: set[str],
    device_id: str | None = None,
    idle_scope: tuple[str, str] | None = None,
) -> None:
    """Close a held-channel alert once no action on its channel has an unknown result."""
    held = [
        alert
        for alert in runtime.book.open()
        if alert.kind == ALERT_KIND and alert.key.endswith(f":{UNSETTLED}")
        if alert.key not in raised
    ]
    if not held:
        return
    unknown = _unknown_channels(control)
    for alert in held:
        if alert.scope is not None and alert.scope[0] == "stage":
            if not _stage_on_device(runtime, alert.scope[1], device_id):
                continue
        elif alert.scope != idle_scope:
            continue
        if alert.key.rsplit(":", 2)[1] not in unknown:
            runtime.resolve_alert(ALERT_KIND, alert.key, alert.scope)


def check_on_start(runtime: Any, cell: Any = None) -> None:
    """After a restart: a stage that needs device writes cannot get them while controls are off.

    Say so at once instead of when its first action falls due. The alert is opened and closed
    only here, because the executor does not run a stage in recovery check.
    """
    control = runtime.control if cell is None else cell.control
    device_id = None if cell is None else cell.device_id
    enabled = control.controls_enabled()
    stages = (
        runtime.workflow.recovering_stages(device_id=device_id)
        if device_id is not None
        else runtime.workflow.recovering_stages()
    )
    for stage_id in stages:
        stage = runtime.workflow.stage(stage_id)
        if stage.prior_state not in _RESTART_STATES or not needs_device_writes(stage.run_sheet):
            continue
        key, scope = _startup_key(stage_id), ("stage", stage_id)
        if enabled:
            runtime.resolve_alert(ALERT_KIND, key, scope)
            continue
        message = (
            f"Stage {stage_id}: device control is disabled, so its writes will be refused "
            f"(controls_disabled)"
        )
        params = {
            "stage_id": stage_id,
            "channel": STARTUP_CHANNEL,
            "refusal": "controls_disabled",
            "cause": "startup",
        }
        log.warning("%s", message)
        runtime.alert(
            ALERT_KIND, key, message, "critical", scope, code="write_refused", params=params
        )
