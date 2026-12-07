"""A write the executor keeps being refused is one alert, not seven silent hours.

``ExecutorEngine.tick`` reports each refused write in ``TickReport.refusals``. The runtime ticks
every second, so a refusal repeats every second; ``AlertBook`` merges those into one open row per
stage, channel and reason (its count grows). Only a lasting reason raises an alert: a link that is
down or an interlock passes by itself. The alert closes when that channel is written again, or when
the stage is no longer running; one quiet tick does not close it, because during an outage nothing
is attempted at all.
"""

import logging
from typing import Any

from growbridge.archive.models import Channel
from growbridge.control.rights import rules_below_minimum
from growbridge.executor.engine import TickReport, WriteRefusal
from growbridge.planning.writes import needs_device_writes
from growbridge.workflow.states import StageState

log = logging.getLogger(__name__)

PERSISTENT_CODES = frozenset(
    {
        "controls_disabled",
        "storage_guard",
        "readback_failing",
        "right_invalid",
        "scope",
        "host_unregistered",
    }
)
ALERT_KIND = "write_refused"
STARTUP_CHANNEL = "*"  # every channel: the console words it as such
STARTUP_SUFFIX = ":startup:controls_disabled"
_CHANNELS = frozenset(channel.value for channel in Channel)
_RESTART_STATES = (StageState.RUNNING, StageState.PAUSED, StageState.MANUAL)


SAFETY_KIND = "safety_below_minimum"
SAFETY_KEY = "safety"


def safety_minimum_step(runtime: Any) -> None:
    """One critical alert while the safety set in force has a rule the controller would not hold
    (design 2026-12-07-exhaust-minimum): its protection write would be refused, with no stage to
    raise ``write_refused`` for it. A set approved before the minimum was stated is the case;
    approval refuses new ones. Closes once a corrected set is in force."""
    minimums = runtime.control.capabilities().min_running_levels
    low = rules_below_minimum(runtime.control.safety(), minimums)
    already = any(alert.kind == SAFETY_KIND for alert in runtime.book.open())
    if not low:
        if already:
            runtime.resolve_alert(SAFETY_KIND, SAFETY_KEY)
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
    runtime.alert(SAFETY_KIND, SAFETY_KEY, message, "critical", code=SAFETY_KIND, params=params)


async def execute_step(runtime: Any) -> TickReport:
    """The runtime's executor step: tick, then turn lasting refusals into alerts, and flag safety
    rules whose protection writes would be refused (``safety_minimum_step``)."""
    report = await runtime.executor.tick()
    refusal_alerts(runtime, report)
    safety_minimum_step(runtime)
    return report


def refusal_alerts(runtime: Any, report: TickReport) -> None:
    raised = set()
    for refusal in report.refusals:
        if refusal.code in PERSISTENT_CODES and refusal.stage_id is not None:
            _raise(runtime, refusal)
            raised.add(_key(refusal))
    _close(runtime, report, raised)


def _key(refusal: WriteRefusal) -> str:
    return f"{refusal.stage_id}:{refusal.channel.value}:{refusal.code}"


def _raise(runtime: Any, refusal: WriteRefusal) -> None:
    key, scope = _key(refusal), ("stage", refusal.stage_id)
    channel = refusal.channel.value
    first = not any(
        alert.kind == ALERT_KIND and alert.key == key and alert.scope == scope
        for alert in runtime.book.open()
    )
    message = (
        f"Stage {refusal.stage_id}: writes to {channel} are refused ({refusal.code}); "
        f"cause {refusal.cause}"
    )
    params = {
        "stage_id": refusal.stage_id,
        "channel": channel,
        "refusal": refusal.code,
        "cause": refusal.cause,
    }
    if first:
        log.warning("%s", message)
    runtime.alert(ALERT_KIND, key, message, "critical", scope, code="write_refused", params=params)


def _running(runtime: Any, stage_id: str) -> bool:
    try:
        return runtime.workflow.stage(stage_id).state is StageState.RUNNING
    except Exception:  # a stage that cannot be read is not running for this purpose
        return False


def _close(runtime: Any, report: TickReport, raised: set[str]) -> None:
    """Close what was not refused again in this tick and was written to or whose stage stopped."""
    written = {(stage, channel.value) for stage, channel in report.written}
    for alert in runtime.book.open():
        if alert.kind != ALERT_KIND or alert.scope is None or alert.key in raised:
            continue
        stage_id, channel, _code = alert.key.rsplit(":", 2)
        if channel not in _CHANNELS:  # the startup alert belongs to check_on_start alone
            continue
        if (stage_id, channel) in written or not _running(runtime, stage_id):
            runtime.resolve_alert(ALERT_KIND, alert.key, alert.scope)


def check_on_start(runtime: Any) -> None:
    """After a restart: a stage that needs device writes cannot get them while controls are off.

    Say so at once instead of when its first action falls due. The alert is opened and closed
    only here, because the executor does not run a stage in recovery check.
    """
    enabled = runtime.control.controls_enabled()
    for stage_id in runtime.workflow.recovering_stages():
        stage = runtime.workflow.stage(stage_id)
        if stage.prior_state not in _RESTART_STATES or not needs_device_writes(stage.run_sheet):
            continue
        key, scope = f"{stage_id}{STARTUP_SUFFIX}", ("stage", stage_id)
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
