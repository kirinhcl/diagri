"""AC5 chamber driver adapter wrapping ``DeviceIO`` behind ``ChamberDriver``.

Preserves 100% of AC5 channel semantics (``Channel`` enum, integer ``LEVEL_RANGES``,
read-back confirmation of both instant level and ``modeType=0``, whole-block snapshot/restore,
switched light outlet ordering, exhaust minimum running level, and safe pump-off) while
exposing the PR #246 ``ChamberDriver`` / ``VariableSpec`` contract.

Class-level ``is_simulated`` is permanently ``False`` and automatically sealed against
subclassing or runtime tampering.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, ClassVar

from growbridge.archive.clock import Clock, SystemClock
from growbridge.archive.models import (
    LEVEL_RANGES,
    ActionState,
    Channel,
    Quality,
    RightKind,
    below_minimum,
)
from growbridge.control import refusals
from growbridge.control.device import SENSORS, DeviceIO, Outcome, changed_nothing
from growbridge.control.driver import (
    ApplyReceipt,
    BaseChamberDriver,
    DriverCapabilities,
    DriverReadback,
    DriverValidationError,
    RollingRateTracker,
    SetpointTarget,
    VariableSpec,
    active_agent_write_role,
    is_driver_simulated,
    is_finite_number,
    validate_target,
)
from growbridge.control.snapshots import snapshot_digest
from growbridge.ports import Actor, Capabilities, ChannelSnapshot, DeviceState, Reading
from growbridge.service import Bridge, BridgeError

AC5_PROFILE_ID = "ac5-v1"

AC5_CHANNEL_TO_VARIABLE: Mapping[Channel, str] = MappingProxyType(
    {
        Channel.LIGHT: "actuator.light",
        Channel.EXHAUST: "actuator.exhaust",
        Channel.FAN: "actuator.fan",
        Channel.PUMP: "actuator.pump",
    }
)
AC5_VARIABLE_TO_CHANNEL: Mapping[str, Channel] = MappingProxyType(
    {variable: channel for channel, variable in AC5_CHANNEL_TO_VARIABLE.items()}
)

AC5_SENSOR_TO_VARIABLE: Mapping[str, str] = MappingProxyType(
    {
        "temp": "air.temperature",
        "humi": "air.humidity",
        "vpd": "air.vpd",
        "co2": "air.co2",
        "ppfd": "light.ppfd",
        "tempSoil": "soil.temperature",
    }
)
AC5_VARIABLE_TO_SENSOR: Mapping[str, str] = MappingProxyType(
    {variable: sensor for sensor, variable in AC5_SENSOR_TO_VARIABLE.items()}
)

_SENSOR_CATALOG_KEYS: Mapping[str, str] = MappingProxyType(
    {
        "temp": "air_temperature",
        "humi": "air_relative_humidity",
        "vpd": "vapour_pressure_deficit",
        "co2": "co2_concentration",
        "ppfd": "photosynthetic_photon_flux_density",
        "tempSoil": "soil_temperature",
    }
)
_SENSOR_BOUNDS: Mapping[str, tuple[float | None, float | None]] = MappingProxyType(
    {
        "temp": (None, None),
        "humi": (0.0, 100.0),
        "vpd": (0.0, None),
        "co2": (0.0, None),
        "ppfd": (0.0, None),
        "tempSoil": (None, None),
    }
)
_CHANNEL_UNITS: Mapping[Channel, str] = MappingProxyType(
    {
        Channel.LIGHT: "%",
        Channel.EXHAUST: "%",
        Channel.FAN: "level",
        Channel.PUMP: "state",
    }
)
_CHANNEL_CATALOG_KEYS: Mapping[Channel, str | None] = MappingProxyType(
    {
        Channel.LIGHT: "light",
        Channel.EXHAUST: None,
        Channel.FAN: None,
        Channel.PUMP: None,
    }
)


def channel_to_variable(channel: Channel) -> str:
    """Convert an AC5 ``Channel`` enum member to its canonical driver variable key."""
    return AC5_CHANNEL_TO_VARIABLE[channel]


def variable_to_channel(variable: str) -> Channel:
    """Convert an AC5 driver actuator variable key back to its ``Channel`` enum member."""
    try:
        return AC5_VARIABLE_TO_CHANNEL[variable]
    except KeyError as error:
        raise DriverValidationError(
            "unknown_variable",
            variable,
            f"variable {variable!r} is not an AC5 actuator channel",
        ) from error


def _reject_agent_write(
    *,
    right_kind: RightKind | str | None = None,
    actor: Actor | None = None,
    target: SetpointTarget | None = None,
) -> None:
    """Independent real-transport guard: AC5 unconditionally refuses model/agent writes
    regardless of any right, metadata combination, or wrapper (D-sim-ai-setpoint-autonomy)."""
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
    if target is not None and target.metadata:
        meta = target.metadata
        meta_kind = meta.get("right_kind")
        if meta_kind is RightKind.AGENT or (
            isinstance(meta_kind, str) and meta_kind.strip().lower() == RightKind.AGENT.value
        ):
            role = str(meta.get("agent_role") or meta.get("actor_id") or "agent")
            raise refusals.agent_not_allowed_on_real_device(role)
        meta_actor_kind = meta.get("actor_kind")
        if isinstance(meta_actor_kind, str) and meta_actor_kind.strip().lower() == "model":
            role = str(meta.get("agent_role") or meta.get("actor_id") or "model")
            raise refusals.agent_not_allowed_on_real_device(role)
        # Any agent_role metadata is unconditionally refused regardless of actor_kind.
        if meta.get("agent_role"):
            raise refusals.agent_not_allowed_on_real_device(str(meta["agent_role"]))
        if meta.get("run_id") and str(meta_actor_kind or "").strip().lower() != "operator":
            raise refusals.agent_not_allowed_on_real_device(
                str(meta.get("actor_id") or meta["run_id"])
            )


class AC5ChamberDriver(BaseChamberDriver):
    """Real AC5 hardware driver backed by ``DeviceIO`` (never simulated)."""

    is_simulated: ClassVar[bool] = False

    def __init__(
        self,
        bridge_or_io: Bridge | DeviceIO,
        *,
        driver_id: str | None = None,
        clock: Clock | None = None,
        rate_limits: Mapping[str, float] | None = None,
    ) -> None:
        if isinstance(bridge_or_io, DeviceIO):
            self.device_io = bridge_or_io
            self.bridge = bridge_or_io.bridge
        else:
            self.bridge = bridge_or_io
            self.device_io = DeviceIO(bridge_or_io)

        settings_device = getattr(getattr(self.bridge, "settings", None), "device", None)
        self._driver_id = driver_id or (str(settings_device) if settings_device else "ac5")
        bridge_clock = getattr(self.bridge, "clock", None)
        self._clock: Clock = (
            clock
            if clock is not None
            else (bridge_clock if bridge_clock is not None else SystemClock())
        )
        self._rate_limits: dict[str, float] = {}
        if rate_limits:
            pump_var = AC5_CHANNEL_TO_VARIABLE[Channel.PUMP]
            for key, limit in rate_limits.items():
                if key not in AC5_VARIABLE_TO_CHANNEL:
                    raise ValueError(f"unknown AC5 actuator variable in rate_limits: {key!r}")
                if key == pump_var:
                    raise ValueError(
                        "rate_limits cannot restrict actuator.pump; "
                        "pump-off must never be throttled"
                    )
                if not is_finite_number(limit) or float(limit) <= 0.0:
                    raise ValueError(f"rate limit for {key!r} must be positive finite: {limit!r}")
                self._rate_limits[key] = float(limit)
        self._rate_tracker = RollingRateTracker()

    @property
    def driver_id(self) -> str:
        return self._driver_id

    def connected(self) -> bool:
        return bool(self.bridge.connected)

    def capabilities(self) -> DriverCapabilities:
        legacy = self.device_io.capabilities()
        variables: list[VariableSpec] = []
        for sensor_name, unit in SENSORS.items():
            var_key = AC5_SENSOR_TO_VARIABLE[sensor_name]
            hard_min, hard_max = _SENSOR_BOUNDS[sensor_name]
            variables.append(
                VariableSpec(
                    key=var_key,
                    unit=unit,
                    kind="sensor",
                    hard_min=hard_min,
                    hard_max=hard_max,
                    supports_setpoint=False,
                    catalog_key=_SENSOR_CATALOG_KEYS[sensor_name],
                )
            )
        for channel in (Channel.LIGHT, Channel.EXHAUST, Channel.FAN, Channel.PUMP):
            low, high = LEVEL_RANGES[channel]
            var_key = AC5_CHANNEL_TO_VARIABLE[channel]
            variables.append(
                VariableSpec(
                    key=var_key,
                    unit=_CHANNEL_UNITS[channel],
                    kind="actuator",
                    hard_min=float(low),
                    hard_max=float(high),
                    step=1.0,
                    max_change_per_hour=self._rate_limits.get(var_key),
                    supports_setpoint=False,
                    catalog_key=_CHANNEL_CATALOG_KEYS[channel],
                )
            )
        return DriverCapabilities(
            driver_id=self._driver_id,
            profile_id=AC5_PROFILE_ID,
            is_simulated=is_driver_simulated(self),
            variables=tuple(variables),
            version=legacy.version,
            legacy_capabilities=legacy,
        )

    async def read(self) -> DriverReadback:
        caps = self.capabilities()
        now = self._clock.now()
        mono = self._clock.monotonic()
        if not self.connected():
            all_keys = caps.variable_keys()
            return DriverReadback(
                driver_id=self._driver_id,
                at=now,
                mono=mono,
                connected=False,
                values={key: None for key in all_keys},
                setpoints={},
                modes={},
                quality={key: "invalid" for key in all_keys},
                offline_variables=all_keys,
            )

        try:
            status = await self.bridge.request("getDevSta")
            config = await self.bridge.configuration()
        except (BridgeError, ConnectionError, OSError):
            all_keys = caps.variable_keys()
            return DriverReadback(
                driver_id=self._driver_id,
                at=now,
                mono=mono,
                connected=False,
                values={key: None for key in all_keys},
                setpoints={},
                modes={},
                quality={key: "invalid" for key in all_keys},
                offline_variables=all_keys,
            )

        data = status.get("data", {}) if isinstance(status, dict) else {}
        sensors_raw = data.get("sensor") if isinstance(data, dict) else None
        values: dict[str, float | None] = {}
        setpoints: dict[str, float] = {}
        modes: dict[str, int] = {}
        quality: dict[str, Quality] = {}
        offline: list[str] = []

        for sensor_name, var_key in AC5_SENSOR_TO_VARIABLE.items():
            if isinstance(sensors_raw, dict) and sensor_name in sensors_raw:
                raw_val = sensors_raw[sensor_name]
                if is_finite_number(raw_val):
                    values[var_key] = float(raw_val)
                    quality[var_key] = "ok"
                else:
                    values[var_key] = None
                    quality[var_key] = "invalid"
                    offline.append(var_key)
            else:
                values[var_key] = None
                quality[var_key] = "invalid"
                offline.append(var_key)

        channel_levels = self.device_io.levels_from(data) if isinstance(data, dict) else {}
        channel_modes = self.device_io.modes_from(config) if isinstance(config, dict) else {}
        for channel, var_key in AC5_CHANNEL_TO_VARIABLE.items():
            if channel in channel_levels:
                lvl = float(channel_levels[channel])
                values[var_key] = lvl
                setpoints[var_key] = lvl
                quality[var_key] = "ok"
            else:
                values[var_key] = None
                quality[var_key] = "invalid"
                offline.append(var_key)
            if channel in channel_modes:
                modes[var_key] = channel_modes[channel]

        return DriverReadback(
            driver_id=self._driver_id,
            at=self.bridge.received_at or now,
            mono=self.bridge.received_monotonic or mono,
            connected=True,
            values=values,
            setpoints=setpoints,
            modes=modes,
            quality=quality,
            offline_variables=tuple(sorted(offline)),
        )

    def _cached_level(self, channel: Channel) -> float | None:
        """Return the channel's cached level only when ``bridge.data`` is backed by a fresh
        post-connect reading (``received_monotonic > 0``)."""
        if not getattr(self.bridge, "received_monotonic", 0.0):
            return None
        data = self.bridge.data if isinstance(self.bridge.data, dict) else None
        if not data:
            return None
        level = self.device_io.levels_from(data).get(channel)
        return float(level) if level is not None else None

    def _validate_ac5_target(
        self,
        caps: DriverCapabilities,
        target: SetpointTarget,
        *,
        now_mono: float,
    ) -> tuple[Channel, int, float | None]:
        spec = caps.require_variable(target.variable)
        channel = variable_to_channel(spec.key) if spec.writable else None
        current = self._cached_level(channel) if channel is not None else None
        rolling = self._rate_tracker.rolling_delta(spec.key, now_mono)
        # Fails closed with unknown_current_state if rate/step limits are set and current is None
        numeric = validate_target(
            spec,
            target,
            current_value=current,
            rolling_hour_delta=rolling,
        )
        assert channel is not None  # validate_target already rejects non-writable specs
        level = int(round(numeric))

        if channel is Channel.PUMP and level != 0:
            raise DriverValidationError(
                "pump_on_forbidden",
                spec.key,
                "AC5 pump cannot be switched on via setpoint write; use guarded irrigation",
                requested=level,
                limit=0.0,
            )

        minimum = self.device_io.min_running_levels().get(channel, 0)
        if below_minimum(level, minimum):
            raise DriverValidationError(
                "below_min_running_level",
                spec.key,
                f"{spec.key}={level} is below minimum running level {minimum} (0 is allowed)",
                requested=level,
                limit=float(minimum),
            )
        return channel, level, current

    async def apply_setpoint(
        self,
        target: SetpointTarget,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> ApplyReceipt:
        _reject_agent_write(right_kind=right_kind, actor=actor, target=target)
        caps = self.capabilities()
        now_mono = self._clock.monotonic()
        channel, level, previous = self._validate_ac5_target(caps, target, now_mono=now_mono)

        outcome = await self.device_io.write(channel, level)
        now = self._clock.now()
        confirmed_mono = self._clock.monotonic()
        if outcome.state is ActionState.CONFIRMED:
            if previous is not None:
                self._rate_tracker.record(
                    target.variable,
                    abs(float(level) - previous),
                    confirmed_mono,
                )
            applied: float | None = float(level)
        elif outcome.state is ActionState.UNKNOWN:
            applied = None
        elif changed_nothing(outcome.state, outcome.error, outcome.error_code):
            applied = previous
        else:
            applied = None

        return ApplyReceipt(
            variable=target.variable,
            requested_value=float(level),
            applied_value=applied,
            previous_value=previous,
            state=outcome.state,
            at=now,
            error=outcome.error,
            error_code=outcome.error_code,
            error_params=outcome.error_params,
        )

    async def apply_setpoints(
        self,
        targets: Sequence[SetpointTarget],
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> tuple[ApplyReceipt, ...]:
        _reject_agent_write(right_kind=right_kind, actor=actor)
        for target in targets:
            _reject_agent_write(right_kind=right_kind, actor=actor, target=target)
        caps = self.capabilities()
        now_mono = self._clock.monotonic()
        seen: set[str] = set()
        for target in targets:
            if target.variable in seen:
                raise DriverValidationError(
                    "duplicate_variable",
                    target.variable,
                    f"{self._driver_id}: duplicate target variable {target.variable!r} in batch",
                    requested=target.value,
                )
            seen.add(target.variable)
            self._validate_ac5_target(caps, target, now_mono=now_mono)

        receipts: list[ApplyReceipt] = []
        for target in targets:
            receipts.append(await self.apply_setpoint(target))
        return tuple(receipts)

    # --- Preserved AC5 DeviceIO & safety semantics --------------------------------------------

    def legacy_capabilities(self) -> Capabilities:
        return self.device_io.capabilities()

    def outlets(self) -> dict[Channel, int]:
        return self.device_io.outlets()

    def light_power_outlet(self) -> int | None:
        return self.device_io.light_power_outlet()

    def min_running_levels(self) -> dict[Channel, int]:
        return self.device_io.min_running_levels()

    def readings(self) -> tuple[Reading, ...]:
        return self.device_io.readings()

    def pump_on(self, data: dict[str, Any]) -> bool | None:
        return self.device_io.pump_on(data)

    def levels_from(self, data: dict[str, Any]) -> dict[Channel, int]:
        return self.device_io.levels_from(data)

    def modes_from(self, config: dict[str, Any]) -> dict[Channel, int]:
        return self.device_io.modes_from(config)

    @staticmethod
    def outlets_from(data: dict[str, Any]) -> dict[int, bool]:
        return DeviceIO.outlets_from(data)

    async def read_state(self, at: float) -> DeviceState:
        return await self.device_io.read_state(at)

    def params(self, config: dict[str, Any], channel: Channel, level: int) -> dict[str, Any]:
        return self.device_io.params(config, channel, level)

    async def write_channel(
        self,
        channel: Channel,
        level: int,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        """Direct channel write delegating verbatim to ``DeviceIO.write``."""
        _reject_agent_write(right_kind=right_kind, actor=actor)
        return await self.device_io.write(channel, level)

    async def write(
        self,
        channel: Channel,
        level: int,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        """``DeviceIO.write`` compatibility alias."""
        _reject_agent_write(right_kind=right_kind, actor=actor)
        return await self.device_io.write(channel, level)

    async def write_outlet(
        self,
        channel: Channel,
        number: int,
        on: bool,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        _reject_agent_write(right_kind=right_kind, actor=actor)
        return await self.device_io.write_outlet(channel, number, on)

    async def confirm(self, channel: Channel, level: int) -> Outcome:
        return await self.device_io.confirm(channel, level)

    def key_path(self, channel: Channel) -> tuple[str, str]:
        return self.device_io.key_path(channel)

    async def read_block(self, channel: Channel) -> tuple[dict[str, Any], int | None]:
        return await self.device_io.read_block(channel)

    async def read_power_block(self) -> dict[str, Any]:
        return await self.device_io.read_power_block()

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
        _reject_agent_write(right_kind=right_kind, actor=actor)
        return await self.device_io.write_block(channel, block, level, power_block=power_block)

    async def confirm_block(self, channel: Channel, block: dict[str, Any], level: int) -> Outcome:
        return await self.device_io.confirm_block(channel, block, level)

    async def snapshot_channel(self, channel: Channel) -> ChannelSnapshot:
        """Snapshot a channel's live configuration block (and switched light outlet block)."""
        block, level = await self.device_io.read_block(channel)
        power_block = (
            await self.device_io.read_power_block()
            if channel is Channel.LIGHT and self.device_io.light_power_outlet() is not None
            else None
        )
        mode_raw = block.get("modeType")
        mode = (
            int(mode_raw) if isinstance(mode_raw, int) and not isinstance(mode_raw, bool) else None
        )
        return ChannelSnapshot(
            channel=channel,
            block=block,
            level=level,
            mode=mode,
            block_digest=snapshot_digest(channel, block, power_block),
            power_block=power_block,
        )

    async def restore_channel(
        self,
        snapshot: ChannelSnapshot,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        """Verify snapshot integrity and write the saved configuration block(s) back."""
        _reject_agent_write(right_kind=right_kind, actor=actor)
        expected = snapshot_digest(snapshot.channel, snapshot.block, snapshot.power_block)
        if snapshot.block_digest != expected:
            raise DriverValidationError(
                "snapshot_tampered",
                channel_to_variable(snapshot.channel),
                f"{self._driver_id}: snapshot digest mismatch for {snapshot.channel.value}",
            )
        return await self.device_io.write_block(
            snapshot.channel,
            snapshot.block,
            snapshot.level or 0,
            power_block=snapshot.power_block,
        )

    async def safe_pump_off(
        self,
        *,
        right_kind: RightKind | str | None = None,
        actor: Actor | None = None,
    ) -> Outcome:
        """Dedicated safe pump-off path: switch the pump outlet OFF and confirm read-back."""
        _reject_agent_write(right_kind=right_kind, actor=actor)
        return await self.device_io.write(Channel.PUMP, 0)
