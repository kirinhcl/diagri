"""Write-right rules that need no I/O: what a right may carry and what it may write (spec 7.1)."""

from collections.abc import Mapping

from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    ProtectionRule,
    RightKind,
    RuleAction,
    SafetyConfig,
    WriteRight,
    below_minimum,
    check_level,
)
from growbridge.control.outlet_roles import outlet_roles, switchable
from growbridge.ports import ActionRequest, Capabilities, Denied, PumpOffRequest, RightScope

LISTED_LEVEL_KINDS = (RightKind.CARE, RightKind.PROTECTION)
ORDINARY_KINDS = (RightKind.STAGE, RightKind.MANUAL, RightKind.TEST, RightKind.HAND)
# bound to an authenticated operator
OPERATOR_KINDS = (RightKind.MANUAL, RightKind.TEST, RightKind.HAND)
OUTLET_KINDS = (RightKind.MANUAL, RightKind.HAND)  # the rights that may switch a power outlet


def rules_below_minimum(
    config: SafetyConfig | None, minimums: Mapping[Channel, int]
) -> tuple[ProtectionRule, ...]:
    """The protection rules whose action the controller would not hold, so their protection
    write would be refused (design 2026-12-07-exhaust-minimum)."""
    rules = config.rules if config is not None else ()
    return tuple(
        rule
        for rule in rules
        if below_minimum(rule.action.level, minimums.get(rule.action.channel, 0))
    )


def build_right(
    kind: RightKind, scope: RightScope, operator: str | None, recovery: int, at: float
) -> WriteRight:
    """A right ready to store (``number`` is assigned by the ledger); raises ``Denied``."""
    if kind is RightKind.AGENT:
        raise Denied(
            "model_role",
            "agent write rights are only issued through the simulated-chamber authority guard",
            reason="model_no_controls",
            params={"role": operator or "agent"},
        )
    channels = scope.channels
    if kind in LISTED_LEVEL_KINDS:
        if not scope.levels:
            raise Denied(
                "scope",
                f"a {kind.value} right must list the values it may write",
                reason="right_incomplete",
                params={"right_id": None},
            )
        if not channels:
            channels = tuple(dict.fromkeys(level.channel for level in scope.levels))
    if kind in OPERATOR_KINDS and not (operator and operator.strip()):
        raise Denied(
            "right_invalid",
            f"a {kind.value} right is bound to an authenticated operator",
            reason="right_needs_operator",
            params={"right_id": None},
        )
    return WriteRight(
        number=0,
        kind=kind,
        device_id=scope.device_id,
        recovery_number=recovery,
        granted_at=at,
        channels=channels,
        levels=scope.levels if kind in LISTED_LEVEL_KINDS else (),
        experiment_id=scope.experiment_id,
        stage_id=scope.stage_id,
        run_sheet_digest=scope.run_sheet_digest,
        operator=operator,
    )


def check_valid(right: WriteRight | None, device_id: str, recovery: int, number: int) -> WriteRight:
    if right is None:
        raise Denied(
            "right_invalid",
            "unknown write right",
            reason="right_unknown",
            params={"right_id": number},
        )
    if right.revoked_at is not None:
        raise Denied(
            "right_invalid",
            f"write right {right.number} was revoked",
            reason="right_revoked",
            params={"right_id": right.number},
        )
    if right.recovery_number != recovery or right.device_id != device_id:
        raise Denied(
            "right_invalid",
            f"write right {right.number} is from an earlier recovery",
            reason="right_from_old_recovery",
            params={"right_id": right.number},
        )
    return right


def check_scope(right: WriteRight, request: ActionRequest) -> None:
    """The request must stay inside the channels, values, stage and operator of the right."""
    if request.channel not in right.channels:
        raise Denied(
            "scope",
            f"{request.channel.value} is outside write right {right.number}",
            reason="right_channel",
            params={"right_id": right.number, "channel": request.channel.value},
        )
    try:
        check_level(request.channel, request.level)
    except ValueError as error:
        raise Denied(
            "scope",
            str(error),
            reason="right_value",
            params={
                "right_id": right.number,
                "channel": request.channel.value,
                "level": request.level,
            },
        ) from error
    if right.kind in LISTED_LEVEL_KINDS:
        wanted = RuleAction(channel=request.channel, level=request.level)
        if wanted not in right.levels:
            raise Denied(
                "scope",
                f"{request.channel.value}={request.level} is not a listed value",
                reason="right_value",
                params={
                    "right_id": right.number,
                    "channel": request.channel.value,
                    "level": request.level,
                },
            )
    for name in ("experiment_id", "stage_id", "operator"):
        claimed, granted = getattr(request, name), getattr(right, name)
        if claimed is not None and granted is not None and claimed != granted:
            raise Denied(
                "scope",
                f"{name} does not match write right {right.number}",
                reason="right_binding",
                params={"right_id": right.number, "stage_id": right.stage_id},
            )


def check_outlet(right: WriteRight, request: ActionRequest, capabilities: Capabilities) -> None:
    """An outlet switch: an operator's manual or hand right, an outlet an operator may switch,
    ``channel`` the one it powers and level 1 (on) or 0 (off)."""
    if right.kind not in OUTLET_KINDS:
        raise Denied(
            "right_invalid",
            "a power outlet is switched under a manual or hand write right",
            reason="right_wrong_kind",
            params={"right_id": right.number},
        )
    number = request.outlet
    role = switchable(capabilities, number) if number is not None else None
    if role is None:
        raise not_switchable(capabilities, number)
    if role.channel is not request.channel or request.level not in (0, 1):
        raise Denied(
            "scope",
            f"outlet {number} powers {role.channel}; it is switched on (1) or off (0)",
            reason="right_value",
            params={
                "right_id": right.number,
                "channel": request.channel.value,
                "level": request.level,
            },
        )


def not_switchable(capabilities: Capabilities, number: int | None) -> Denied:
    roles = {role.number: role.role for role in outlet_roles(capabilities)}
    role = roles.get(number, "none") if number is not None else "none"
    return Denied(
        "param",
        f"outlet {number} is not one an operator switches ({role})",
        reason="outlet_not_switchable",
        params={"outlet": number, "role": role},
    )


def check_pump_not_started(request: ActionRequest) -> None:
    if request.channel is Channel.PUMP and request.level != 0:
        raise Denied(
            "pump_on_forbidden",
            "only an operator-triggered irrigation starts the pump",
            reason="pump_on_forbidden",
        )


def persons_pump_off(kind: RightKind, request: ActionRequest) -> bool:
    """A person's pump-off: an operator's manual or hand right, the pump channel, level 0 and no
    outlet number. The interlock, an unconfirmed old write path, an unknown result and stale
    readings do not hold it back, since stopping water is safe under each; it never clears the
    interlock."""
    return (
        kind in (RightKind.MANUAL, RightKind.HAND)
        and request.channel is Channel.PUMP
        and request.level == 0
        and request.outlet is None
    )


def persons_pump_off_record(record: ActionRecord) -> bool:
    """Whether a ledger entry is a person's pump-off: sent under a manual or hand right, or
    without a write right (number 0) and naming its operator. The interlock's and the watchdog's
    own pump-offs name none."""
    off = record.channel is Channel.PUMP and record.planned_level == 0 and record.outlet is None
    under_a_right = record.right_kind in (RightKind.MANUAL, RightKind.HAND)
    return off and (under_a_right or (record.right_number == 0 and bool(record.operator)))


def check_pump_off_operator(request: PumpOffRequest) -> None:
    if not request.operator.strip():
        raise Denied(
            "not_operator", "a pump-off needs an identified operator", reason="not_operator"
        )


def pump_off_intent(request: PumpOffRequest, supersedes: str | None, now: float) -> ActionRecord:
    """The ledger entry of an operator's pump-off, before it is sent: always the pump, always
    off, under no write right (number 0), with the operator's name."""
    return ActionRecord(
        request_id=request.request_id,
        state=ActionState.PENDING,
        channel=Channel.PUMP,
        planned_level=0,
        right_number=0,
        right_kind=RightKind.PROTECTION,
        trigger=request.trigger,
        created_at=now,
        operator=request.operator,
        experiment_id=request.experiment_id,
        stage_id=request.stage_id,
        supersedes=supersedes,
    )


def intent(
    request: ActionRequest, right: WriteRight, planned_level: int, now: float
) -> ActionRecord:
    """The ledger entry written before anything is sent (state PENDING)."""
    return ActionRecord(
        request_id=request.request_id,
        state=ActionState.PENDING,
        channel=request.channel,
        planned_level=planned_level,
        right_number=right.number,
        right_kind=right.kind,
        trigger=request.trigger,
        created_at=now,
        operator=request.operator or right.operator,
        experiment_id=request.experiment_id or right.experiment_id,
        stage_id=request.stage_id or right.stage_id,
        supersedes=request.supersedes,
        outlet=request.outlet,
    )


def holding_back(
    kind: RightKind, channel: Channel, unsettled: list[ActionRecord]
) -> list[ActionRecord]:
    """The unknown actions that hold back a write of this kind: check the device, never resend.

    Every one holds an ordinary write. A care write (also an idle one) is held only by those on
    its own channel, so care on the other channels keeps the plants going; a protection write
    is never held (it has its own re-send limit)."""
    if kind in ORDINARY_KINDS or kind is RightKind.AGENT:
        return list(unsettled)
    if kind is RightKind.CARE:
        return [record for record in unsettled if record.channel is channel]
    return []


def may_irrigate(right: WriteRight, request: ActionRequest, planned: bool) -> bool:
    """A manual or test right may irrigate; the stage right only for a planned irrigation of its
    stage."""
    if right.kind in OPERATOR_KINDS:
        return True
    return (
        planned
        and right.kind is RightKind.STAGE
        and request.stage_id is not None
        and request.stage_id == right.stage_id
    )
