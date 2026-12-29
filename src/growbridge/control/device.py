"""Channel mapping, writes and read-back for the AC5 (spec 7.2, 7.6, 7.9).

LIGHT, EXHAUST and FAN are device modules (``light``, ``blower``, ``fan``); PUMP is a power
outlet. Every write forces ``modeType=0`` (manual) and is confirmed by reading back both the
instant state (``getDevSta``) and the channel mode (``getConfigFile``).
"""

import asyncio
import copy
import logging
import math
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

from growbridge.archive.ids import content_digest
from growbridge.archive.models import LEVEL_RANGES, ActionState, Channel, RightKind
from growbridge.config import Settings
from growbridge.control import refusals
from growbridge.control.driver import active_agent_write_role
from growbridge.control.outlet_roles import OUTLET_COUNT
from growbridge.outlets import light_powered, outlet_on, outlet_state
from growbridge.ports import Actor, Capabilities, DeviceState, Reading
from growbridge.service import Bridge, BridgeError

log = logging.getLogger(__name__)
MODULES: dict[Channel, str] = {
    Channel.LIGHT: "light",
    Channel.EXHAUST: "blower",
    Channel.FAN: "fan",
}
SENSORS = {
    "temp": "C",
    "humi": "%",
    "vpd": "kPa",
    "co2": "ppm",
    "ppfd": "umol/m2/s",
    "tempSoil": "C",
}
PROTOCOL_VERSION = 1
# a pump limit left at its default keeps the capability version it had before the limit was listed
DEFAULT_MAX_PUMP_SECONDS = Settings.model_fields["max_pump_seconds"].default
READBACK_POLLS = 3
REJECTED = "Device rejected"
NOT_SENT = "not sent"  # an outcome error that starts so: the write never left the host


CODES_THAT_CHANGED_NOTHING = frozenset({"not_sent", "device_rejected"})


def changed_nothing(state: ActionState, error: str | None, error_code: str | None = None) -> bool:
    """Whether a write certainly left the device as it was: refused before sending (pending),
    voided, not sent, or rejected by the device. A read-back mismatch, a wrong mode or an
    unknown outcome may have changed something. The code decides when there is one; a record
    from before codes is judged by the start of its English text."""
    if state in (ActionState.PENDING, ActionState.VOID):
        return True
    if state is not ActionState.FAILED:
        return False
    if error_code is not None:
        return error_code in CODES_THAT_CHANGED_NOTHING
    return (error or "").startswith((NOT_SENT, REJECTED))


class Outcome(NamedTuple):
    state: ActionState
    error: str | None = None
    error_code: str | None = None  # a receipt message code for ``error``
    error_params: dict[str, Any] = {}  # noqa: RUF012  # never mutated; copied when stored


CONFIRMED = Outcome(ActionState.CONFIRMED)


async def guarded(write: Awaitable[Outcome]) -> Outcome:
    """A device write's outcome; an unexpected exception becomes an UNKNOWN outcome."""
    try:
        return await write
    except Exception as error:
        log.exception("device write failed unexpectedly")
        return Outcome(
            ActionState.UNKNOWN,
            f"{type(error).__name__}: {error}",
            error_code="internal_error",
        )


def _guard_real_device_io(
    *, right_kind: RightKind | str | None = None, actor: Actor | None = None
) -> None:
    """Independent AC5 I/O gate: refuses any model/agent write before bytes reach the bridge."""
    ctx_role = active_agent_write_role()
    if ctx_role is not None:
        raise refusals.agent_not_allowed_on_real_device(ctx_role)
    if right_kind is RightKind.AGENT or (
        isinstance(right_kind, str) and right_kind.strip().lower() == RightKind.AGENT.value
    ):
        role = actor.id if actor is not None else "agent"
        raise refusals.agent_not_allowed_on_real_device(role)
    if actor is not None and actor.kind == "model":
        raise refusals.agent_not_allowed_on_real_device(actor.id)


class DeviceIO:
    def __init__(self, bridge: Bridge):
        self.bridge = bridge

    def outlets(self) -> dict[Channel, int]:
        settings = self.bridge.settings
        return {
            Channel.LIGHT: settings.light_outlet,
            Channel.EXHAUST: settings.exhaust_outlet,
            Channel.FAN: settings.fan_outlet,
            Channel.PUMP: settings.pump_outlet,
        }

    def light_power_outlet(self) -> int | None:
        """The outlet switched with the light (``switch_light_outlet``); ``None`` when the
        light's power is not DiAGRI's to switch."""
        settings = self.bridge.settings
        return settings.light_outlet if settings.switch_light_outlet else None

    def min_running_levels(self) -> dict[Channel, int]:
        """The channels the controller runs only from a minimum (``exhaust_min_level``)."""
        minimum = self.bridge.settings.exhaust_min_level
        return {Channel.EXHAUST: minimum} if minimum > 0 else {}

    def capabilities(self) -> Capabilities:
        outlets = self.outlets()
        power = self.light_power_outlet()
        minimums = self.min_running_levels()
        pump_limit = self.bridge.settings.max_pump_seconds
        described: dict[str, Any] = {
            "outlets": {channel.value: number for channel, number in outlets.items()},
            "ranges": {channel.value: list(span) for channel, span in LEVEL_RANGES.items()},
            "sensors": SENSORS,
            "protocol": PROTOCOL_VERSION,
        }
        if power is not None:  # an unswitched deployment keeps its version
            described["light_power"] = power
        if minimums:  # so does one whose controller has no minimum
            described["min_running"] = {channel.value: level for channel, level in minimums.items()}
        if pump_limit != DEFAULT_MAX_PUMP_SECONDS:  # and one with the default pump limit
            described["max_pump"] = pump_limit
        return Capabilities(
            version=content_digest(described)[:16],
            sensors=dict(SENSORS),
            level_ranges=dict(LEVEL_RANGES),
            outlets=outlets,
            light_power_outlet=power,
            min_running_levels=minimums,
            max_pump_seconds=pump_limit,
        )

    def readings(self) -> tuple[Reading, ...]:
        bridge = self.bridge
        sensors = bridge.data.get("sensor") if isinstance(bridge.data, dict) else None
        if not bridge.received_monotonic or not isinstance(sensors, dict):
            return ()
        found = []
        for name, unit in SENSORS.items():
            if name not in sensors:
                continue
            value = sensors[name]
            usable = isinstance(value, (int, float)) and not isinstance(value, bool)
            usable = usable and math.isfinite(value)
            found.append(
                Reading(
                    sensor=name,
                    value=float(value) if usable else None,
                    unit=unit,
                    at=bridge.received_at,
                    mono=bridge.received_monotonic,
                    quality="ok" if usable else "invalid",
                )
            )
        return tuple(found)

    # --- reading ------------------------------------------------------------------------------

    def _pump_key(self) -> str:
        return f"O{self.bridge.settings.pump_outlet}"

    def pump_on(self, data: dict[str, Any]) -> bool | None:
        """The pump outlet's on/off from a status; ``None`` when it is missing or malformed."""
        return outlet_on(self._pump_outlet(data))

    def _pump_outlet(self, data: dict[str, Any]) -> object:
        outlets = data.get("outlet")
        return outlets.get(self._pump_key()) if isinstance(outlets, dict) else None

    def levels_from(self, data: dict[str, Any]) -> dict[Channel, int]:
        levels: dict[Channel, int] = {}
        for channel, module in MODULES.items():
            level = _module_level(data, module)
            if level is not None:
                levels[channel] = level
        power = self.light_power_outlet()
        if power is not None and Channel.LIGHT in levels:
            powered = light_powered(data, power)
            if powered is None:  # an unreadable outlet never reads as a confirmed level
                del levels[Channel.LIGHT]
            elif not powered:  # a dimmed lamp without mains power gives no light
                levels[Channel.LIGHT] = 0
        pump = self.pump_on(data)
        if pump is not None:  # a malformed outlet never reads as a confirmed level
            levels[Channel.PUMP] = int(pump)
        return levels

    def modes_from(self, config: dict[str, Any]) -> dict[Channel, int]:
        modes: dict[Channel, int] = {}
        for channel, module in MODULES.items():
            block = config.get("device", {}).get(module)
            if isinstance(block, dict) and "modeType" in block:
                modes[channel] = int(block["modeType"])
        pump = _outlet_mode(config, self.bridge.settings.pump_outlet)
        if pump is not None:
            modes[Channel.PUMP] = pump
        power = self.light_power_outlet()
        if power is not None and Channel.LIGHT in modes:
            outlet = _outlet_mode(config, power)
            if outlet is None:  # the light is manual only when its outlet says so too
                del modes[Channel.LIGHT]
            elif modes[Channel.LIGHT] == 0:
                modes[Channel.LIGHT] = outlet
        return modes

    async def read_state(self, at: float) -> DeviceState:
        status = await self.bridge.request("getDevSta")
        config = await self.bridge.configuration()
        data = status["data"]
        return DeviceState(
            levels=self.levels_from(data),
            modes=self.modes_from(config),
            at=at,
            outlets=self.outlets_from(data),
        )

    @staticmethod
    def outlets_from(data: dict[str, Any]) -> dict[int, bool]:
        """Each outlet's on/off a status shows; an outlet it does not show is left out."""
        found = {number: outlet_state(data, number) for number in range(1, OUTLET_COUNT + 1)}
        return {number: on for number, on in found.items() if on is not None}

    async def write_outlet(
        self,
        channel: Channel,
        number: int,
        on: bool,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        """Switch outlet ``O<number>`` (which powers ``channel``) by hand and read it back: its
        on/off in the status, then its manual mode. Never raises for device or link trouble."""
        _guard_real_device_io(right_kind=right_kind, actor=actor)
        try:
            config = await self.bridge.configuration()
            params = dict(self.bridge.outlet_params(config, number, on))
        except (BridgeError, ConnectionError, KeyError, TypeError) as error:
            return Outcome(ActionState.FAILED, f"{NOT_SENT}: {error}", error_code="not_sent")
        failed = await self._send_field(params)
        shows = lambda data: outlet_state(data, number) == on  # noqa: E731
        failed = failed or await self._await_status(shows, channel, int(on))
        return failed or await self._confirm_outlet_mode(number)

    async def _confirm_outlet_mode(self, number: int) -> Outcome:
        try:
            mode = _outlet_mode(await self.bridge.configuration(), number)
        except (BridgeError, ConnectionError, OSError) as error:
            return _unavailable(error)
        if mode != 0:
            return Outcome(
                ActionState.FAILED,
                f"read-back mode is {mode}, expected 0",
                error_code="readback_mode",
                error_params={"mode": mode},
            )
        return CONFIRMED

    # --- writing ------------------------------------------------------------------------------

    def params(self, config: dict[str, Any], channel: Channel, level: int) -> dict[str, Any]:
        if channel is Channel.PUMP:
            return dict(self.bridge.outlet_params(config, self.bridge.settings.pump_outlet, level))
        module = MODULES[channel]
        block = config["device"].get(module)
        if not isinstance(block, dict):
            raise BridgeError(f"{module} is absent from the live configuration")
        block = copy.deepcopy(block)
        block.update(modeType=0, mOnOff=int(level > 0), mLevel=level)
        if module == "blower" and "maxSpeed" in block:
            block["maxSpeed"] = level
        return {"keyPath": ["device", module], module: block}

    async def write(
        self,
        channel: Channel,
        level: int,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        """Send one write (two for a switched light) and read it back. Never raises for device
        or link trouble."""
        _guard_real_device_io(right_kind=right_kind, actor=actor)
        try:
            config = await self.bridge.configuration()
            params = self.params(config, channel, level)
            power = self._power_params(config, channel, level)
        except (BridgeError, ConnectionError, KeyError, TypeError) as error:
            return Outcome(ActionState.FAILED, f"{NOT_SENT}: {error}", error_code="not_sent")
        if power is not None:
            return await self._write_switched_light(params, power, level)
        failed = await self._send_field(params)
        return failed or await self.confirm(channel, level)

    def _power_params(
        self, config: dict[str, Any], channel: Channel, level: int
    ) -> dict[str, Any] | None:
        """The light outlet's write for ``level`` when it is switched with the light."""
        outlet = self.light_power_outlet()
        if channel is not Channel.LIGHT or outlet is None:
            return None
        return dict(self.bridge.outlet_params(config, outlet, level > 0))

    async def _write_switched_light(
        self, dimmer: dict[str, Any], power: dict[str, Any], level: int
    ) -> Outcome:
        """Dim first and power last when lighting; cut power first when going dark, so a failed
        second step leaves the lamp dark. Each step is read back before the next is sent."""
        outlet = self.light_power_outlet()
        dims = (dimmer, lambda data: _module_level(data, MODULES[Channel.LIGHT]) == level)
        powers = (power, lambda data: outlet_state(data, outlet) == (level > 0))
        first, second = (dims, powers) if level > 0 else (powers, dims)
        failed = await self._step(*first, level)
        if failed is None:
            failed = _after_first_step(await self._step(*second, level), Channel.LIGHT)
        return failed or await self.confirm(Channel.LIGHT, level)

    async def _step(
        self, params: dict[str, Any], shows: Callable[[dict[str, Any]], bool], level: int
    ) -> Outcome | None:
        """One write of a switched light, read back; the failed outcome, or None."""
        failed = await self._send_field(params)
        return failed or await self._await_status(shows, Channel.LIGHT, level)

    async def _send_field(self, params: dict[str, Any]) -> Outcome | None:
        """Send one ``setConfigField``; the failed outcome, or None once the device answered."""
        _guard_real_device_io()
        try:
            await self.bridge.request("setConfigField", params)
        except BridgeError as error:
            if str(error).startswith(REJECTED):
                return Outcome(ActionState.FAILED, str(error), error_code="device_rejected")
            return Outcome(ActionState.UNKNOWN, f"no receipt: {error}", error_code="no_receipt")
        except (ConnectionError, OSError) as error:
            return Outcome(
                ActionState.UNKNOWN, f"link broke while sending: {error}", error_code="link_broke"
            )
        return None

    # --- whole-block snapshot and restore (device tests) ----------------------------------------

    def key_path(self, channel: Channel) -> tuple[str, str]:
        """Where a channel's block lives in the configuration file."""
        if channel is Channel.PUMP:
            return ("outlet", self._pump_key())
        return ("device", MODULES[channel])

    async def read_block(self, channel: Channel) -> tuple[dict[str, Any], int | None]:
        """A copy of the channel's configuration block and its instant level; raises when the
        device cannot be read or the block is missing."""
        section, key = self.key_path(channel)
        block = (await self.bridge.configuration()).get(section, {}).get(key)
        if not isinstance(block, dict):
            raise BridgeError(f"{key} is absent from the live configuration")
        status = await self.bridge.request("getDevSta")
        return copy.deepcopy(block), self.levels_from(status["data"]).get(channel)

    async def read_power_block(self) -> dict[str, Any]:
        """A copy of the light outlet's configuration block; raises when the device cannot be
        read or the block is missing."""
        key = f"O{self.bridge.settings.light_outlet}"
        outlets = (await self.bridge.configuration()).get("outlet")
        block = outlets.get(key) if isinstance(outlets, dict) else None
        if not isinstance(block, dict):
            raise BridgeError(f"{key} is absent from the live configuration")
        return copy.deepcopy(block)

    async def write_block(
        self,
        channel: Channel,
        block: dict[str, Any],
        level: int,
        power_block: dict[str, Any] | None = None,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        """Write a whole block back unchanged and read it back; a switched light's outlet block
        too (last when it is on, first when it is off). Never raises for device or link
        trouble."""
        _guard_real_device_io(right_kind=right_kind, actor=actor)
        section, key = self.key_path(channel)
        params = {"keyPath": [section, key], key: copy.deepcopy(block)}
        if power_block is None:
            failed = await self._send_field(params)
            return failed or await self.confirm_block(channel, block, level)
        outlet = f"O{self.bridge.settings.light_outlet}"
        power = {"keyPath": ["outlet", outlet], outlet: copy.deepcopy(power_block)}
        first, second = (params, power) if power_block.get("mOnOff") else (power, params)
        failed = await self._send_field(first)
        if failed is None:
            failed = _after_first_step(await self._send_field(second), channel)
        return failed or await self._confirm_light_blocks(block, power_block, level)

    async def _confirm_light_blocks(
        self, block: dict[str, Any], power_block: dict[str, Any], level: int
    ) -> Outcome:
        """Both blocks' modes as written; each manual block also by its own state (the dimmer's
        level, the outlet's on/off); when both are manual, also the light's level."""
        outlet = self.bridge.settings.light_outlet
        try:
            config = await self.bridge.configuration()
        except (BridgeError, ConnectionError, OSError) as error:
            return _unavailable(error)
        dimmer = config.get("device", {}).get(MODULES[Channel.LIGHT])
        pairs = (
            (dimmer.get("modeType") if isinstance(dimmer, dict) else None, block.get("modeType")),
            (_outlet_mode(config, outlet), power_block.get("modeType")),
        )
        for actual, expected in pairs:
            if actual != expected:
                return Outcome(
                    ActionState.FAILED,
                    f"read-back mode is {actual}, expected {expected}",
                    error_code="readback_mode",
                    error_params={"mode": actual},
                )
        failed = await self._await_status(
            lambda data: _manual_blocks_show(data, block, power_block, outlet), Channel.LIGHT, level
        )
        if failed is not None:
            return failed
        if all(expected == 0 for _, expected in pairs):
            return await self.confirm(Channel.LIGHT, level)
        return CONFIRMED

    async def confirm_block(self, channel: Channel, block: dict[str, Any], level: int) -> Outcome:
        """Confirmed when the read-back mode is the block's; a manual block also by level. The
        AC5's own program may change other fields of a non-manual block at any time."""
        mode = block.get("modeType")
        if mode == 0:
            return await self.confirm(channel, level)
        try:
            actual = self.modes_from(await self.bridge.configuration()).get(channel)
        except (BridgeError, ConnectionError, OSError) as error:
            return Outcome(
                ActionState.UNKNOWN,
                f"read-back unavailable: {error}",
                error_code="readback_unavailable",
            )
        if actual != mode:
            return Outcome(
                ActionState.FAILED,
                f"read-back mode is {actual}, expected {mode}",
                error_code="readback_mode",
                error_params={"mode": actual},
            )
        return CONFIRMED

    async def _await_status(
        self, shows: Callable[[dict[str, Any]], bool], channel: Channel, level: int
    ) -> Outcome | None:
        """Poll the instant state until ``shows`` holds; the failed outcome, or None."""
        try:
            for attempt in range(READBACK_POLLS):
                status = await self.bridge.request("getDevSta")
                if shows(status["data"]):
                    return None
                if attempt + 1 < READBACK_POLLS:
                    await asyncio.sleep(self.bridge.readback_interval)
        except (BridgeError, ConnectionError, OSError) as error:
            return _unavailable(error)
        return Outcome(
            ActionState.FAILED,
            f"read-back level differs from {level}",
            error_code="readback_level",
            error_params={"channel": channel.value, "expected": level},
        )

    async def confirm(self, channel: Channel, level: int) -> Outcome:
        failed = await self._await_status(
            lambda data: self.levels_from(data).get(channel) == level, channel, level
        )
        if failed is not None:
            return failed
        try:
            mode = self.modes_from(await self.bridge.configuration()).get(channel)
        except (BridgeError, ConnectionError, OSError) as error:
            return _unavailable(error)
        if mode != 0:
            return Outcome(
                ActionState.FAILED,
                f"read-back mode is {mode}, expected 0",
                error_code="readback_mode",
                error_params={"mode": mode},
            )
        return CONFIRMED


def _unavailable(error: Exception) -> Outcome:
    return Outcome(
        ActionState.UNKNOWN, f"read-back unavailable: {error}", error_code="readback_unavailable"
    )


def _after_first_step(outcome: Outcome | None, channel: Channel) -> Outcome | None:
    """A second write's failure once the first took effect: it never "changed nothing"."""
    if outcome is None or outcome.error_code not in CODES_THAT_CHANGED_NOTHING:
        return outcome
    return Outcome(
        ActionState.FAILED,
        f"partial write: {outcome.error}",
        error_code="partial_write",
        error_params={"channel": channel.value},
    )


def _manual_blocks_show(
    data: dict[str, Any], block: dict[str, Any], power_block: dict[str, Any], outlet: int
) -> bool:
    """Whether each manual block of a switched light shows its own setting in a status; a
    block the AC5's own program runs may show anything."""
    if block.get("modeType") == 0:
        wanted = int(block.get("mLevel", 0)) if block.get("mOnOff") else 0
        if _module_level(data, MODULES[Channel.LIGHT]) != wanted:
            return False
    if power_block.get("modeType") == 0:
        return outlet_state(data, outlet) == bool(power_block.get("mOnOff"))
    return True


def _module_level(data: dict[str, Any], module: str) -> int | None:
    """A device module's instant level from a status (0 while it is off); ``None`` when the
    status has no block for it."""
    block = data.get(module)
    if not isinstance(block, dict):
        return None
    return int(block.get("level", 0)) if block.get("on") else 0


def _outlet_mode(config: dict[str, Any], number: int) -> int | None:
    """Outlet ``O<number>``'s ``modeType`` from a configuration; ``None`` when it is missing."""
    outlets = config.get("outlet")
    block = outlets.get(f"O{number}") if isinstance(outlets, dict) else None
    if isinstance(block, dict) and "modeType" in block:
        return int(block["modeType"])
    return None
