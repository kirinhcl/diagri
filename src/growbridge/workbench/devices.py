"""The manual device panel of the multi-user workbench (design 2026-12-07): the holder of a
greenhouse sets its light, exhaust and fan, switches its power outlets and runs its pump by hand.

Every write goes through ``HandControl``: under the caller's hand session, or the stage the
caller took over. Only the pump-off needs neither (``OperatorPumpOff``).
``operator`` refuses model tokens, so a model never reaches these routes."""

from collections.abc import Callable, Coroutine
from enum import StrEnum
from typing import Annotated, Any, NamedTuple

from fastapi import APIRouter, Depends
from pydantic import Field, StrictBool, StrictInt

from growbridge.archive.models import LEVEL_RANGES, ActionRecord, Channel, check_level
from growbridge.config import Greenhouse, Settings
from growbridge.control.outlet_roles import outlet_roles
from growbridge.jsonsafe import json_safe
from growbridge.ports import Actor, ControlPort, Denied, DeviceState
from growbridge.workbench.common import REQUEST_ID, Body, rejected
from growbridge.workbench.kept import kept
from growbridge.workbench.rounds import PathId
from growbridge.workflow import device_test_denials
from growbridge.workflow.access import Access
from growbridge.workflow.hand_control import HandControl, WriteContext
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.operator_pump_off import OperatorPumpOff

NOTE_MAX = 200
PUMP_SECONDS_MAX = 60  # the body's bound; the control refuses a run above max_pump_seconds


class LevelChannel(StrEnum):
    """The channels a level slider sets; the pump only through the pump routes."""

    LIGHT = "light"
    EXHAUST = "exhaust"
    FAN = "fan"


class LevelIn(Body):
    level: StrictInt
    request_id: str = Field(pattern=REQUEST_ID)
    note: str = Field(default="", max_length=NOTE_MAX)


class OutletIn(Body):
    on: StrictBool
    request_id: str = Field(pattern=REQUEST_ID)
    note: str = Field(default="", max_length=NOTE_MAX)


class PumpIn(Body):
    seconds: float = Field(gt=0, le=PUMP_SECONDS_MAX)
    request_id: str = Field(pattern=REQUEST_ID)
    note: str = Field(default="", max_length=NOTE_MAX)


class PumpOffIn(Body):
    request_id: str = Field(pattern=REQUEST_ID)
    greenhouse_id: str | None = Field(default=None, min_length=1, max_length=64)
    device_id: str | None = Field(default=None, min_length=1, max_length=100)


class DeviceParts(NamedTuple):
    on_site: Any  # the dependency that admits only the on-site entry
    hand: HandControl
    control: ControlPort
    settings: Settings
    pump_off: OperatorPumpOff  # needs neither a hand session nor a takeover
    control_for: Callable[[str], ControlPort] | None = None

    def control_of(self, device_id: str) -> ControlPort:
        return self.control if self.control_for is None else self.control_for(device_id)

    def settings_of(self, device_id: str) -> Settings:
        if device_id in self.settings.device_ids:
            return self.settings.device_settings(device_id)
        return self.settings


def checked_level(channel: Channel, level: int) -> None:
    """A level outside the channel's range is a 422 with the range in its params."""
    try:
        check_level(channel, level)
    except ValueError as error:
        low, high = LEVEL_RANGES[channel]
        params = {"channel": channel.value, "level": level, "min": low, "max": high}
        raise rejected(str(error), reason="level_out_of_range", params=params) from error


def denial_detail(error: Denied) -> dict[str, Any]:
    """A refusal as the error responses carry it."""
    return {
        "code": error.code,
        "reason": error.reason,
        "params": json_safe(error.params),
        "message": json_safe(str(error)),
    }


def readable(
    locks: GreenhouseLocks, access: Access, greenhouse_id: str, actor: Actor
) -> Greenhouse:
    """The panel shows to the greenhouse's holder and to administrators."""
    house = locks.greenhouse(greenhouse_id)
    if not access.is_admin(actor) and locks.holder_of_device(house.device_id) != actor.id:
        raise device_test_denials.not_held(greenhouse_id)
    return house


async def device_state(control: ControlPort) -> tuple[DeviceState | None, Denied | None]:
    """The controller's read-back, or why it could not be read."""
    try:
        return await control.read_state(), None
    except Denied as error:
        return None, error


def writable(
    hand: HandControl, greenhouse_id: str, actor: Actor
) -> tuple[WriteContext | None, Denied | None]:
    """How a write would go now: under a hand session or a takeover; else its refusal."""
    try:
        return hand.context(greenhouse_id, actor), None
    except Denied as error:
        return None, error


def mode(context: WriteContext | None) -> str:
    if context is None:
        return "closed"
    return "takeover" if context.session_id is None else "hand"


def outlet_rows(control: ControlPort, state: DeviceState | None) -> list[dict[str, Any]]:
    """O1..O5 with their roles and, when the device was read, whether each is on."""
    switched = {} if state is None else state.outlets
    return [
        {
            "number": role.number,
            "role": role.role,
            "channel": None if role.channel is None else role.channel.value,
            "on": switched.get(role.number),
        }
        for role in outlet_roles(control.capabilities())
    ]


async def devices_view(
    greenhouse_id: str, actor: Actor, parts: DeviceParts, locks: GreenhouseLocks, access: Access
) -> dict[str, Any]:
    house = readable(locks, access, greenhouse_id, actor)
    hand = parts.hand
    control = parts.control_of(house.device_id)
    dev_settings = parts.settings_of(house.device_id)
    context, refusal = writable(hand, greenhouse_id, actor)
    state, unread = None, None
    if access.is_local(house.device_id):  # only devices driven by a local DeviceCell are read
        state, unread = await device_state(control)
    session = hand.open_session(house.device_id)
    actions: list[ActionRecord] = []
    if context is not None and context.session_id is not None:
        actions = hand.recent_actions(context.session_id)
    stage_id = context.stage_id if context is not None else None
    if refusal is not None:
        stage_id = refusal.params.get("stage_id")
    return {
        "greenhouse_id": greenhouse_id,
        "mode": mode(context),
        "refusal": None if refusal is None else denial_detail(refusal),
        "session": None if session is None else session.model_dump(mode="json"),
        "stage_id": stage_id,
        "state": None if state is None else state.model_dump(mode="json"),
        "state_error": None if unread is None else denial_detail(unread),
        "outlets": outlet_rows(control, state),
        "ranges": {channel.value: list(LEVEL_RANGES[Channel(channel)]) for channel in LevelChannel},
        "min_running_levels": {
            channel.value: level
            for channel, level in control.capabilities().min_running_levels.items()
        },
        "max_pump_seconds": dev_settings.max_pump_seconds,
        "pump_cooldown_seconds": dev_settings.pump_cooldown_seconds,
        "protected": sorted(channel.value for channel in hand.protected_channels(house.device_id)),
        "actions": [record.model_dump(mode="json") for record in actions],
    }


async def written(
    write: Coroutine[Any, Any, ActionRecord], name: str = "device write"
) -> dict[str, Any]:
    # kept: a request cancelled mid-write does not cut the write short of its read-back, its link
    # to the session, or (for the pump) its pump-off
    return (await kept(lambda _: write, name)).model_dump(mode="json")


def add_device_routes(
    router: APIRouter,
    operator: Any,
    fresh: Any,
    locks: GreenhouseLocks,
    access: Access,
    parts: DeviceParts,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806
    OnSite = Annotated[Actor, Depends(parts.on_site)]  # noqa: N806
    hand = parts.hand

    @router.get("/greenhouses/{greenhouse_id}/devices")
    async def devices(greenhouse_id: PathId, actor: Operator):
        return await devices_view(greenhouse_id, actor, parts, locks, access)

    @router.post("/greenhouses/{greenhouse_id}/hand")
    async def take(greenhouse_id: PathId, actor: Fresh):
        session = await kept(lambda _: hand.take(greenhouse_id, actor), "take of hand control")
        return {"session": session.model_dump(mode="json")}

    @router.post("/greenhouses/{greenhouse_id}/hand/back")
    async def back(greenhouse_id: PathId, actor: Operator):
        session = await kept(lambda _: hand.back(greenhouse_id, actor), "return of hand control")
        return {"session": session.model_dump(mode="json")}

    @router.post("/greenhouses/{greenhouse_id}/devices/level/{channel}")
    async def level(greenhouse_id: PathId, channel: LevelChannel, body: LevelIn, actor: Operator):
        target = Channel(channel)
        checked_level(target, body.level)
        args = (body.level, body.request_id, body.note, actor)
        return await written(hand.set_level(greenhouse_id, target, *args), "level write")

    @router.post("/greenhouses/{greenhouse_id}/devices/outlet/{number}")
    async def outlet(greenhouse_id: PathId, number: int, body: OutletIn, actor: Operator):
        args = (body.on, body.request_id, body.note, actor)
        return await written(hand.switch_outlet(greenhouse_id, number, *args), "outlet switch")

    @router.post("/greenhouses/{greenhouse_id}/devices/pump/off")
    async def pump_off(greenhouse_id: PathId, body: PumpOffIn, actor: Operator):
        press = parts.pump_off.press_in(greenhouse_id, body.request_id, actor)
        return await written(press, "pump-off")

    @router.post("/greenhouses/{greenhouse_id}/devices/pump")
    async def run(greenhouse_id: PathId, body: PumpIn, actor: OnSite):
        args = (body.seconds, body.request_id, body.note, actor)
        return await written(hand.run_pump(greenhouse_id, *args), "pump run")
