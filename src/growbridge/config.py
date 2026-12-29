import os
import secrets
import tomllib
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from growbridge.archive.models import Channel, RuleAction, below_minimum, check_level
from growbridge.ports import RESERVED_NAMES, UNKNOWN_DEVICE

DEFAULT_MODEL = "claude-opus-5-5"  # the model whose price is built in (agents/llm.py)
ProviderName = Literal["anthropic", "openai_compatible", "scripted", "claude_code"]
SUPPORTED_PROVIDERS: tuple[str, ...] = (
    "anthropic",
    "openai_compatible",
    "scripted",
    "claude_code",
)


def default_config() -> Path:
    return Path.home() / ".config" / "spiderfarmer-growbridge" / "config.toml"


class RoleModel(BaseModel):
    """Model configuration of one Auto Research role (architecture doc §11.7).

    Credentials never live here: the model client resolves them from the environment.
    """

    model_config = ConfigDict(extra="forbid")
    provider: ProviderName = "anthropic"
    model: str = DEFAULT_MODEL
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_tokens: int = Field(default=16000, ge=256, le=64000)
    max_calls: int = Field(default=20, ge=1)  # model calls in one run of the role
    max_seconds: float | None = Field(default=None, gt=0, le=3600)  # wall clock of one run
    tools: list[str] = Field(default_factory=list)  # empty: every tool the role allows
    data: list[str] = Field(default_factory=list)  # data kinds the role may read
    # USD per million tokens of ``model``, for the cost budget. Only the default model has a
    # built-in price, so any other model has to state its own.
    input_per_mtok: float | None = Field(default=None, ge=0)
    output_per_mtok: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _priced(self) -> "RoleModel":
        if (self.input_per_mtok is None) != (self.output_per_mtok is None):
            raise ValueError("input_per_mtok and output_per_mtok must be set together")
        if (
            self.provider != "scripted"
            and self.model != DEFAULT_MODEL
            and self.input_per_mtok is None
        ):
            raise ValueError(
                f"model {self.model!r} has no built-in price: set input_per_mtok and "
                "output_per_mtok (USD per million tokens)"
            )
        return self


class LiteratureLimits(BaseModel):
    """Per-run limits of the literature role's web tools (design 2026-12-10, §6.2)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    web_searches_per_run: int = Field(5, ge=1, le=20)
    fetches_per_run: int = Field(15, ge=1, le=50)
    max_source_bytes: int = Field(20_000_000, ge=100_000, le=100_000_000)
    max_text_chars: int = Field(2_000_000, ge=10_000, le=10_000_000)
    page_chars: int = Field(8000, ge=1000, le=20_000)
    fetch_timeout_seconds: float = Field(30, gt=0, le=120)


IdleLevels = dict[Channel, int]


def checked_idle(idle: IdleLevels | None) -> IdleLevels | None:
    """Idle levels hold light, exhaust and fan only, each within its range; never the pump."""
    for channel, level in (idle or {}).items():
        if channel is Channel.PUMP:
            raise ValueError("idle levels cannot name the pump")
        check_level(channel, level)
    return idle


def idle_actions(idle: IdleLevels | None) -> tuple[RuleAction, ...]:
    """The idle levels as actions, in channel order."""
    levels = idle or {}
    return tuple(RuleAction(channel=c, level=levels[c]) for c in Channel if c in levels)


class Greenhouse(BaseModel):
    """One greenhouse users can lock; ``device_id`` is the AC5 that controls it. ``idle`` are
    the levels its device is held at while no stage is current (design 2026-11-24)."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")
    name: str = Field(min_length=1, max_length=64)
    device_id: str = Field(min_length=1)
    idle: IdleLevels | None = None

    @field_validator("idle")
    @classmethod
    def _idle_levels(cls, value: IdleLevels | None) -> IdleLevels | None:
        return checked_idle(value)


def device_dir_name(device_id: str) -> str:
    """Safe single path component for per-device storage (normalizes BLE MAC colons)."""
    return device_id.replace(":", "_")


class DeviceConfig(BaseModel):
    """One device or simulated chamber managed by this process in multi-device mode."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
    kind: Literal["ac5", "simulated"] = "ac5"
    profile: str = Field(default="full-climate", min_length=1)
    without: list[str] = Field(default_factory=list)
    name: str | None = Field(default=None, min_length=1, max_length=64)
    greenhouse_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")
    idle: IdleLevels | None = None
    controls_enabled: bool | None = None
    auto_irrigation: bool | None = None
    stale_seconds: float | None = Field(default=None, ge=5, le=120)
    max_pump_seconds: float | None = Field(default=None, gt=0, le=60)
    pump_cooldown_seconds: float | None = Field(default=None, ge=0)
    exhaust_min_level: int | None = Field(default=None, ge=0, le=100)
    switch_light_outlet: bool | None = None
    light_outlet: int | None = Field(default=None, ge=1, le=5)
    exhaust_outlet: int | None = Field(default=None, ge=1, le=5)
    fan_outlet: int | None = Field(default=None, ge=1, le=5)
    pump_outlet: int | None = Field(default=None, ge=1, le=5)

    @field_validator("id")
    @classmethod
    def _not_reserved(cls, value: str) -> str:
        if (
            value in RESERVED_NAMES
            or value.lower() == UNKNOWN_DEVICE
            or value in (".", "..")
            or value.endswith(".")
        ):
            raise ValueError(f"reserved or unsafe device id {value!r}")
        return value

    @field_validator("idle")
    @classmethod
    def _idle_levels(cls, value: IdleLevels | None) -> IdleLevels | None:
        return checked_idle(value)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device: str = ""
    token: str = Field(min_length=24)
    data_dir: Path
    port: int = Field(default=8766, ge=1024, le=65535)
    controls_enabled: bool = False
    auto_irrigation: bool = False
    stale_seconds: float = Field(default=20, ge=5, le=120)
    max_pump_seconds: float = Field(default=5, gt=0, le=60)
    pump_cooldown_seconds: float = Field(default=60, ge=0)
    pump_outlet: int = Field(default=4, ge=1, le=5)
    light_outlet: int = Field(default=1, ge=1, le=5)
    # the light's mains plug is in light_outlet and DiAGRI switches it with the light
    switch_light_outlet: bool = False
    exhaust_outlet: int = Field(default=2, ge=1, le=5)
    # the lowest level the controller runs the exhaust at; 1 up to it is never planned or sent,
    # 0 (off) always is (design 2026-12-07-exhaust-minimum). 0 here: no minimum.
    exhaust_min_level: int = Field(default=0, ge=0, le=100)
    # result export: one run's output files at most, and one zip at most
    export_max_run_output_bytes: int = Field(default=200_000_000, gt=0)
    export_max_bytes: int = Field(default=1_000_000_000, gt=0)
    # the largest HTTP request body any route accepts; a larger one is refused with 413 unread
    max_request_body_bytes: int = Field(default=1_048_576, ge=65_536, le=16_777_216)
    fan_outlet: int = Field(default=3, ge=1, le=5)
    retention_days: int = Field(default=30, ge=1, le=365)
    # Optional Linux edge radio. SSH keys and known_hosts are provisioned separately.
    ble_ssh_host: str = Field(default="", pattern=r"^([A-Za-z0-9][A-Za-z0-9_.@:-]*)?$")
    ble_ssh_python: str = ""
    ble_ssh_identity: Path | None = None
    ble_ssh_known_hosts: Path | None = None
    # Auto Research (off by default: the daemon then behaves exactly as before).
    auto_research: bool = False
    lan_hosts: list[str] = Field(default_factory=list)  # addresses of the on-site entry
    overlay_hosts: list[str] = Field(default_factory=list)  # addresses of the overlay entry
    # The on-site entry has its own listener: a request is "LAN" only when it was accepted on
    # this address and port, never because of a Host header. Unset means no on-site entry.
    lan_bind: str = ""
    lan_port: int | None = Field(default=None, ge=1024, le=65535)
    report_time: str = Field(default="08:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    report_timezone: str = "UTC"
    roles: dict[str, RoleModel] = Field(default_factory=dict)
    # The guide asks NCBI Taxonomy for species by scientific name only; the email is sent only
    # when set, so NCBI can reach the operator if the deployment misbehaves.
    ncbi_lookup: bool = True
    ncbi_email: str | None = Field(default=None, pattern=r"^[^@\s]+@[^@\s]+$")
    # The literature role's paper search (OpenAlex, sent ncbi_email as its contact address),
    # web search and page fetching; off, those tools answer unavailable.
    literature_search: bool = True
    literature_limits: LiteratureLimits = Field(default_factory=LiteratureLimits)
    model_trace: bool = False  # record every model run as a JSONL trace under data_dir
    backup_dir: Path | None = None  # independent media for the SQLite online backups
    backup_interval_seconds: float = Field(default=6 * 3600, ge=60)
    # Compute service (CSC Roihu via FirecREST). Both unset: no templates, no compute service.
    # The FirecREST credentials and project settings are environment variables, never config.
    compute_templates_dir: Path | None = None  # one JSON file per reviewed job template
    compute_member: str | None = Field(default=None, min_length=1)  # CSC account jobs run as
    # Multi-user workbench (off by default): accounts with roles, greenhouse locks, owners.
    multi_user: bool = False
    # Lets a project's owner switch on, for some days, that model roles fill gaps in the research
    # design themselves (workflow/autonomy.py). Needs multi_user: a project must have an owner.
    autonomy_enabled: bool = False
    greenhouses: list[Greenhouse] = Field(default_factory=list)  # empty: the local device only
    # Multi-device / multi-chamber runtime (empty: single local device, N=1 legacy layout).
    devices: list[DeviceConfig] = Field(default_factory=list)
    chambers: list[DeviceConfig] = Field(default_factory=list)
    idle: IdleLevels | None = None  # idle levels of the implicit greenhouse (no registry)

    @field_validator("idle")
    @classmethod
    def _idle_levels(cls, value: IdleLevels | None) -> IdleLevels | None:
        return checked_idle(value)

    @field_validator("report_timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError) as error:
            raise ValueError(f"{value!r} is not a known time zone name") from error
        return value

    @model_validator(mode="after")
    def _devices_fit(self) -> "Settings":
        if self.devices and self.chambers:
            raise ValueError("set either devices or chambers, not both")
        configured = self.devices or self.chambers
        if configured:
            ids = [item.id for item in configured]
            if len(set(ids)) != len(ids):
                raise ValueError("configured device id values must be unique")
            dir_keys = [device_dir_name(item.id).casefold() for item in configured]
            if len(set(dir_keys)) != len(dir_keys):
                raise ValueError(
                    "configured device id values collide on case-insensitive storage paths"
                )
            gh_ids = [item.greenhouse_id for item in configured if item.greenhouse_id is not None]
            if len(set(gh_ids)) != len(gh_ids):
                raise ValueError("configured device greenhouse_id values must be unique")
            if not self.device:
                self.device = configured[0].id
            elif self.device not in set(ids):
                raise ValueError(
                    f"the primary device {self.device!r} is not in the configured devices"
                )
        elif not self.device:
            raise ValueError("device is required when no devices or chambers are configured")
        return self

    @model_validator(mode="after")
    def _registry_fits(self) -> "Settings":
        if self.ble_ssh_host and not Path(self.ble_ssh_python).is_absolute():
            raise ValueError("ble_ssh_python must be an absolute path on the edge device")
        houses = self.greenhouses
        for field in ("id", "device_id"):
            values = [getattr(house, field) for house in houses]
            if len(set(values)) != len(values):
                raise ValueError(f"greenhouse {field} values must be unique")
        if houses:
            registered = {house.device_id for house in houses}
            if self.device not in registered:
                raise ValueError(f"the local device {self.device!r} is not a registered greenhouse")
            for item in self.devices or self.chambers:
                if item.id not in registered:
                    raise ValueError(
                        f"configured device {item.id!r} is not a registered greenhouse"
                    )
        elif self.devices or self.chambers:
            resolved = self.greenhouse_registry()
            for field in ("id", "device_id"):
                values = [getattr(house, field) for house in resolved]
                if len(set(values)) != len(values):
                    raise ValueError(f"greenhouse {field} values must be unique")
        if houses and self.idle is not None:
            raise ValueError("with registered greenhouses, set idle on each greenhouse")
        return self

    @model_validator(mode="after")
    def _autonomy_has_owners(self) -> "Settings":
        if self.autonomy_enabled and not self.multi_user:
            raise ValueError("autonomy_enabled needs multi_user = true: only owners switch it on")
        return self

    @model_validator(mode="after")
    def _idle_runs(self) -> "Settings":
        """Each managed device's idle exhaust is off or at least its controller's minimum."""
        for spec in self.configured_devices():
            minimum = (
                self.exhaust_min_level if spec.exhaust_min_level is None else spec.exhaust_min_level
            )
            for action in self.idle_for(spec.id):
                if action.channel is Channel.EXHAUST and below_minimum(action.level, minimum):
                    raise ValueError(
                        f"idle exhaust {action.level} is below exhaust_min_level {minimum}: "
                        f"use 0 (off) or {minimum} to 100"
                    )
        return self

    def configured_devices(self) -> tuple[DeviceConfig, ...]:
        """Every device managed by this process, in configuration order (one entry for N=1)."""
        if self.devices:
            return tuple(self.devices)
        if self.chambers:
            return tuple(
                item
                if "kind" in item.model_fields_set
                else item.model_copy(update={"kind": "simulated"})
                for item in self.chambers
            )
        return (DeviceConfig.model_construct(id=self.device, kind="ac5", idle=self.idle),)

    @property
    def is_multi_device(self) -> bool:
        """True when this process manages more than one device cell."""
        return len(self.configured_devices()) > 1

    @property
    def device_ids(self) -> tuple[str, ...]:
        """Ids of every device managed by this process, in configuration order."""
        return tuple(spec.id for spec in self.configured_devices())

    def device_config(self, device_id: str) -> DeviceConfig:
        """Return the ``DeviceConfig`` for ``device_id``; raises ``KeyError`` if unknown."""
        for spec in self.configured_devices():
            if spec.id == device_id:
                return spec
        raise KeyError(f"unknown device {device_id!r}")

    def device_data_dir(self, device_id: str) -> Path:
        """Per-device storage directory: ``data_dir`` for N=1, ``data_dir/devices/<id>`` for N>1."""
        self.device_config(device_id)
        if not self.is_multi_device:
            return self.data_dir
        base = self.data_dir / "devices"
        target = base / device_dir_name(device_id)
        if target.resolve().parent != base.resolve():
            raise ValueError(f"invalid device storage path for {device_id!r}")
        return target

    def device_settings(self, device_id: str) -> "Settings":
        """Build a single-device ``Settings`` view for one cell's bridge and control service."""
        spec = self.device_config(device_id)
        overrides: dict[str, object] = {
            "device": spec.id,
            "data_dir": self.device_data_dir(spec.id),
            "devices": [],
            "chambers": [],
            "greenhouses": [],
            "idle": self._idle_levels_for(spec.id),
        }
        for field_name in (
            "controls_enabled",
            "auto_irrigation",
            "stale_seconds",
            "max_pump_seconds",
            "pump_cooldown_seconds",
            "exhaust_min_level",
            "switch_light_outlet",
            "light_outlet",
            "exhaust_outlet",
            "fan_outlet",
            "pump_outlet",
        ):
            value = getattr(spec, field_name)
            if value is not None:
                overrides[field_name] = value
        out = self.model_copy(update=overrides)
        mapping = [out.pump_outlet, out.light_outlet, out.exhaust_outlet, out.fan_outlet]
        if len(set(mapping)) != len(mapping):
            raise ValueError(f"device {spec.id!r}: each channel must have a separate outlet")
        return out

    def greenhouse_registry(self) -> tuple[Greenhouse, ...]:
        """The configured greenhouses, or one per managed device when none are listed."""
        if self.greenhouses:
            return tuple(self.greenhouses)
        configured = self.devices or self.chambers
        if configured:
            return tuple(
                Greenhouse(
                    id=spec.greenhouse_id or f"gh-{index:02d}",
                    name=spec.name or f"Greenhouse {index}",
                    device_id=spec.id,
                    idle=spec.idle,
                )
                for index, spec in enumerate(configured, 1)
            )
        return (Greenhouse(id="gh-01", name="Greenhouse 1", device_id=self.device, idle=self.idle),)

    def _idle_levels_for(self, device_id: str) -> IdleLevels | None:
        houses = [h for h in self.greenhouse_registry() if h.device_id == device_id]
        if houses and houses[0].idle is not None:
            return houses[0].idle
        for spec in self.devices or self.chambers:
            if spec.id == device_id and spec.idle is not None:
                return spec.idle
        return None

    def idle_for(self, device_id: str) -> tuple[RuleAction, ...]:
        """The idle levels of ``device_id``, ``()`` when it has none."""
        return idle_actions(self._idle_levels_for(device_id))

    def local_idle(self) -> tuple[RuleAction, ...]:
        """The idle levels of the local (primary) device, ``()`` when it has none."""
        return self.idle_for(self.device)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def load(path: Path | None = None) -> Settings:
    selected = (path or default_config()).expanduser().resolve()
    values = tomllib.loads(selected.read_text())
    values["data_dir"] = Path(values["data_dir"]).expanduser()
    if values.get("backup_dir") is not None:
        values["backup_dir"] = Path(values["backup_dir"]).expanduser()
    if values.get("compute_templates_dir") is not None:
        values["compute_templates_dir"] = Path(values["compute_templates_dir"]).expanduser()
    for key in ("ble_ssh_identity", "ble_ssh_known_hosts"):
        if values.get(key) is not None:
            values[key] = Path(values[key]).expanduser()
    settings = Settings(**values)
    mapping = [
        settings.pump_outlet,
        settings.light_outlet,
        settings.exhaust_outlet,
        settings.fan_outlet,
    ]
    if len(set(mapping)) != len(mapping):
        raise ValueError("Each device must have a separate outlet")
    for spec in settings.configured_devices():
        settings.device_settings(spec.id)
    return settings


def initialize(path: Path, device: str, enable_controls: bool = False) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = Path.home() / ".local" / "share" / "spiderfarmer-growbridge"
    # repr-independent TOML strings; JSON basic strings are valid TOML strings here.
    import json

    content = (
        f"device = {json.dumps(device)}\n"
        f"token = {json.dumps(secrets.token_urlsafe(32))}\n"
        f"data_dir = {json.dumps(str(data))}\n"
        f"controls_enabled = {str(enable_controls).lower()}\n"
        "auto_irrigation = false\n"
        "port = 8766\nmax_pump_seconds = 5\npump_cooldown_seconds = 60\n"
        "light_outlet = 1\nexhaust_outlet = 2\nfan_outlet = 3\npump_outlet = 4\n"
    )
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(content)
