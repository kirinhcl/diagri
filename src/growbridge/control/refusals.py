"""The refusals device control raises: each builds its own English message, coarse code, reason
and params (``growbridge.denial_codes``). Callers ``raise`` the result. ``safety_sensors`` also
runs a check: it returns ``Denied | None``, and callers raise it only when it is not ``None``."""

from collections.abc import Mapping

from growbridge.archive.db import LOCKED, cannot_write
from growbridge.archive.models import SafetyConfig
from growbridge.planning.validate import protection_sensor_findings
from growbridge.ports import Denied


def other_host_registered(device_id: str) -> Denied:
    return Denied(
        "host_unregistered",
        "another host is registered for this device",
        reason="other_host_registered",
        params={"device_id": device_id},
    )


def not_write_host(device_id: str) -> Denied:
    return Denied(
        "host_unregistered",
        "this host is not the registered write host",
        reason="not_write_host",
        params={"device_id": device_id},
    )


def state_unreadable(device_id: str, error: Exception) -> Denied:
    return Denied(
        "not_connected",
        str(error),
        reason="state_unreadable",
        params={"device_id": device_id, "detail": str(error)},
    )


def unknown_device(device_id: str) -> Denied:
    return Denied(
        "scope",
        f"{device_id} is not the controlled device",
        reason="unknown_device",
        params={"device_id": device_id},
    )


def right_held(device_id: str, stage_id: str | None) -> Denied:
    return Denied(
        "right_held",
        "a stage write right is already held for this device",
        reason="right_held",
        params={"device_id": device_id, "stage_id": stage_id},
    )


def safety_needs_approver() -> Denied:
    return Denied(
        "approval_invalid",
        "the safety configuration needs an approver",
        reason="safety_needs_approver",
    )


def safety_unknown_sensors(names: list[str]) -> Denied:
    return Denied(
        "approval_invalid",
        f"the safety configuration names sensors the device does not have: {', '.join(names)}",
        reason="safety_unknown_sensors",
        params={"sensors": names},
    )


def safety_unit_mismatch(rule: str, sensor: str, device_unit: str, rule_unit: str) -> Denied:
    return Denied(
        "approval_invalid",
        f"protection rule {rule}: sensor {sensor!r} reports {device_unit!r}, "
        f"the rule uses {rule_unit!r}",
        reason="safety_unit_mismatch",
        params={"rule": rule, "sensor": sensor, "device_unit": device_unit, "rule_unit": rule_unit},
    )


def safety_sensors(config: SafetyConfig, sensors: Mapping[str, str]) -> Denied | None:
    """The refusal for a safety configuration that names a sensor the device lacks (in a frozen
    threshold or a protection rule) or has a rule in another unit than the device reports; else
    ``None``. Such a check or rule never gets a reading it can use, so it would silently never
    act. Rules get the run-sheet check's own test. All unknown names come first, in one refusal;
    with every name known, the first rule in another unit."""
    found = protection_sensor_findings(config, sensors)
    unknown = set(config.frozen.minutes) - set(sensors)
    unknown |= {finding.params["sensor"] for finding in found if finding.code == "unknown_sensor"}
    if unknown:
        return safety_unknown_sensors(sorted(unknown))
    other = next((finding.params for finding in found if finding.code == "unit_mismatch"), None)
    if other is None:
        return None
    return safety_unit_mismatch(
        other["rule"], other["sensor"], other["device_unit"], other["rule_unit"]
    )


def safety_rules_conflict(channel: str, names: list[str]) -> Denied:
    """``names`` are the ids of every rule on ``channel``, in rule order."""
    return Denied(
        "approval_invalid",
        f"safety rules {', '.join(names)} set {channel} to different levels; the device would "
        "switch between them",
        reason="safety_rules_conflict",
        params={"channel": channel, "names": names},
    )


def safety_rule_levels(config: SafetyConfig) -> Denied | None:
    """The refusal for protection rules that set one channel to different levels; else ``None``.
    When several act at once each re-asserts its own level, so the device would switch between
    them. Conservative: whether their conditions can hold together is not inferred. The first
    such channel in rule order is named, with every rule on it in rule order."""
    levels: dict[str, set[int]] = {}
    for rule in config.rules:
        levels.setdefault(rule.action.channel.value, set()).add(rule.action.level)
    channel = next((name for name, found in levels.items() if len(found) > 1), None)
    if channel is None:
        return None
    names = [rule.id for rule in config.rules if rule.action.channel.value == channel]
    return safety_rules_conflict(channel, names)


def safety_version_not_above(version: int, current_version: int) -> Denied:
    """``current_version`` is the highest version ever approved on the device (0 before the
    first), in force or not: a repeated number would make two approved sets look the same."""
    return Denied(
        "state",
        f"safety configuration version {version} is not above version {current_version},"
        " the highest approved so far",
        reason="safety_version_not_above",
        params={"version": version, "current_version": current_version},
    )


def onsite_needs_operator() -> Denied:
    return Denied(
        "not_operator",
        "an on-site check needs an identified operator",
        reason="not_operator",
    )


def irrigation_seconds_range(seconds: object, limit: float) -> Denied:
    return Denied(
        "scope",
        f"irrigation must run for more than 0 and at most {limit} s",
        reason="irrigation_seconds_range",
        params={"seconds": seconds, "max_seconds": limit},
    )


def irrigation_wrong_request() -> Denied:
    return Denied(
        "scope",
        "irrigation switches the pump on (channel pump, level 1)",
        reason="irrigation_wrong_request",
    )


def irrigation_running(device_id: str) -> Denied:
    return Denied(
        "cooldown",
        "an irrigation is already running",
        reason="irrigation_running",
        params={"device_id": device_id},
    )


def irrigation_too_soon(cooldown: float, last: float, now: float) -> Denied:
    """``last`` is when the previous irrigation started; it may run again at last + cooldown."""
    return Denied(
        "cooldown",
        f"the pump needs {cooldown} s between irrigations",
        reason="irrigation_too_soon",
        params={"wait_seconds": max(0.0, cooldown - (now - last)), "ready_at": last + cooldown},
    )


def edge_guard_unavailable() -> Denied:
    """The edge did not take the pump-off that guards the run (design 6.3): the pump stays off."""
    return Denied(
        "edge_guard",
        "the edge could not hold the pump-off that guards this run",
        reason="edge_guard_unavailable",
    )


def request_id_reused(request_id: str) -> Denied:
    return Denied(
        "request_id_reused",
        f"{request_id} was used for other arguments",
        reason="request_id_reused",
        params={"request_id": request_id},
    )


def controls_disabled() -> Denied:
    return Denied(
        "controls_disabled",
        "controls are disabled in the local configuration",
        reason="controls_disabled",
    )


def restore_invalid(detail: str) -> Denied:
    return Denied(
        "param",
        f"cannot restore this snapshot: {detail}",
        reason="restore_invalid",
        params={"detail": detail},
    )


def right_wrong_kind(right_id: int) -> Denied:
    return Denied(
        "right_invalid",
        "irrigation needs a manual write right, or the stage right for a planned one",
        reason="right_wrong_kind",
        params={"right_id": right_id},
    )


def still_starting() -> Denied:
    return Denied(
        "unsettled",
        "the control service has not finished starting up",
        reason="still_starting",
    )


def serve_stopping() -> Denied:
    return Denied(
        "unsettled",
        "the service is stopping; no pump run starts any more",
        reason="serve_stopping",
    )


def ledger_locked() -> Denied:
    """Another program holds the control ledger, so the write cannot be recorded
    (``late_ledger``): nothing was sent."""
    return Denied(
        "unsettled",
        "another program holds the control records; nothing was sent to the device",
        reason="ledger_locked",
    )


def ledger_unwritable() -> Denied:
    """The control ledger takes no write: a full disk, a read-only or damaged file, an I/O error
    (``late_ledger``). Nothing was sent."""
    return Denied(
        "unsettled",
        "the control records cannot be written; nothing was sent to the device",
        reason="ledger_unwritable",
    )


def ledger_refusal(error: BaseException | None) -> Denied | None:
    """How a write is refused that the ledger did not take because of ``error``; None for an error
    that says nothing about the file."""
    cause = None if error is None else cannot_write(error)
    if cause is None:
        return None
    return ledger_locked() if cause == LOCKED else ledger_unwritable()


def pump_unconfirmed(device_id: str) -> Denied:
    return Denied(
        "interlock",
        "pump off is unconfirmed; ordinary writes are blocked",
        reason="pump_unconfirmed",
        params={"device_id": device_id},
    )


def old_path_running() -> Denied:
    return Denied(
        "unsettled",
        "the old write path is not confirmed stopped",
        reason="old_path_running",
    )


def unknown_result(count: int) -> Denied:
    return Denied(
        "unsettled",
        "an earlier action has an unknown result",
        reason="unknown_result",
        params={"count": count},
    )


def no_live_link(device_id: str) -> Denied:
    return Denied(
        "not_connected",
        "no live BLE connection",
        reason="no_live_link",
        params={"device_id": device_id},
    )


def stale(device_id: str, age_seconds: float | None) -> Denied:
    return Denied(
        "stale",
        "fresh device telemetry is required before an ordinary write",
        reason="stale",
        params={"device_id": device_id, "age_seconds": age_seconds},
    )


def right_voided(right_id: int) -> Denied:
    return Denied(
        "right_invalid",
        "the queued action was voided before it was sent",
        reason="right_voided",
        params={"right_id": right_id},
    )


def safety_below_minimum(names: list[str], channel: str, minimum: int) -> Denied:
    """Safety rules whose protection write the control layer would refuse (design
    2026-12-07-exhaust-minimum): approving them would leave protection that does nothing."""
    return Denied(
        "approval_invalid",
        f"safety rules {', '.join(names)} set {channel} below the controller's minimum "
        f"{minimum}; use 0 (off) or {minimum} and above",
        reason="safety_below_minimum",
        params={"names": names, "channel": channel, "min": minimum},
    )


def level_below_minimum(channel: str, level: int, minimum: int) -> Denied:
    """The controller would run the channel at its minimum instead (design
    2026-12-07-exhaust-minimum), so the read-back would fail and a stage would pause."""
    return Denied(
        "scope",
        f"{channel} runs only from {minimum}: {level} would run at {minimum}; use 0 (off) or "
        f"{minimum} and above",
        reason="level_below_minimum",
        params={"channel": channel, "level": level, "min": minimum},
    )


def agent_not_allowed_on_real_device(role: str = "agent") -> Denied:
    """Independent real-device refusal for model/agent write rights (D-sim-ai-setpoint-autonomy)."""
    return Denied(
        "model_role",
        "real AC5 hardware refuses model/agent writes unconditionally",
        reason="model_no_controls",
        params={"role": role or "agent"},
    )
