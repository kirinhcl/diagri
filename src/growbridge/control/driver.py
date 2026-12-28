"""Setpoint-oriented chamber driver protocol, specs, and class-level simulation guard.

Aligned with the PR #246 autonomous research harness design (§5.4 & §7):
- ``VariableSpec`` declares each sensor, closed-loop setpoint, or discrete actuator with its
  unit, hard safety bounds, step granularity, and hourly rate-of-change cap.
- ``ChamberDriver`` / ``BaseChamberDriver`` provide a uniform read/apply interface below
  ``ControlPort`` without bypassing control ledger, write-right, or protection checks.
- ``is_simulated`` is an immutable class-level boolean (default ``False``). Neither instance
  attributes, configuration values, environment variables, nor runtime calls can flip a
  non-simulated driver to ``True``; ``is_driver_simulated`` inspects class declarations only.
"""

from __future__ import annotations

import math
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from growbridge.archive.ids import content_digest
from growbridge.archive.models import ActionState, Quality
from growbridge.ports import Capabilities

VariableKind = Literal["sensor", "setpoint", "actuator"]

# Authoritative birth-time registry of ``is_simulated`` for every ``BaseChamberDriver`` subclass.
# Prevents even low-level ``type.__setattr__`` tampering from promoting a non-simulated class.
_DECLARED_SIMULATED: weakref.WeakKeyDictionary[type[Any], bool] = weakref.WeakKeyDictionary()
_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


def is_finite_number(value: object) -> bool:
    """Return True iff ``value`` is a finite real number (excluding bool, NaN, and Inf)."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


class DriverValidationError(ValueError):
    """Raised when a variable spec, target, or setpoint request violates driver safety bounds."""

    def __init__(
        self,
        code: str,
        variable: str,
        message: str,
        *,
        requested: object = None,
        limit: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.variable = variable
        self.message = message
        self.requested = requested
        self.limit = limit


def _freeze_mapping(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not data:
        return _EMPTY_MAPPING
    return MappingProxyType(dict(data))


@dataclass(frozen=True)
class VariableSpec:
    """Declarative specification for one chamber variable (sensor, setpoint, or actuator)."""

    key: str
    unit: str
    kind: VariableKind | None = None
    hard_min: float | None = None
    hard_max: float | None = None
    step: float | None = None
    max_step: float | None = None
    max_change_per_hour: float | None = None
    supports_setpoint: bool | None = None
    catalog_key: str | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip() or self.key != self.key.strip():
            raise ValueError(f"variable key must be a non-empty trimmed string, got {self.key!r}")
        if not isinstance(self.unit, str):
            raise ValueError(f"variable unit must be a string, got {self.unit!r}")

        kind = self.kind
        supports = self.supports_setpoint
        if kind is None and supports is None:
            kind = "sensor"
            supports = False
        elif kind is None:
            kind = "setpoint" if supports else "sensor"
        elif supports is None:
            supports = kind == "setpoint"
        else:
            if kind == "sensor" and supports:
                raise ValueError(f"{self.key}: sensor variable cannot set supports_setpoint=True")
            if kind == "setpoint" and not supports:
                raise ValueError(
                    f"{self.key}: setpoint variable cannot set supports_setpoint=False"
                )
            if kind == "actuator" and supports:
                raise ValueError(f"{self.key}: actuator variable cannot set supports_setpoint=True")

        if kind not in ("sensor", "setpoint", "actuator"):
            raise ValueError(f"{self.key}: unknown variable kind {kind!r}")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "supports_setpoint", bool(supports))

        for field_name in ("hard_min", "hard_max", "step", "max_step", "max_change_per_hour"):
            val = getattr(self, field_name)
            if val is None:
                continue
            if not is_finite_number(val):
                raise ValueError(f"{self.key}: {field_name} must be a finite number, got {val!r}")
            object.__setattr__(self, field_name, float(val))

        if self.hard_min is not None and self.hard_max is not None:
            if self.hard_min > self.hard_max:
                raise ValueError(
                    f"{self.key}: hard_min ({self.hard_min}) > hard_max ({self.hard_max})"
                )
        for positive_field in ("step", "max_step", "max_change_per_hour"):
            val = getattr(self, positive_field)
            if val is not None and val <= 0.0:
                raise ValueError(f"{self.key}: {positive_field} must be > 0, got {val!r}")

        if kind in ("setpoint", "actuator"):
            if self.hard_min is None or self.hard_max is None:
                raise ValueError(
                    f"{self.key}: writable {kind} variable must define both hard_min and hard_max"
                )

    @property
    def name(self) -> str:
        """Canonical variable identifier (alias for ``key``)."""
        return self.key

    @property
    def writable(self) -> bool:
        """True for both closed-loop setpoints and direct actuators."""
        return self.kind in ("setpoint", "actuator")

    @property
    def max_rate_per_hour(self) -> float | None:
        """PR #246 alias for ``max_change_per_hour``."""
        return self.max_change_per_hour

    def to_digest_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "unit": self.unit,
            "hard_min": self.hard_min,
            "hard_max": self.hard_max,
            "step": self.step,
            "max_step": self.max_step,
            "max_change_per_hour": self.max_change_per_hour,
            "supports_setpoint": self.supports_setpoint,
            "catalog_key": self.catalog_key,
        }


@dataclass(frozen=True)
class SetpointTarget:
    """A proposed target value for a single writable chamber variable."""

    variable: str
    value: float
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        if not isinstance(self.variable, str) or not self.variable.strip():
            raise DriverValidationError(
                "unknown_variable",
                str(self.variable),
                f"variable name must be a non-empty string, got {self.variable!r}",
                requested=self.value,
            )
        if not is_finite_number(self.value):
            raise DriverValidationError(
                "non_finite_value",
                self.variable,
                f"{self.variable}: target value must be a finite real number, got {self.value!r}",
                requested=self.value,
            )
        object.__setattr__(self, "value", float(self.value))
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))


@dataclass(frozen=True)
class DriverCapabilities:
    """Immutable capability profile exposed by a chamber driver."""

    driver_id: str
    profile_id: str
    is_simulated: bool
    variables: tuple[VariableSpec, ...]
    version: str = ""
    legacy_capabilities: Capabilities | None = None

    def __post_init__(self) -> None:
        if type(self.is_simulated) is not bool:
            raise TypeError(
                f"DriverCapabilities.is_simulated must be bool, got {type(self.is_simulated)}"
            )
        seen: set[str] = set()
        for spec in self.variables:
            if spec.key in seen:
                raise ValueError(f"duplicate variable key in capabilities: {spec.key}")
            seen.add(spec.key)
        if not self.version:
            digest = content_digest(
                {
                    "profile_id": self.profile_id,
                    "is_simulated": self.is_simulated,
                    "variables": [v.to_digest_dict() for v in self.variables],
                }
            )[:16]
            object.__setattr__(self, "version", digest)

    @property
    def simulated(self) -> bool:
        """PR #246 ``ChamberProfile.simulated`` alias."""
        return self.is_simulated

    def variable(self, key: str) -> VariableSpec | None:
        for spec in self.variables:
            if spec.key == key:
                return spec
        return None

    def require_variable(self, key: str) -> VariableSpec:
        spec = self.variable(key)
        if spec is None:
            raise DriverValidationError(
                "unknown_variable",
                key,
                f"{self.driver_id}: unknown variable {key!r}",
            )
        return spec

    def variable_keys(self) -> tuple[str, ...]:
        return tuple(v.key for v in self.variables)

    def setpoint_variables(self) -> tuple[VariableSpec, ...]:
        return tuple(v for v in self.variables if v.supports_setpoint)

    def writable_variables(self) -> tuple[VariableSpec, ...]:
        return tuple(v for v in self.variables if v.writable)

    def sensor_variables(self) -> tuple[VariableSpec, ...]:
        return tuple(v for v in self.variables if v.kind == "sensor")


ChamberProfile = DriverCapabilities


@dataclass(frozen=True)
class DriverReadback:
    """Point-in-time read-back of observed values, active setpoints, and modes."""

    driver_id: str
    at: float
    mono: float
    connected: bool
    values: Mapping[str, float | None]
    setpoints: Mapping[str, float]
    modes: Mapping[str, int] = field(default_factory=lambda: _EMPTY_MAPPING)
    quality: Mapping[str, Quality] = field(default_factory=lambda: _EMPTY_MAPPING)
    offline_variables: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        clean_values: dict[str, float | None] = {}
        for k, v in self.values.items():
            if v is None:
                clean_values[k] = None
            elif is_finite_number(v):
                clean_values[k] = float(v)
            else:
                raise ValueError(f"readback value for {k!r} must be finite or None, got {v!r}")
        clean_setpoints: dict[str, float] = {}
        for k, v in self.setpoints.items():
            if not is_finite_number(v):
                raise ValueError(f"readback setpoint for {k!r} must be finite, got {v!r}")
            clean_setpoints[k] = float(v)
        object.__setattr__(self, "values", MappingProxyType(clean_values))
        object.__setattr__(self, "setpoints", MappingProxyType(clean_setpoints))
        object.__setattr__(self, "modes", MappingProxyType(dict(self.modes)))
        object.__setattr__(self, "quality", MappingProxyType(dict(self.quality)))
        object.__setattr__(self, "offline_variables", tuple(self.offline_variables))


@dataclass(frozen=True)
class ApplyReceipt:
    """Result of applying one ``SetpointTarget`` to a ``ChamberDriver``."""

    variable: str
    requested_value: float
    applied_value: float | None
    previous_value: float | None
    state: ActionState
    at: float
    error: str | None = None
    error_code: str | None = None
    error_params: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "error_params", _freeze_mapping(self.error_params))
        object.__setattr__(self, "warnings", tuple(self.warnings))


def validate_target(
    spec: VariableSpec,
    target: SetpointTarget | float,
    *,
    current_value: float | None = None,
    rolling_hour_delta: float = 0.0,
) -> float:
    """Validate ``target`` against ``spec``'s writability, finite, hard, step, and rate bounds.

    Returns the validated ``float`` target value or raises ``DriverValidationError``.
    """
    value: object = target.value if isinstance(target, SetpointTarget) else target
    if not spec.writable:
        raise DriverValidationError(
            "read_only_variable",
            spec.key,
            f"{spec.key}: variable of kind {spec.kind!r} is read-only",
            requested=value,
        )
    if not is_finite_number(value):
        raise DriverValidationError(
            "non_finite_value",
            spec.key,
            f"{spec.key}: value must be a finite real number, got {value!r}",
            requested=value,
        )
    numeric = float(value)

    if spec.hard_min is not None and numeric < spec.hard_min:
        raise DriverValidationError(
            "hard_min",
            spec.key,
            f"{spec.key}={numeric} {spec.unit} below hard_min {spec.hard_min} {spec.unit}",
            requested=numeric,
            limit=spec.hard_min,
        )
    if spec.hard_max is not None and numeric > spec.hard_max:
        raise DriverValidationError(
            "hard_max",
            spec.key,
            f"{spec.key}={numeric} {spec.unit} above hard_max {spec.hard_max} {spec.unit}",
            requested=numeric,
            limit=spec.hard_max,
        )

    if spec.step is not None:
        origin = spec.hard_min if spec.hard_min is not None else 0.0
        steps = (numeric - origin) / spec.step
        if abs(steps - round(steps)) > 1e-9:
            raise DriverValidationError(
                "step_mismatch",
                spec.key,
                f"{spec.key}={numeric} does not align with step {spec.step} from {origin}",
                requested=numeric,
                limit=spec.step,
            )

    if current_value is not None and is_finite_number(current_value):
        delta = abs(numeric - float(current_value))
        if spec.max_step is not None and delta > spec.max_step + 1e-9:
            raise DriverValidationError(
                "max_step_exceeded",
                spec.key,
                f"{spec.key} step {delta:.4g} {spec.unit} exceeds max_step "
                f"{spec.max_step} {spec.unit}",
                requested=delta,
                limit=spec.max_step,
            )
        if spec.max_change_per_hour is not None:
            if not is_finite_number(rolling_hour_delta) or rolling_hour_delta < 0.0:
                raise DriverValidationError(
                    "non_finite_value",
                    spec.key,
                    f"{spec.key}: rolling_hour_delta must be finite and >= 0",
                    requested=rolling_hour_delta,
                )
            total = rolling_hour_delta + delta
            if delta > 0.0 and total > spec.max_change_per_hour + 1e-9:
                raise DriverValidationError(
                    "rate_limit_exceeded",
                    spec.key,
                    f"{spec.key} hourly change {total:.4g} {spec.unit}/h exceeds "
                    f"max_change_per_hour {spec.max_change_per_hour} {spec.unit}/h",
                    requested=total,
                    limit=spec.max_change_per_hour,
                )

    return numeric


class RollingRateTracker:
    """Rolling 1-hour accumulator of confirmed setpoint deltas per variable key.

    Splitting a large change into many small steps inside one hour still sums against
    ``max_change_per_hour`` (PR #246 §7).
    """

    def __init__(self, window_seconds: float = 3600.0) -> None:
        if not is_finite_number(window_seconds) or window_seconds <= 0.0:
            raise ValueError(f"window_seconds must be positive finite, got {window_seconds!r}")
        self.window_seconds = float(window_seconds)
        self._entries: dict[str, list[tuple[float, float]]] = {}

    def rolling_delta(self, key: str, now: float) -> float:
        """Pure read-only sum of deltas applied within the trailing window ending at ``now``."""
        if not is_finite_number(now):
            raise ValueError(f"timestamp must be finite, got {now!r}")
        cutoff = float(now) - self.window_seconds
        return sum(delta for ts, delta in self._entries.get(key, ()) if ts > cutoff + 1e-9)

    def record(self, key: str, delta: float, now: float) -> None:
        """Prune expired entries and record an applied ``abs(delta)`` at ``now``."""
        if not is_finite_number(now) or not is_finite_number(delta):
            raise ValueError(
                f"timestamp and delta must be finite, got now={now!r}, delta={delta!r}"
            )
        now_f = float(now)
        cutoff = now_f - self.window_seconds
        kept = [(ts, d) for ts, d in self._entries.get(key, ()) if ts > cutoff + 1e-9]
        abs_delta = abs(float(delta))
        if abs_delta > 0.0:
            kept.append((now_f, abs_delta))
        self._entries[key] = kept


# --- Class-level immutable ``is_simulated`` enforcement ---------------------------------------


def _class_declared_simulated(cls: type[Any]) -> tuple[bool, bool]:
    """Return ``(found, value)`` by walking class dicts only; never touches instance state or
    invokes descriptors/properties."""
    for klass in cls.__mro__:
        if "is_simulated" in klass.__dict__:
            raw = klass.__dict__["is_simulated"]
            if type(raw) is bool:
                return True, raw
            return True, False  # non-bool / descriptor / property fails closed
    return False, False


def is_driver_simulated(driver_or_cls: object) -> bool:
    """Authoritative check of whether a chamber driver is simulated.

    Inspects ONLY the driver class hierarchy—never the instance ``__dict__``, never properties
    or descriptors, and never environment/config flags. Fails closed to ``False`` on any
    missing, non-boolean, or tampered declaration.
    """
    cls = driver_or_cls if isinstance(driver_or_cls, type) else type(driver_or_cls)
    found, raw_value = _class_declared_simulated(cls)
    if not found:
        return False
    if cls in _DECLARED_SIMULATED:
        declared = _DECLARED_SIMULATED[cls]
        # Fail closed if someone bypassed metaclass __setattr__ via type.__setattr__
        if raw_value is not declared:
            return False
        return declared
    return raw_value


class _ChamberDriverMeta(type):
    """Metaclass enforcing that ``is_simulated`` is a literal, immutable class-level ``bool``."""

    def __new__(
        mcs,
        name: str,
        bases: tuple[type[Any], ...],
        namespace: dict[str, Any],
        **kwargs: Any,
    ) -> _ChamberDriverMeta:
        if "is_simulated" in namespace:
            raw = namespace["is_simulated"]
            if type(raw) is not bool:
                raise TypeError(
                    f"{name}.is_simulated must be a literal bool class attribute, "
                    f"got {type(raw).__name__}"
                )
        cls = super().__new__(mcs, name, bases, namespace, **kwargs)

        # Prevent subclassing a concrete real driver (e.g. AC5ChamberDriver) to flip True.
        declared_value = False
        if "is_simulated" in cls.__dict__:
            declared_value = cls.__dict__["is_simulated"]
        else:
            _, declared_value = _class_declared_simulated(cls)

        if declared_value is True:
            for ancestor in cls.__mro__[1:]:
                if (
                    isinstance(ancestor, _ChamberDriverMeta)
                    and ancestor.__dict__.get("_seal_non_simulated") is True
                    and not _DECLARED_SIMULATED.get(ancestor, False)
                ):
                    raise TypeError(
                        f"{name} cannot set is_simulated=True because {ancestor.__name__} "
                        f"is sealed as a non-simulated hardware driver"
                    )

        _DECLARED_SIMULATED[cls] = declared_value
        return cls

    def __setattr__(cls, name: str, value: Any) -> None:
        if name in ("is_simulated", "_seal_non_simulated"):
            raise AttributeError(
                f"{cls.__name__}.{name} is immutable and cannot be modified at runtime"
            )
        super().__setattr__(name, value)

    def __delattr__(cls, name: str) -> None:
        if name in ("is_simulated", "_seal_non_simulated"):
            raise AttributeError(
                f"{cls.__name__}.{name} is immutable and cannot be deleted at runtime"
            )
        super().__delattr__(name)


@runtime_checkable
class ChamberDriver(Protocol):
    """Uniform setpoint/telemetry contract implemented by real and simulated chamber drivers."""

    is_simulated: ClassVar[bool]

    @property
    def driver_id(self) -> str: ...

    def capabilities(self) -> DriverCapabilities: ...

    def connected(self) -> bool: ...

    async def read(self) -> DriverReadback: ...

    async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt: ...

    async def apply_setpoints(
        self, targets: Sequence[SetpointTarget]
    ) -> tuple[ApplyReceipt, ...]: ...


class BaseChamberDriver(metaclass=_ChamberDriverMeta):
    """Base class for chamber drivers with immutable class-level ``is_simulated`` guard."""

    is_simulated: ClassVar[bool] = False
    _seal_non_simulated: ClassVar[bool] = False

    def __getattribute__(self, name: str) -> Any:
        if name == "is_simulated":
            return is_driver_simulated(type(self))
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("is_simulated", "_seal_non_simulated"):
            raise AttributeError(
                f"{type(self).__name__}.{name} is a read-only class-level attribute"
            )
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in ("is_simulated", "_seal_non_simulated"):
            raise AttributeError(
                f"{type(self).__name__}.{name} is a read-only class-level attribute"
            )
        super().__delattr__(name)

    @property
    def driver_id(self) -> str:
        raise NotImplementedError

    def capabilities(self) -> DriverCapabilities:
        raise NotImplementedError

    def connected(self) -> bool:
        raise NotImplementedError

    async def read(self) -> DriverReadback:
        raise NotImplementedError

    async def apply_setpoint(self, target: SetpointTarget) -> ApplyReceipt:
        raise NotImplementedError

    async def apply_setpoints(self, targets: Sequence[SetpointTarget]) -> tuple[ApplyReceipt, ...]:
        """Validate every target upfront, then apply sequentially."""
        caps = self.capabilities()
        seen: set[str] = set()
        for target in targets:
            if target.variable in seen:
                raise DriverValidationError(
                    "duplicate_variable",
                    target.variable,
                    f"{self.driver_id}: duplicate target variable {target.variable!r} in batch",
                    requested=target.value,
                )
            seen.add(target.variable)
            spec = caps.require_variable(target.variable)
            validate_target(spec, target)

        receipts: list[ApplyReceipt] = []
        for target in targets:
            receipts.append(await self.apply_setpoint(target))
        return tuple(receipts)
