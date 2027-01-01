"""Single-process 6-chamber simulated workbench assembler (default free-claim + optional 2+4).

Assembles six full-capability simulated growth chambers (``CH-01``..``CH-06``) inside a single
process over DiAGRI's multi-device ``DeviceCell`` runtime, wiring:

- Full chamber physics & crop growth (``ChamberFleet`` + ``GrowthChamber``): temperature, relative
  humidity, derived VPD, CO2, 4-channel LED spectrum & PPFD, irrigation & substrate VWC/EC/pH/pot
  weight, and sigmoidal crop growth;
- ``SimulatedChamberDriver`` per chamber + synchronized ``SimulatedTransport`` for ``DeviceCell``
  bridges and archive ingestion;
- Shared ``SharedImagerPool`` (RGB, multispectral, thermal, 3D) with fair multi-user queueing;
- Two chamber assignment modes:
  - ``free`` (default): all 6 chambers start unlocked/free while creating demo accounts
    (``alice`` and ``bob``) and their ready-to-use default projects (``research-8``, ``builtin``,
    simulated L2 governance); operators claim or release any subset of chambers dynamically via
    ``POST /wb/greenhouses/lock`` and ``POST /wb/greenhouses/{id}/release``;
  - ``2+4`` (``--preassign-2-4`` / ``--assignment 2+4``): preassigns ``CH-01``..``CH-02`` to
    ``alice`` and ``CH-03``..``CH-06`` to ``bob`` with running stages and seeded L2 demo records;
- Optional deterministic replayable fault script across 2 chambers (``CH-02`` and ``CH-05``);
- Fast-forward ticking and non-blocking smoke-run status summaries.

Dependency note:
To preserve DiAGRI's package layering rule (``sim/`` never imports ``runtime.py``, ``api.py``, or
``workflow/`` other than ``workflow.states``), callers inject ``runtime_builder`` (and optional
``app_builder`` / ``model_actions_builder``), matching ``runtime_health.run_simulated_stage``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import math
import os
import secrets
import socket
import sqlite3
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from growbridge.agents.harness import (
    BUILTIN_HARNESS_ALIAS,
    BUILTIN_HARNESS_NAME,
    CLAUDE_AGENT_SDK_ALIAS,
    CLAUDE_AGENT_SDK_NAME,
    SCRIPTED_HARNESS_NAME,
    AgentHarness,
    default_harness_registry,
)
from growbridge.agents.llm import ModelClient, build_model_client
from growbridge.agents.team_specs import TeamSpec, load_team_spec
from growbridge.archive.models import AuthorityLevel, Budget, Channel, RuleAction, SamplingPlan
from growbridge.config import DeviceConfig, RoleModel, Settings
from growbridge.control.agent_authority import (
    AgentAuthorityService,
    AgentWriteReceipt,
    AgentWriteRight,
    ChamberAssignment,
    ChamberDelegation,
    OperatorUndoDispatch,
    VariableSoftBound,
)
from growbridge.control.driver import ApplyReceipt, ChamberDriver, SetpointTarget
from growbridge.control.ledger import AgentWriteRecord
from growbridge.control.priority_gate import PriorityGate
from growbridge.ports import Actor, Denied
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.chamber_model import (
    ChamberSafetyLimits,
    ChamberSetpoints,
    ChamberTelemetry,
    CropParams,
    FaultEvent,
    FaultKind,
    SpectrumChannels,
    SubstrateState,
)
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import (
    HIGH_LIGHT,
    light_day,
    make_protocol,
    make_run_sheet,
    make_safety,
)
from growbridge.sim.fleet import (
    DEFAULT_CHAMBER_IDS,
    ActorContext,
    ActorRole,
    ChamberAllocation,
    ChamberFleet,
    PhotoperiodSchedule,
)
from growbridge.sim.guided_client import GuidedDesignModelClient
from growbridge.sim.phenotyping import (
    CaptureRequest,
    ImagerModality,
    PhenotypeCaptureRecord,
)
from growbridge.workflow.states import StageState

DEFAULT_PORT = 8765
DEFAULT_FAST_FORWARD = 60.0
DEFAULT_SEED = 42
DEFAULT_TEAM_SPEC = "research-8"
DEFAULT_HARNESS = BUILTIN_HARNESS_ALIAS
SUPPORTED_HARNESSES: tuple[str, ...] = (
    BUILTIN_HARNESS_ALIAS,
    SCRIPTED_HARNESS_NAME,
    CLAUDE_AGENT_SDK_NAME,
)
SUPPORTED_TEAM_SPECS: tuple[str, ...] = (
    "research-8",
    "classic-5",
    "steward-per-chamber",
)
HARNESS_ALIASES: Mapping[str, str] = {
    BUILTIN_HARNESS_ALIAS: BUILTIN_HARNESS_ALIAS,
    BUILTIN_HARNESS_NAME: BUILTIN_HARNESS_ALIAS,
    SCRIPTED_HARNESS_NAME: SCRIPTED_HARNESS_NAME,
    CLAUDE_AGENT_SDK_NAME: CLAUDE_AGENT_SDK_NAME,
    CLAUDE_AGENT_SDK_ALIAS: CLAUDE_AGENT_SDK_NAME,
}

DEFAULT_USER_A = "alice"
DEFAULT_USER_B = "bob"
DEFAULT_USER_A_CHAMBERS: tuple[str, ...] = ("CH-01", "CH-02")
DEFAULT_USER_B_CHAMBERS: tuple[str, ...] = ("CH-03", "CH-04", "CH-05", "CH-06")
DEFAULT_FAULT_CHAMBERS: tuple[str, ...] = ("CH-02", "CH-05")
ASSIGNMENT_FREE = "free"
ASSIGNMENT_TWO_PLUS_FOUR = "2+4"
DEFAULT_ASSIGNMENT = ASSIGNMENT_FREE
SUPPORTED_ASSIGNMENTS: tuple[str, ...] = (
    ASSIGNMENT_FREE,
    ASSIGNMENT_TWO_PLUS_FOUR,
)
AI_MODE_AUTO = "auto"
AI_MODE_LOCAL = "local"
AI_MODE_LIVE = "live"
DEFAULT_AI_MODE = AI_MODE_AUTO
SUPPORTED_AI_MODES: tuple[str, ...] = (
    AI_MODE_AUTO,
    AI_MODE_LOCAL,
    AI_MODE_LIVE,
)
DEFAULT_LOCAL_AGENT_POLL_SECONDS = 0.5
DEFAULT_LIVE_AGENT_POLL_SECONDS = 2.0
_AGENT_BURST_YIELD_SECONDS = 0.05
_MAX_AGENT_BURST_PASSES = 5
ASSIGNMENT_ALIASES: Mapping[str, str] = {
    ASSIGNMENT_FREE: ASSIGNMENT_FREE,
    ASSIGNMENT_TWO_PLUS_FOUR: ASSIGNMENT_TWO_PLUS_FOUR,
    "preassign-2-4": ASSIGNMENT_TWO_PLUS_FOUR,
    "preassign_2_4": ASSIGNMENT_TWO_PLUS_FOUR,
}
UNASSIGNED_FLEET_OWNER = "unassigned"
SIM_CLOCK_FILE = "sim_clock.json"
_RIGHT_NUMBER_STRIDE = 1_000_000
MIN_DEMO_SECRET_LENGTH = 12
AUTONOMY_DAYS = 14
STAGE_DURATION_SECONDS = 14 * 86400
MAX_SIM_SUBSTEP_SECONDS = 900.0
ROUND_LIGHT_LEVELS: tuple[int, ...] = (HIGH_LIGHT, 40, 40, HIGH_LIGHT)

log = logging.getLogger(__name__)

_CHAMBER_PRESETS: Mapping[str, tuple[ChamberSetpoints, float]] = {
    "CH-01": (
        ChamberSetpoints(
            temperature_c=22.0,
            humidity_rh=60.0,
            co2_ppm=800.0,
            ppfd_umol=360.0,
            spectrum=SpectrumChannels(red=0.52, blue=0.18, far_red=0.05, white=0.25),
        ),
        50.0,
    ),
    "CH-02": (
        ChamberSetpoints(
            temperature_c=23.5,
            humidity_rh=58.0,
            co2_ppm=780.0,
            ppfd_umol=280.0,
            spectrum=SpectrumChannels(red=0.35, blue=0.32, far_red=0.03, white=0.30),
        ),
        47.0,
    ),
    "CH-03": (
        ChamberSetpoints(
            temperature_c=21.0,
            humidity_rh=62.0,
            co2_ppm=850.0,
            ppfd_umol=340.0,
            spectrum=SpectrumChannels(red=0.45, blue=0.20, far_red=0.05, white=0.30),
        ),
        49.0,
    ),
    "CH-04": (
        ChamberSetpoints(
            temperature_c=22.5,
            humidity_rh=64.0,
            co2_ppm=900.0,
            ppfd_umol=260.0,
            spectrum=SpectrumChannels(red=0.42, blue=0.23, far_red=0.05, white=0.30),
        ),
        51.0,
    ),
    "CH-05": (
        ChamberSetpoints(
            temperature_c=24.0,
            humidity_rh=56.0,
            co2_ppm=950.0,
            ppfd_umol=300.0,
            spectrum=SpectrumChannels(red=0.48, blue=0.16, far_red=0.10, white=0.26),
        ),
        46.0,
    ),
    "CH-06": (
        ChamberSetpoints(
            temperature_c=20.5,
            humidity_rh=66.0,
            co2_ppm=760.0,
            ppfd_umol=400.0,
            spectrum=SpectrumChannels(red=0.50, blue=0.22, far_red=0.04, white=0.24),
        ),
        52.0,
    ),
}


def generate_runtime_secret() -> str:
    """Generate a cryptographically random runtime-only demo secret (>= 12 chars)."""
    return secrets.token_urlsafe(15)


def normalize_assignment_mode(mode: str) -> str:
    """Validate and normalize a chamber assignment mode (``free`` or ``2+4``)."""
    key = mode.strip().lower()
    canonical = ASSIGNMENT_ALIASES.get(key)
    if canonical is None:
        choices = ", ".join(SUPPORTED_ASSIGNMENTS)
        raise ValueError(f"unsupported assignment mode {mode!r}; expected one of: {choices}")
    return canonical


def normalize_ai_mode(mode: str) -> str:
    """Validate and normalize an AI engine mode (``auto``, ``local``, or ``live``)."""
    key = mode.strip().lower()
    if key not in SUPPORTED_AI_MODES:
        choices = ", ".join(SUPPORTED_AI_MODES)
        raise ValueError(f"unsupported ai_mode {mode!r}; expected one of: {choices}")
    return key


def load_role_models(path: Path) -> dict[str, RoleModel]:
    """Load per-role ``RoleModel`` settings from a TOML file (same format as ``dev_workbench``).

    Sanitizes Pydantic validation errors so accidental secret fields (e.g. ``api_key``) in a
    TOML file are never echoed into exception strings or stderr.
    """
    tables = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    roles: dict[str, RoleModel] = {}
    for name, table in tables.items():
        if not isinstance(table, Mapping):
            raise ValueError(f"invalid role configuration for {name!r}: expected a table") from None
        try:
            roles[name] = RoleModel(**table)
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(part) for part in err.get('loc', ())) or '<root>'}: "
                f"{err.get('msg', 'invalid')} ({err.get('type', 'validation_error')})"
                for err in exc.errors(include_url=False, include_input=False)
            )
            raise ValueError(f"invalid role configuration for {name!r}: {details}") from None
    return roles


def normalize_harness_name(name: str) -> str:
    """Validate and normalize a harness identifier to its canonical CLI name."""
    key = name.strip().lower()
    canonical = HARNESS_ALIASES.get(key)
    if canonical is None:
        choices = ", ".join(SUPPORTED_HARNESSES)
        raise ValueError(f"unsupported harness {name!r}; expected one of: {choices}")
    return canonical


def resolve_harness(name: str) -> tuple[str, AgentHarness]:
    """Validate ``name`` and instantiate its ``AgentHarness`` from the standard registry."""
    canonical = normalize_harness_name(name)
    harness = default_harness_registry().create(canonical)
    return canonical, harness


def resolve_team_spec(name_or_path: str) -> TeamSpec:
    """Load and validate a built-in team spec or TOML path."""
    return load_team_spec(name_or_path)


def default_l2_soft_bounds() -> dict[str, VariableSoftBound]:
    """Default delegated L2 soft operating bounds for a full-capability simulated chamber."""
    return {
        "air.temperature": VariableSoftBound(
            variable="air.temperature", soft_min=18.0, soft_max=26.0, max_changes_per_hour=6
        ),
        "air.humidity": VariableSoftBound(
            variable="air.humidity", soft_min=45.0, soft_max=75.0, max_changes_per_hour=6
        ),
        "air.co2": VariableSoftBound(
            variable="air.co2", soft_min=400.0, soft_max=980.0, max_changes_per_hour=6
        ),
        "light.ppfd": VariableSoftBound(
            variable="light.ppfd", soft_min=0.0, soft_max=500.0, max_changes_per_hour=6
        ),
        "light.spectrum.red": VariableSoftBound(
            variable="light.spectrum.red", soft_min=0.0, soft_max=1.0, max_changes_per_hour=6
        ),
        "light.spectrum.blue": VariableSoftBound(
            variable="light.spectrum.blue", soft_min=0.0, soft_max=1.0, max_changes_per_hour=6
        ),
        "light.spectrum.far_red": VariableSoftBound(
            variable="light.spectrum.far_red", soft_min=0.0, soft_max=1.0, max_changes_per_hour=6
        ),
        "light.spectrum.white": VariableSoftBound(
            variable="light.spectrum.white", soft_min=0.0, soft_max=1.0, max_changes_per_hour=6
        ),
        "irrigation.volume_ml": VariableSoftBound(
            variable="irrigation.volume_ml", soft_min=0.0, soft_max=300.0, max_changes_per_hour=4
        ),
    }


def deterministic_fault_script(
    fault_chambers: Sequence[str] = DEFAULT_FAULT_CHAMBERS,
) -> dict[str, tuple[FaultEvent, ...]]:
    """Build a deterministic, replayable fault script placed on 2 chambers by default.

    All fault windows start strictly after ``t = 0`` so startup and initial safety checks succeed
    deterministically before faults appear during fast-forward ticks.
    """
    targets = tuple(fault_chambers)
    if not targets:
        return {}
    script: dict[str, tuple[FaultEvent, ...]] = {}
    first = targets[0]
    script[first] = (
        FaultEvent(
            fault_id=f"fault-{first.lower()}-temp-stuck",
            kind=FaultKind.SENSOR_STUCK,
            start_offset_s=120.0,
            duration_s=600.0,
            target="temperature_c",
            description=f"{first} air temperature probe frozen",
        ),
        FaultEvent(
            fault_id=f"fault-{first.lower()}-lamp-degrade",
            kind=FaultKind.LAMP_DEGRADATION,
            start_offset_s=300.0,
            duration_s=1800.0,
            target="lamp",
            severity=0.65,
            description=f"{first} LED array output degraded to 65%",
        ),
    )
    if len(targets) >= 2:
        second = targets[1]
        script[second] = (
            FaultEvent(
                fault_id=f"fault-{second.lower()}-humi-offline",
                kind=FaultKind.PROBE_OFFLINE,
                start_offset_s=180.0,
                duration_s=600.0,
                target="humidity_rh",
                description=f"{second} humidity probe offline",
            ),
            FaultEvent(
                fault_id=f"fault-{second.lower()}-irrigation-fail",
                kind=FaultKind.IRRIGATION_FAILURE,
                start_offset_s=240.0,
                duration_s=1200.0,
                target="irrigation",
                severity=0.0,
                description=f"{second} irrigation valve blocked",
            ),
            FaultEvent(
                fault_id=f"fault-{second.lower()}-link-drop",
                kind=FaultKind.DISCONNECT_RECONNECT,
                start_offset_s=420.0,
                duration_s=180.0,
                target="link",
                description=f"{second} controller link drop then auto-reconnect",
            ),
        )
    return script


def bind_listen_socket(host: str = "127.0.0.1", port: int = 0) -> tuple[socket.socket, int]:
    """Bind a TCP listener socket (supporting ``port=0`` ephemeral allocation without TOCTOU)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(128)
        bound_port = int(sock.getsockname()[1])
    except BaseException:
        sock.close()
        raise
    return sock, bound_port


def pick_free_port(host: str = "127.0.0.1") -> int:
    """Select an available TCP port on ``host`` (used when ``--port 0`` is requested offline)."""
    sock, bound_port = bind_listen_socket(host, 0)
    sock.close()
    return bound_port


def is_fresh_data_dir(data_dir: Path) -> bool:
    """True when ``data_dir`` holds no existing SQLite databases from an earlier run."""
    return not data_dir.exists() or not any(data_dir.glob("*.sqlite3"))


def persist_sim_clock(data_dir: Path, clock: FakeClock) -> None:
    """Atomically save ``FakeClock`` state into ``data_dir/sim_clock.json`` for safe restart."""
    data_dir = Path(data_dir)
    if not data_dir.exists():
        return
    payload = json.dumps(
        {"wall": float(clock.now()), "mono": float(clock.monotonic())},
        sort_keys=True,
    )
    target = data_dir / SIM_CLOCK_FILE
    tmp_path = data_dir / f".{SIM_CLOCK_FILE}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, target)
    except OSError:
        log.warning("could not persist simulation clock to %s", target, exc_info=True)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)


def _max_sqlite_timestamp(db_path: Path, queries: Sequence[str]) -> float:
    if not db_path.is_file():
        return 0.0
    latest = 0.0
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            for sql in queries:
                try:
                    row = conn.execute(sql).fetchone()
                except sqlite3.Error:
                    continue
                if row and row[0] is not None:
                    value = float(row[0])
                    if math.isfinite(value) and value > latest:
                        latest = value
    except sqlite3.Error:
        return latest
    return latest


def restore_sim_clock(data_dir: Path) -> FakeClock:
    """Restore ``FakeClock`` when reopening a persisted ``--data-dir`` so time never steps back.

    Reads ``sim_clock.json`` if present and also scans ``workflow.sqlite3`` / ``archive.sqlite3``
    timestamps as a crash-safe fallback so ``ProjectAutonomy`` never revokes L2 with
    ``clock_changed`` and restarted runs never write timestamps earlier than prior runs.
    """
    data_dir = Path(data_dir)
    wall = START
    mono = 1000.0
    marker = data_dir / SIM_CLOCK_FILE
    if marker.is_file():
        try:
            saved = json.loads(marker.read_text(encoding="utf-8"))
            saved_wall = float(saved.get("wall", START))
            saved_mono = float(saved.get("mono", 1000.0))
            if math.isfinite(saved_wall) and saved_wall > wall:
                wall = saved_wall
            if math.isfinite(saved_mono) and saved_mono > mono:
                mono = saved_mono
        except (OSError, ValueError, TypeError):
            log.warning("ignoring unreadable sim clock marker %s", marker)

    db_latest = max(
        _max_sqlite_timestamp(
            data_dir / "workflow.sqlite3",
            (
                "SELECT MAX(at) FROM autonomy_switches",
                "SELECT MAX(at) FROM autonomy_sim_levels",
                "SELECT MAX(created_at) FROM wf_projects",
                "SELECT MAX(recorded_at) FROM wf_event_arrivals",
                "SELECT MAX(created_at) FROM model_actions",
                "SELECT MAX(updated_at) FROM wb_project_harness",
            ),
        ),
        _max_sqlite_timestamp(
            data_dir / "archive.sqlite3",
            ("SELECT MAX(at) FROM samples",),
        ),
    )
    if db_latest > wall:
        wall = db_latest
    mono = max(mono, 1000.0 + max(0.0, wall - START))
    restored = FakeClock(now=wall)
    restored.mono = mono
    return restored


@dataclass
class DemoAccount:
    """Runtime demo account and its assigned chambers/project (secret hidden from ``repr``)."""

    username: str
    secret: str = field(repr=False)
    role: str = "user"
    chambers: tuple[str, ...] = ()
    greenhouses: tuple[str, ...] = ()
    project_id: str | None = None
    project_name: str = ""
    stage_ids: dict[str, str] = field(default_factory=dict)
    experiment_ids: dict[str, str] = field(default_factory=dict)
    reused_existing: bool = False


@dataclass(frozen=True)
class SixChamberWorkbenchConfig:
    """Configuration for the single-process 6-chamber local simulated workbench."""

    data_dir: Path
    port: int = DEFAULT_PORT
    host: str = "127.0.0.1"
    fast_forward: float = DEFAULT_FAST_FORWARD
    faults: bool = False
    fault_chambers: tuple[str, ...] = DEFAULT_FAULT_CHAMBERS
    harness: str = DEFAULT_HARNESS
    team_spec: str = DEFAULT_TEAM_SPEC
    seed: int = DEFAULT_SEED
    assignment: str = DEFAULT_ASSIGNMENT
    ai_mode: str = DEFAULT_AI_MODE
    roles_path: Path | None = None
    claude_code: bool = False
    agent_poll_seconds: float | None = None
    user_a: str = DEFAULT_USER_A
    user_b: str = DEFAULT_USER_B
    user_a_secret: str | None = field(default=None, repr=False)
    user_b_secret: str | None = field(default=None, repr=False)
    sensor_noise: bool = True
    seed_initial_captures: bool = True
    seed_demo_actions: bool = True
    scrypt_n: int | None = None

    @property
    def assignment_mode(self) -> str:
        return normalize_assignment_mode(self.assignment)

    @property
    def is_preassigned_two_plus_four(self) -> bool:
        return self.assignment_mode == ASSIGNMENT_TWO_PLUS_FOUR

    def __post_init__(self) -> None:
        if not (0 <= self.port <= 65535):
            raise ValueError(f"port must be 0 or 1024..65535, got {self.port}")
        if self.port != 0 and self.port < 1024:
            raise ValueError(f"port must be 0 or 1024..65535, got {self.port}")
        if not math.isfinite(self.fast_forward) or self.fast_forward <= 0.0:
            raise ValueError(
                f"fast_forward must be a finite positive number, got {self.fast_forward}"
            )
        normalize_assignment_mode(self.assignment)
        normalize_ai_mode(self.ai_mode)
        normalize_harness_name(self.harness)
        resolve_team_spec(self.team_spec)
        if self.agent_poll_seconds is not None and (
            not math.isfinite(self.agent_poll_seconds) or self.agent_poll_seconds <= 0.0
        ):
            raise ValueError(
                "agent_poll_seconds must be a finite positive number, "
                f"got {self.agent_poll_seconds}"
            )
        if not self.user_a.strip() or not self.user_b.strip() or self.user_a == self.user_b:
            raise ValueError("user_a and user_b must be distinct non-empty usernames")
        for label, secret in (
            ("user_a_secret", self.user_a_secret),
            ("user_b_secret", self.user_b_secret),
        ):
            if secret is not None and len(secret) < MIN_DEMO_SECRET_LENGTH:
                raise ValueError(
                    f"{label} must be at least {MIN_DEMO_SECRET_LENGTH} characters long"
                )
        unknown_fault_targets = set(self.fault_chambers) - set(DEFAULT_CHAMBER_IDS)
        if unknown_fault_targets:
            raise ValueError(f"unknown fault chambers: {', '.join(sorted(unknown_fault_targets))}")


def build_six_chamber_settings(
    config: SixChamberWorkbenchConfig,
    *,
    resolved_port: int | None = None,
) -> Settings:
    """Build multi-device ``Settings`` for the 6 simulated chambers (``gh-01``..``gh-06``)."""
    port = (
        resolved_port
        if resolved_port is not None
        else (pick_free_port(config.host) if config.port == 0 else config.port)
    )
    preassign = config.is_preassigned_two_plus_four
    chambers = [
        DeviceConfig(
            id=cid,
            kind="simulated",
            profile="full-climate",
            name=(
                (
                    f"Chamber {idx:02d} ({config.user_a})"
                    if cid in DEFAULT_USER_A_CHAMBERS
                    else f"Chamber {idx:02d} ({config.user_b})"
                )
                if preassign
                else f"Chamber {idx:02d} (Simulated)"
            ),
            greenhouse_id=f"gh-{idx:02d}",
        )
        for idx, cid in enumerate(DEFAULT_CHAMBER_IDS, 1)
    ]
    is_local_ai = normalize_ai_mode(config.ai_mode) == AI_MODE_LOCAL
    roles = (
        {}
        if is_local_ai
        else (load_role_models(config.roles_path) if config.roles_path is not None else {})
    )
    return Settings(
        token=secrets.token_urlsafe(32),
        data_dir=Path(config.data_dir),
        port=port,
        lan_bind=config.host,
        lan_port=port,
        lan_hosts=["localhost", "127.0.0.1"],
        overlay_hosts=[],
        controls_enabled=True,
        auto_research=True,
        multi_user=True,
        autonomy_enabled=True,
        pump_cooldown_seconds=0,
        max_pump_seconds=30,
        stale_seconds=120,
        chambers=chambers,
        roles=roles,
        ncbi_lookup=not is_local_ai,
        literature_search=not is_local_ai,
    )


def sync_transport_from_telemetry(
    transport: SimulatedTransport,
    telemetry: ChamberTelemetry,
) -> None:
    """Project full ``GrowthChamber`` telemetry onto a ``DeviceCell``'s ``SimulatedTransport``."""
    sensor_map: Mapping[str, float | None] = {
        "temp": telemetry.temperature_c,
        "humi": telemetry.humidity_rh,
        "co2": telemetry.co2_ppm,
        "ppfd": telemetry.ppfd_umol,
        "vpd": telemetry.vpd_kpa,
        "soil_moisture": telemetry.soil_moisture_vwc_pct,
        "substrate_ec": telemetry.substrate_ec_ms_cm,
        "substrate_ph": telemetry.substrate_ph,
        "pot_weight": telemetry.pot_weight_g,
    }
    for key, value in sensor_map.items():
        transport.set_sensor(key, None if value is None else round(float(value), 3))


@dataclass
class SixChamberSimulation:
    """In-process 6-chamber physical/biological/phenotyping simulation backing the workbench."""

    config: SixChamberWorkbenchConfig
    clock: FakeClock
    fleet: ChamberFleet
    drivers: dict[str, SimulatedChamberDriver]
    transports: dict[str, SimulatedTransport]
    fault_script: dict[str, tuple[FaultEvent, ...]]
    harness_name: str
    harness: AgentHarness
    team_spec: TeamSpec
    initial_capture_requests: list[CaptureRequest] = field(default_factory=list)
    completed_captures: list[PhenotypeCaptureRecord] = field(default_factory=list)
    ticks_executed: int = 0

    @property
    def imager_pool(self):
        return self.fleet.imager_pool

    def actor_for(
        self, user_id: str, *, role: ActorRole = ActorRole.HUMAN_OPERATOR
    ) -> ActorContext:
        return ActorContext(actor_id=user_id, user_id=user_id, role=role)

    def sync_all_transports(self) -> dict[str, ChamberTelemetry]:
        """Read every chamber's current telemetry and project it onto its ``SimulatedTransport``."""
        readings: dict[str, ChamberTelemetry] = {}
        for cid, chamber in self.fleet.chambers.items():
            telemetry = chamber.read_telemetry()
            readings[cid] = telemetry
            sync_transport_from_telemetry(self.transports[cid], telemetry)
        return readings

    def queue_demo_captures(self) -> list[CaptureRequest]:
        """Submit initial RGB & multispectral capture requests across Alice's & Bob's chambers."""
        alice = self.actor_for(self.config.user_a, role=ActorRole.AI_AGENT)
        bob = self.actor_for(self.config.user_b, role=ActorRole.AI_AGENT)
        queued: list[CaptureRequest] = []
        for cid in DEFAULT_USER_A_CHAMBERS:
            queued.append(self.fleet.request_capture(cid, alice, ImagerModality.RGB))
        for cid in DEFAULT_USER_B_CHAMBERS[:2]:
            queued.append(self.fleet.request_capture(cid, bob, ImagerModality.RGB))
        queued.append(self.fleet.request_capture("CH-01", alice, ImagerModality.MULTISPECTRAL))
        queued.append(self.fleet.request_capture("CH-03", bob, ImagerModality.MULTISPECTRAL))
        self.initial_capture_requests.extend(queued)
        return queued

    def advance(self, seconds: float) -> list[PhenotypeCaptureRecord]:
        """Advance shared clock, 6 chambers, and shared imager pool, then sync transports."""
        if seconds <= 0.0:
            self.sync_all_transports()
            return []
        step_size = min(seconds, MAX_SIM_SUBSTEP_SECONDS)
        completed = self.fleet.advance(seconds, step_seconds=step_size)
        self.completed_captures.extend(completed)
        self.sync_all_transports()
        return completed

    def active_faults_by_chamber(self) -> dict[str, list[str]]:
        elapsed = self.fleet.elapsed_seconds
        return {
            cid: [event.fault_id for event in events if event.is_active(elapsed)]
            for cid, events in self.fault_script.items()
        }


def build_six_chamber_simulation(
    config: SixChamberWorkbenchConfig,
    *,
    clock: FakeClock | None = None,
) -> SixChamberSimulation:
    """Create the 6-chamber ``ChamberFleet``, ``SimulatedChamberDriver``s, and transports."""
    if clock is not None:
        sim_clock = clock
    elif is_fresh_data_dir(Path(config.data_dir)):
        sim_clock = FakeClock(now=START)
    else:
        sim_clock = restore_sim_clock(Path(config.data_dir))
    harness_name, harness = resolve_harness(config.harness)
    team_spec = resolve_team_spec(config.team_spec)
    fault_script = deterministic_fault_script(config.fault_chambers) if config.faults else {}
    photoperiod = PhotoperiodSchedule()
    preassign = config.is_preassigned_two_plus_four
    allocations: list[ChamberAllocation] = []
    for idx, cid in enumerate(DEFAULT_CHAMBER_IDS, 1):
        if preassign:
            owner = config.user_a if cid in DEFAULT_USER_A_CHAMBERS else config.user_b
            exp_id = f"exp-{owner}-{cid.lower()}"
        else:
            owner = UNASSIGNED_FLEET_OWNER
            exp_id = f"exp-free-{cid.lower()}"
        setpoints, initial_vwc = _CHAMBER_PRESETS[cid]
        allocations.append(
            ChamberAllocation(
                chamber_id=cid,
                owner_user_id=owner,
                experiment_id=exp_id,
                treatment_id=f"trt-{idx:02d}",
                protocol_factors={"ppfd_umol": setpoints.ppfd_umol},
                photoperiod=photoperiod,
                initial_setpoints=setpoints,
                crop_params=CropParams(),
                initial_substrate=SubstrateState(moisture_vwc_pct=initial_vwc),
                faults=fault_script.get(cid, ()),
                ai_write_enabled=True,
            )
        )
    fleet = ChamberFleet(
        tuple(allocations),
        clock=sim_clock,
        seed=config.seed,
        safety_limits=ChamberSafetyLimits(),
        sensor_noise=config.sensor_noise,
    )
    drivers: dict[str, SimulatedChamberDriver] = {}
    transports: dict[str, SimulatedTransport] = {}
    for cid, chamber in fleet.chambers.items():
        drivers[cid] = SimulatedChamberDriver(chamber=chamber)
        transport = SimulatedTransport()
        sync_transport_from_telemetry(transport, chamber.read_telemetry())
        transports[cid] = transport

    return SixChamberSimulation(
        config=config,
        clock=sim_clock,
        fleet=fleet,
        drivers=drivers,
        transports=transports,
        fault_script=fault_script,
        harness_name=harness_name,
        harness=harness,
        team_spec=team_spec,
    )


class _AutonomyStatusCompat:
    """Compat wrapper adding ``.active`` to ``AutonomyStatus`` for ``agents_status.py`` on main."""

    def __init__(self, status: Any) -> None:
        self._status = status

    @property
    def active(self) -> bool:
        return bool(getattr(self._status, "state", None) == "on")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._status, name)


class _AutonomyCompatProxy:
    """Instance-scoped proxy for ``ProjectAutonomy`` ensuring ``status(pid).active`` works."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def status(self, project_id: str) -> Any:
        status = self._inner.status(project_id)
        if hasattr(status, "active"):
            return status
        return _AutonomyStatusCompat(status)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _MultiChamberLedgerAdapter:
    """Ledger adapter over per-chamber control ledgers matching ``ModelActionLedger``."""

    def __init__(self, services: Mapping[str, AgentAuthorityService]) -> None:
        self._services = services

    def _ledgers(self) -> tuple[Any, ...]:
        return tuple(svc.ledger for svc in self._services.values())

    def agent_write(self, request_id: str) -> AgentWriteRecord | None:
        for ledger in self._ledgers():
            record = ledger.agent_write(request_id)
            if record is not None:
                return record
        return None

    def agent_write_by_action(self, model_action_id: str) -> AgentWriteRecord | None:
        for ledger in self._ledgers():
            record = ledger.agent_write_by_action(model_action_id)
            if record is not None:
                return record
        return None

    def update_agent_write(self, request_id: str, **kwargs: Any) -> None:
        for ledger in self._ledgers():
            if ledger.agent_write(request_id) is not None:
                with ledger.transaction():
                    ledger.update_agent_write(request_id, **kwargs)
                return

    @contextlib.contextmanager
    def transaction(self):
        # Each chamber has its own SQLite database; ``update_agent_write`` enters the owning
        # chamber ledger's transaction directly so reconciliation never nests cross-DB locks.
        yield


class MultiChamberAuthorityService:
    """Per-chamber router over isolated ``AgentAuthorityService`` instances (one per cell).

    Each chamber's ``AgentAuthorityService`` is bound directly to its own ``DeviceCell`` ledger
    (``devices/<cid>/control.sqlite3``) and ``PriorityGate``, preventing cross-chamber interlock
    blast radius and ensuring human takeover/manual/hand/test rights on ``CH-02``..``CH-06`` are
    enforced identically to ``CH-01``.

    External agent right numbers are encoded deterministically as
    ``slot * _RIGHT_NUMBER_STRIDE + local_number`` so ``get_agent_right(number)`` and
    ``revoke_agent_right(number)`` never collide across chambers even without ``device_id``.
    """

    def __init__(
        self,
        services: Mapping[str, AgentAuthorityService],
        *,
        default_device_id: str | None = None,
    ) -> None:
        if not services:
            raise ValueError("MultiChamberAuthorityService requires at least one chamber service")
        self._services: dict[str, AgentAuthorityService] = dict(services)
        self._default_id = (
            default_device_id if default_device_id in self._services else next(iter(self._services))
        )
        self._device_to_slot: dict[str, int] = {
            cid: idx for idx, cid in enumerate(self._services, 1)
        }
        self._slot_to_device: dict[int, str] = {
            idx: cid for cid, idx in self._device_to_slot.items()
        }
        self._ledger_adapter = _MultiChamberLedgerAdapter(self._services)

    @property
    def ledger(self) -> _MultiChamberLedgerAdapter:
        """Multi-chamber ledger adapter compatible with ``ModelActionLedger``."""
        return self._ledger_adapter

    @property
    def services(self) -> Mapping[str, AgentAuthorityService]:
        return dict(self._services)

    def for_device(self, device_id: str) -> AgentAuthorityService:
        """Return the dedicated ``AgentAuthorityService`` for ``device_id``."""
        if device_id not in self._services:
            raise KeyError(f"unknown chamber authority service {device_id!r}")
        return self._services[device_id]

    def _route(self, device_id: str) -> AgentAuthorityService:
        return self._services.get(device_id, self._services[self._default_id])

    def _encode_right_number(self, device_id: str, local_number: int) -> int:
        slot = self._device_to_slot.get(device_id)
        if slot is None or local_number <= 0:
            return local_number
        return slot * _RIGHT_NUMBER_STRIDE + local_number

    def _decode_right_number(
        self, number: int, *, device_id: str | None = None
    ) -> tuple[str | None, int]:
        if number >= _RIGHT_NUMBER_STRIDE:
            slot, local = divmod(number, _RIGHT_NUMBER_STRIDE)
            encoded_device = self._slot_to_device.get(slot)
            if encoded_device is not None and local > 0:
                if device_id is not None and encoded_device != device_id:
                    # Cross-chamber right number: keep raw number so target ledger rejects it.
                    return device_id, number
                return encoded_device, local
        return device_id, number

    def _wrap_right(self, right: AgentWriteRight) -> AgentWriteRight:
        return right.model_copy(
            update={"number": self._encode_right_number(right.device_id, right.number)}
        )

    def bind_control_service(self, control_service: Any) -> None:
        self._route(str(control_service.device_id)).bind_control_service(control_service)

    def assign_chamber(self, assignment: ChamberAssignment) -> None:
        self._route(assignment.device_id).assign_chamber(assignment)

    def unassign_chamber(self, device_id: str) -> None:
        self._route(device_id).unassign_chamber(device_id)

    def assignment_of(self, device_id: str) -> ChamberAssignment | None:
        return self._route(device_id).assignment_of(device_id)

    def gate_for(self, device_id: str) -> PriorityGate:
        return self._route(device_id).gate_for(device_id)

    def set_protection_active(self, device_id: str, variable: str, active: bool = True) -> None:
        self._route(device_id).set_protection_active(device_id, variable, active=active)

    def protected_variables(self, device_id: str) -> frozenset[str]:
        return self._route(device_id).protected_variables(device_id)

    def grant_agent_right(
        self,
        *,
        driver: ChamberDriver,
        project_id: str,
        agent_role: str,
        run_id: str,
        delegation: ChamberDelegation,
        expires_at: float,
        variables: Sequence[str] | None = None,
        role_holds_chamber_right: bool = False,
        actor: Actor | None = None,
    ) -> AgentWriteRight:
        right = self._route(driver.driver_id).grant_agent_right(
            driver=driver,
            project_id=project_id,
            agent_role=agent_role,
            run_id=run_id,
            delegation=delegation,
            expires_at=expires_at,
            variables=variables,
            role_holds_chamber_right=role_holds_chamber_right,
            actor=actor,
        )
        return self._wrap_right(right)

    def get_agent_right(
        self, number: int, *, device_id: str | None = None
    ) -> AgentWriteRight | None:
        target_dev, local_num = self._decode_right_number(number, device_id=device_id)
        if target_dev is not None:
            right = self._route(target_dev).get_agent_right(local_num)
            return None if right is None else self._wrap_right(right)
        matches = [
            self._wrap_right(right)
            for svc in self._services.values()
            if (right := svc.get_agent_right(local_num)) is not None
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(
                f"agent right #{number} exists on multiple chambers; pass device_id explicitly"
            )
        return None

    def active_agent_right(self, device_id: str) -> AgentWriteRight | None:
        right = self._route(device_id).active_agent_right(device_id)
        return None if right is None else self._wrap_right(right)

    async def revoke_agent_right(
        self,
        number: int,
        *,
        device_id: str | None = None,
        reason: str = "revoked",
        revoked_by: str | None = None,
    ) -> None:
        target_dev, local_num = self._decode_right_number(number, device_id=device_id)
        if target_dev is not None:
            await self._route(target_dev).revoke_agent_right(
                local_num, reason=reason, revoked_by=revoked_by
            )
            return
        owners = [
            svc for svc in self._services.values() if svc.get_agent_right(local_num) is not None
        ]
        if len(owners) > 1:
            raise ValueError(
                f"agent right #{number} exists on multiple chambers; pass device_id explicitly"
            )
        if owners:
            await owners[0].revoke_agent_right(local_num, reason=reason, revoked_by=revoked_by)

    def evaluate_setpoint(
        self,
        *,
        right_number: int,
        driver: ChamberDriver,
        target: SetpointTarget,
        actor: Actor,
        current_value: float | None,
        inside_gate: bool = False,
    ) -> tuple[AgentWriteRight, AuthorityLevel, bool]:
        _, local_num = self._decode_right_number(right_number, device_id=driver.driver_id)
        right, level, out_of_scope = self._route(driver.driver_id).evaluate_setpoint(
            right_number=local_num,
            driver=driver,
            target=target,
            actor=actor,
            current_value=current_value,
            inside_gate=inside_gate,
        )
        return self._wrap_right(right), level, out_of_scope

    async def submit_agent_setpoint(
        self,
        *,
        right_number: int,
        driver: ChamberDriver,
        target: SetpointTarget,
        actor: Actor,
        request_id: str | None = None,
        model_action_id: str = "",
        out_of_scope_guard: Callable[[str], None] | None = None,
    ) -> AgentWriteReceipt:
        _, local_num = self._decode_right_number(right_number, device_id=driver.driver_id)
        receipt = await self._route(driver.driver_id).submit_agent_setpoint(
            right_number=local_num,
            driver=driver,
            target=target,
            actor=actor,
            request_id=request_id,
            model_action_id=model_action_id,
            out_of_scope_guard=out_of_scope_guard,
        )
        return replace(
            receipt,
            right_number=self._encode_right_number(receipt.device_id, receipt.right_number),
        )

    async def submit_operator_undo(
        self,
        *,
        driver: ChamberDriver,
        project_id: str,
        variable: str,
        target_value: float,
        expected_current: float | None,
        actor: Actor,
        reason: str,
        request_id: str,
        model_action_id: str,
        force: bool = False,
    ) -> OperatorUndoDispatch:
        return await self._route(driver.driver_id).submit_operator_undo(
            driver=driver,
            project_id=project_id,
            variable=variable,
            target_value=target_value,
            expected_current=expected_current,
            actor=actor,
            reason=reason,
            request_id=request_id,
            model_action_id=model_action_id,
            force=force,
        )

    async def human_takeover(
        self,
        device_id: str,
        actor: Actor,
        *,
        reason: str = "human_takeover",
    ) -> tuple[int, ...]:
        revoked = await self._route(device_id).human_takeover(device_id, actor, reason=reason)
        return tuple(self._encode_right_number(device_id, num) for num in revoked)

    def human_handback(self, device_id: str, actor: Actor) -> None:
        self._route(device_id).human_handback(device_id, actor)

    def settle_unknown_agent_writes(
        self, device_id: str, actor: Actor, *, note: str = ""
    ) -> list[AgentWriteRecord]:
        return self._route(device_id).settle_unknown_agent_writes(device_id, actor, note=note)

    def is_taken_over(self, device_id: str) -> bool:
        return self._route(device_id).is_taken_over(device_id)

    async def apply_protection_write(
        self,
        driver: ChamberDriver,
        target: SetpointTarget,
        *,
        hold_protection: bool = True,
    ) -> ApplyReceipt:
        return await self._route(driver.driver_id).apply_protection_write(
            driver, target, hold_protection=hold_protection
        )

    def reconcile_startup(self) -> list[AgentWriteRecord]:
        settled: list[AgentWriteRecord] = []
        for svc in self._services.values():
            settled.extend(svc.reconcile_startup())
        return settled


def _build_project_owner_check(runtime: Any) -> Callable[[Actor, str], None] | None:
    """Enforce multi-user project ownership on chamber handback / unknown-write settlement."""
    access = getattr(runtime.workflow, "access", None)
    if access is None:
        return None

    def _check(actor: Actor, project_id: str) -> None:
        def _hidden() -> Denied:
            return Denied(
                "state",
                f"unknown project {project_id}",
                reason="record_not_found",
                params={"record_kind": "project", "record_id": project_id},
            )

        access.require_project(actor, project_id, _hidden)

    return _check


def _build_dynamic_chamber_assignment(
    runtime: Any,
    accounts: Mapping[str, DemoAccount],
) -> Callable[[str], ChamberAssignment | None]:
    """Resolve live chamber-to-project ownership from active stages and greenhouse locks.

    Priority:
    1. An active workflow stage on ``device_id`` authoritatively binds the chamber to its project.
    2. Otherwise, when an operator holds the chamber's greenhouse lock, bind it to that operator's
       active project (latest ``wf_projects`` row owned by the holder, falling back to the demo
       account's ``project_id``).
    3. Otherwise the chamber is unlocked/free and returns ``None``.
    """
    locks = getattr(getattr(runtime, "access_parts", None), "locks", None)
    store = runtime.workflow.store

    def _lookup(device_id: str) -> ChamberAssignment | None:
        active = runtime.workflow.active_stage(device_id)
        if active is not None:
            owner = store.project_owner(active.project_id) or "operator"
            return ChamberAssignment(
                device_id=device_id,
                project_id=active.project_id,
                assigned_by=owner,
                assigned_at=float(active.started_at or 0.0),
            )
        if locks is None:
            return None
        holder = locks.holder_of_device(device_id)
        if not holder:
            return None
        project_id: str | None = None
        row = store.db.one(
            "SELECT id FROM wf_projects WHERE owner = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (holder,),
        )
        if row is not None:
            project_id = str(row["id"])
        else:
            account = accounts.get(holder)
            if account is not None and account.project_id:
                project_id = account.project_id
        if not project_id:
            return None
        locked_at = locks.locked_at(device_id)
        return ChamberAssignment(
            device_id=device_id,
            project_id=project_id,
            assigned_by=holder,
            assigned_at=float(locked_at if locked_at is not None else runtime.clock.now()),
        )

    return _lookup


class DynamicChamberDelegations(Mapping[tuple[str, str], ChamberDelegation]):
    """Live ``(project_id, device_id) -> ChamberDelegation`` view backed by dynamic chamber
    assignments and project simulated-authority level.

    Supports both mapping access (``wb.delegations[(pid, cid)]``) and callable resolution
    (``delegations(pid, cid)``) so dynamically claimed chambers immediately receive L2 soft bounds
    and released chambers immediately lose delegation.
    """

    def __init__(
        self,
        authority: MultiChamberAuthorityService,
        device_ids: Sequence[str],
        level_resolver: Callable[[str], AuthorityLevel],
        soft_bounds_factory: Callable[[], dict[str, VariableSoftBound]] = default_l2_soft_bounds,
    ) -> None:
        self._authority = authority
        self._device_ids = tuple(device_ids)
        self._level_resolver = level_resolver
        self._soft_bounds_factory = soft_bounds_factory

    def _resolve(self, project_id: str, device_id: str) -> ChamberDelegation | None:
        if device_id not in self._device_ids:
            return None
        assignment = self._authority.assignment_of(device_id)
        if assignment is None or assignment.project_id != project_id:
            return None
        level = self._level_resolver(project_id)
        return ChamberDelegation(
            project_id=project_id,
            device_id=device_id,
            authority_level=level,
            soft_bounds=dict(self._soft_bounds_factory()),
        )

    def __call__(self, project_id: str, device_id: str) -> ChamberDelegation | None:
        return self._resolve(project_id, device_id)

    def __getitem__(self, key: tuple[str, str]) -> ChamberDelegation:
        if not isinstance(key, tuple) or len(key) != 2:
            raise KeyError(key)
        delegation = self._resolve(key[0], key[1])
        if delegation is None:
            raise KeyError(key)
        return delegation

    def __iter__(self):
        for cid in self._device_ids:
            assignment = self._authority.assignment_of(cid)
            if assignment is not None:
                yield (assignment.project_id, cid)

    def __len__(self) -> int:
        return sum(1 for _ in self)


def _install_lock_release_cleanup(
    runtime: Any,
    authority: MultiChamberAuthorityService,
) -> None:
    """Revoke stale AI write rights and clear takeover lockout when a greenhouse is released.

    Wrapped on the ``runtime.access_parts.locks`` instance so releasing a chamber never leaks an
    active ``RightKind.AGENT`` or human-takeover lock to the next user who claims that chamber.
    """
    locks = getattr(getattr(runtime, "access_parts", None), "locks", None)
    if locks is None or getattr(locks, "_six_chamber_release_wrapped", False):
        return
    orig_release = locks.release

    async def _release_with_cleanup(
        greenhouse_id: str,
        actor: str,
        *,
        force: bool = False,
        note: str = "",
        plants_removed: bool = False,
    ) -> None:
        device_id = locks.greenhouse(greenhouse_id).device_id
        await orig_release(
            greenhouse_id,
            actor,
            force=force,
            note=note,
            plants_removed=plants_removed,
        )
        if device_id in authority.services:
            active_right = authority.active_agent_right(device_id)
            if active_right is not None:
                await authority.revoke_agent_right(
                    active_right.number,
                    device_id=device_id,
                    reason="greenhouse_released",
                    revoked_by=actor,
                )
            if authority.is_taken_over(device_id):
                svc = authority.for_device(device_id)
                with svc.ledger.transaction():
                    svc.ledger.handback_chamber_to_agent(device_id, actor, runtime.clock.now())

    locks.release = _release_with_cleanup
    locks._six_chamber_release_wrapped = True


def _wire_l2_authority(
    runtime: Any,
    sim: SixChamberSimulation,
    accounts: Mapping[str, DemoAccount],
    model_actions_builder: Callable[..., Any] | None = None,
) -> tuple[MultiChamberAuthorityService, DynamicChamberDelegations, Any]:
    """Attach per-chamber L2 ``AgentAuthorityService`` instances, dynamic delegations & imagers."""
    autonomy = runtime.workflow.autonomy
    autonomy_check = (
        (lambda pid: autonomy.is_on(pid)) if autonomy is not None else (lambda _pid: False)
    )
    level_resolver = (
        (lambda pid: autonomy.sim_level(pid))
        if autonomy is not None
        else (lambda _pid: AuthorityLevel.L0)
    )
    owner_check = _build_project_owner_check(runtime)
    dynamic_assignment = _build_dynamic_chamber_assignment(runtime, accounts)

    per_chamber: dict[str, AgentAuthorityService] = {}
    for cid, cell in runtime.cells.items():
        svc = AgentAuthorityService(
            cell.control.ledger,
            runtime.clock,
            autonomy_check=autonomy_check,
            level_resolver=level_resolver,
            chamber_assignment=dynamic_assignment,
            project_owner_check=owner_check,
        )
        svc.bind_control_service(cell.control)
        per_chamber[cid] = svc

    authority = MultiChamberAuthorityService(per_chamber)
    delegations = DynamicChamberDelegations(authority, tuple(runtime.cells), level_resolver)
    _install_lock_release_cleanup(runtime, authority)

    authority.reconcile_startup()

    model_actions = None
    if model_actions_builder is not None:
        model_actions = model_actions_builder(
            runtime.workflow.db,
            runtime.clock,
            autonomy_check=autonomy_check,
            access=getattr(runtime.workflow, "access", None),
        )
        if hasattr(model_actions, "reconcile_pending"):
            model_actions.reconcile_pending(authority.ledger)

    runtime.chamber_drivers = sim.drivers
    runtime.chamber_authorities = dict(per_chamber)
    runtime.agent_authority = authority
    runtime.chamber_delegations = delegations
    runtime.imagers = sim.imager_pool
    if model_actions is not None:
        runtime.model_actions = model_actions
    if autonomy is not None and not isinstance(autonomy, _AutonomyCompatProxy):
        runtime.workflow.autonomy = _AutonomyCompatProxy(autonomy)
    return authority, delegations, model_actions


def _demo_controller_role(team_spec: TeamSpec) -> str:
    """Pick the configured role that holds chamber setpoint rights (fallback ``controller``)."""
    for name, role in team_spec.roles.items():
        if role.holds_chamber_right:
            return name
    return "controller"


async def _seed_demo_l2_actions(
    runtime: Any,
    sim: SixChamberSimulation,
    accounts: Mapping[str, DemoAccount],
    authority: MultiChamberAuthorityService,
    delegations: Mapping[tuple[str, str], ChamberDelegation],
    model_actions: Any | None,
) -> None:
    """Seed realistic L2 simulated-chamber setpoint writes on fresh startup via the real
    ``ModelActionLedger`` + ``MultiChamberAuthorityService`` pipeline so operators immediately
    see auditable actions (both in-scope and out-of-scope pending review) ready for one-click
    undo and atomic chamber takeover in the workbench right inspector."""
    if model_actions is None or not hasattr(model_actions, "execute_agent_setpoint"):
        return

    role = _demo_controller_role(sim.team_spec)
    model_actor = Actor(kind="model", id=role)
    expires_at = runtime.clock.now() + STAGE_DURATION_SECONDS

    demo_plan: tuple[tuple[str, str, tuple[tuple[str, float, str], ...]], ...] = (
        (
            sim.config.user_a,
            "CH-01",
            (
                (
                    "air.temperature",
                    22.4,
                    "Demo L2 routine trim: raise CH-01 canopy temperature +0.4 C to stabilize VPD",
                ),
                (
                    "air.co2",
                    1020.0,
                    "Demo L2 out-of-scope enrichment: elevate CH-01 CO2 to 1020 ppm "
                    "(pending operator review)",
                ),
            ),
        ),
        (
            sim.config.user_b,
            "CH-03",
            (
                (
                    "air.temperature",
                    21.4,
                    "Demo L2 routine trim: raise CH-03 canopy temperature +0.4 C "
                    "for leaf expansion",
                ),
                (
                    "air.co2",
                    1020.0,
                    "Demo L2 out-of-scope enrichment: elevate CH-03 CO2 to 1020 ppm "
                    "(pending operator review)",
                ),
            ),
        ),
    )

    for username, cid, writes in demo_plan:
        account = accounts.get(username)
        if account is None or not account.project_id or cid not in sim.drivers:
            continue
        delegation = delegations.get((account.project_id, cid))
        if delegation is None:
            continue
        driver = sim.drivers[cid]
        run_id = f"demo-seed-{cid.lower()}"
        right = authority.grant_agent_right(
            driver=driver,
            project_id=account.project_id,
            agent_role=role,
            run_id=run_id,
            delegation=delegation,
            expires_at=expires_at,
            role_holds_chamber_right=True,
            actor=model_actor,
        )
        stage_id = account.stage_ids.get(cid)
        stage_row = runtime.workflow.store.find_stage(stage_id) if stage_id else None
        round_id = None if stage_row is None else stage_row.round_id
        experiment_id = account.experiment_ids.get(cid)
        for idx, (variable, value, reason) in enumerate(writes, 1):
            await model_actions.execute_agent_setpoint(
                authority=authority,
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(variable=variable, value=value, reason=reason),
                actor=model_actor,
                task_id=f"demo-seed-{cid.lower()}-{idx}",
                run_id=run_id,
                team_spec=sim.team_spec.spec_id,
                round_id=round_id,
                experiment_id=experiment_id,
                stage_id=stage_id,
            )
    sim.sync_all_transports()


def _wire_workbench_governance(
    router: Any,
    runtime: Any,
    sim: SixChamberSimulation,
    accounts: Mapping[str, DemoAccount],
    authority: MultiChamberAuthorityService,
    model_actions: Any | None,
) -> None:
    """Inject simulated drivers, per-chamber authorities, ``ModelActionLedger``, and initial
    project Harness/TeamSpec/L2 configuration into the workbench router without importing
    ``workbench/``."""
    governance = getattr(router, "governance", None)
    if governance is not None:
        explicit_drivers = getattr(governance, "_explicit_drivers", None)
        if isinstance(explicit_drivers, dict):
            explicit_drivers.update(sim.drivers)
        explicit_authorities = getattr(governance, "_explicit_authorities", None)
        if isinstance(explicit_authorities, dict):
            explicit_authorities.update({cid: authority for cid in sim.drivers})
        cached_authorities = getattr(governance, "_cached_authorities", None)
        if isinstance(cached_authorities, dict):
            cached_authorities.clear()

    lazy_actions = getattr(router, "model_actions", None)
    if lazy_actions is not None and model_actions is not None and hasattr(lazy_actions, "_ledger"):
        lazy_actions._ledger = model_actions

    harness_store = getattr(router, "harness_store", None)
    if harness_store is not None:
        available_specs = set(harness_store.available_team_spec_names())
        initial_spec = sim.team_spec.name if sim.team_spec.name in available_specs else None
        autonomy = getattr(runtime.workflow, "autonomy", None)
        for account in accounts.values():
            if not account.project_id:
                continue
            existing = harness_store.get(account.project_id)
            if existing.updated_at is not None:
                continue
            level = (
                autonomy.sim_level(account.project_id).value
                if autonomy is not None
                else AuthorityLevel.L2.value
            )
            actor = Actor(
                kind="operator",
                id=account.username,
                reauth_at=runtime.clock.now(),
                role=account.role,
            )
            harness_store.update(
                account.project_id,
                actor,
                team_spec=initial_spec,
                harness=sim.harness_name,
                authority_level=level,
            )


def _discover_existing_accounts(
    runtime: Any,
    accounts: dict[str, DemoAccount],
) -> None:
    """Populate project, live lock ownership, and stage IDs when reopening ``--data-dir``."""
    store = runtime.workflow.store
    locks = getattr(getattr(runtime, "access_parts", None), "locks", None)
    overview = locks.overview() if locks is not None else []
    for account in accounts.values():
        account.reused_existing = True
        row = store.db.one(
            "SELECT id, name FROM wf_projects WHERE owner = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (account.username,),
        )
        if row is not None:
            account.project_id = str(row["id"])
            account.project_name = str(row["name"])
        if locks is not None:
            held_rows = [item for item in overview if item["holder"] == account.username]
            account.chambers = tuple(str(item["device_id"]) for item in held_rows)
            account.greenhouses = tuple(str(item["id"]) for item in held_rows)
        for cid in account.chambers:
            stage = runtime.workflow.active_stage(cid)
            if stage is not None and stage.project_id == account.project_id:
                account.stage_ids[cid] = stage.stage_id
                account.experiment_ids[cid] = stage.experiment_id


async def prepare_six_chamber_runtime(
    runtime: Any,
    sim: SixChamberSimulation,
    config: SixChamberWorkbenchConfig,
    *,
    fresh: bool,
    model_actions_builder: Callable[..., Any] | None = None,
) -> tuple[dict[str, DemoAccount], MultiChamberAuthorityService, DynamicChamberDelegations]:
    """Register all 6 ``DeviceCell`` write hosts, start runtime, and seed demo accounts/chambers."""
    if config.scrypt_n is not None and hasattr(runtime, "operators"):
        runtime.operators.scrypt_n = config.scrypt_n

    for cell in runtime.cells.values():
        cell.bridge.request_timeout = 1.0
        cell.bridge.readback_interval = 0.02
        if not cell.control.host_registered():
            cell.control.register_host()

    await runtime.start()

    preassign = config.is_preassigned_two_plus_four
    secret_a = config.user_a_secret or generate_runtime_secret()
    secret_b = config.user_b_secret or generate_runtime_secret()
    accounts: dict[str, DemoAccount] = {
        config.user_a: DemoAccount(
            username=config.user_a,
            secret=secret_a,
            role="user",
            chambers=DEFAULT_USER_A_CHAMBERS if preassign else (),
            greenhouses=("gh-01", "gh-02") if preassign else (),
            project_name=(
                f"{config.user_a.title()} 2-Chamber Spectrum & VPD Study"
                if preassign
                else f"{config.user_a.title()} Spectrum & VPD Study"
            ),
        ),
        config.user_b: DemoAccount(
            username=config.user_b,
            secret=secret_b,
            role="user",
            chambers=DEFAULT_USER_B_CHAMBERS if preassign else (),
            greenhouses=("gh-03", "gh-04", "gh-05", "gh-06") if preassign else (),
            project_name=(
                f"{config.user_b.title()} 4-Chamber Multi-Factor Canopy Trial"
                if preassign
                else f"{config.user_b.title()} Multi-Factor Canopy Trial"
            ),
        ),
    }

    if not fresh:
        _discover_existing_accounts(runtime, accounts)
        authority, delegations, _ = _wire_l2_authority(
            runtime, sim, accounts, model_actions_builder=model_actions_builder
        )
        persist_sim_clock(Path(config.data_dir), sim.clock)
        return accounts, authority, delegations

    locks = runtime.access_parts.locks
    flow = runtime.workflow
    max_gap = max(600.0, config.fast_forward * 4.0)
    sampling = SamplingPlan(interval_seconds=20.0, max_gap_seconds=max_gap)

    if not preassign:
        # Pre-approve default safety rules on all 6 simulated chambers so any user who claims
        # a chamber dynamically can start stages or device tests without extra setup friction.
        for cid in DEFAULT_CHAMBER_IDS:
            ctrl = runtime.control_for(cid)
            if ctrl.safety() is None:
                ctrl.approve_safety(make_safety(), "system")

    for account in accounts.values():
        runtime.operators.add(account.username, account.secret, account.role)
        if account.greenhouses:
            locks.lock(account.username, account.greenhouses)
        actor = Actor(
            kind="operator",
            id=account.username,
            reauth_at=runtime.clock.now(),
            role=account.role,
        )
        for cid in account.chambers:
            ctrl = runtime.control_for(cid)
            if ctrl.safety() is None:
                ctrl.approve_safety(make_safety(), actor.id)

        project_id = flow.create_project(account.project_name, actor)
        account.project_id = project_id
        budget_calls = 100 * len(account.chambers) if account.chambers else 600
        runtime.budget.set(
            project_id,
            Budget(max_calls=budget_calls, max_cost=20.0),
        )
        if flow.autonomy is not None:
            flow.autonomy.switch(project_id, actor, days=AUTONOMY_DAYS)
            flow.autonomy.set_sim_level(project_id, actor, AuthorityLevel.L2)

        protocol = make_protocol(id=f"proto-{account.username}", project_id=project_id)
        flow.save_protocol(protocol, actor)

        for round_idx, cid in enumerate(account.chambers):
            round_id = flow.create_round(project_id, protocol.id, actor)
            stage_id = f"stage-{cid.lower()}"
            exp_id = f"exp-{account.username}-{cid.lower()}"
            light_level = ROUND_LIGHT_LEVELS[round_idx % len(ROUND_LIGHT_LEVELS)]
            sheet = make_run_sheet(
                id=f"sheet-{cid.lower()}",
                project_id=project_id,
                experiment_id=exp_id,
                stage_id=stage_id,
                device_id=cid,
                protocol_id=protocol.id,
                protocol_version=protocol.version,
                duration_seconds=STAGE_DURATION_SECONDS,
                timed_actions=light_day(light_level),
                sampling=sampling,
                end_actions=(RuleAction(channel=Channel.LIGHT, level=0),),
            )
            findings = flow.submit_run_sheet(round_id, sheet, Actor(kind="model", id="planner"))
            blocking = [item.message for item in findings if item.blocking]
            if blocking:
                raise RuntimeError(f"seed run sheet for {cid} refused: {'; '.join(blocking)}")
            flow.approve(stage_id, actor)
            await flow.start_stage(stage_id, actor)
            account.stage_ids[cid] = stage_id
            account.experiment_ids[cid] = exp_id

        if runtime.events is not None:
            primary_device = account.chambers[0] if account.chambers else None
            runtime.events.publish(
                "bot.state",
                {
                    "team_spec": sim.team_spec.spec_id,
                    "harness": sim.harness_name,
                    "autonomy_level": AuthorityLevel.L2.value,
                    "assignment_mode": config.assignment_mode,
                    "chambers": list(account.chambers),
                    "owner": account.username,
                },
                project_id=project_id,
                device_id=primary_device,
                needs_you=False,
            )
            if account.chambers:
                runtime.events.publish(
                    "action.needs_review",
                    {
                        "summary": (
                            f"{account.username} 6-chamber demo ready "
                            f"({len(account.chambers)} chambers, L2 enabled)"
                        ),
                        "owner": account.username,
                        "chambers": list(account.chambers),
                    },
                    project_id=project_id,
                    device_id=primary_device,
                    needs_you=True,
                )

    if preassign and config.seed_initial_captures:
        sim.queue_demo_captures()

    authority, delegations, model_actions = _wire_l2_authority(
        runtime, sim, accounts, model_actions_builder=model_actions_builder
    )
    if preassign and config.seed_demo_actions:
        await _seed_demo_l2_actions(runtime, sim, accounts, authority, delegations, model_actions)
    persist_sim_clock(Path(config.data_dir), sim.clock)
    return accounts, authority, delegations


def _free_chambers_provider(runtime: Any) -> Callable[[], tuple[str, ...]]:
    """Build a live provider of unlocked chamber IDs for ``GuidedDesignModelClient``.

    Returns an empty tuple ``()`` when all chambers are genuinely occupied (never fabricating
    free chambers); falls back to ``DEFAULT_CHAMBER_IDS`` only if locks are unavailable.
    """

    def _read() -> tuple[str, ...]:
        locks = getattr(getattr(runtime, "access_parts", None), "locks", None)
        if locks is None:
            return DEFAULT_CHAMBER_IDS
        try:
            rows = locks.overview()
        except sqlite3.Error:
            return DEFAULT_CHAMBER_IDS
        return tuple(str(row["device_id"]) for row in rows if row.get("holder") is None)

    return _read


def _configured_live_provider(roles: Mapping[str, RoleModel]) -> str:
    """Resolve the model provider configured in ``roles`` (defaulting to ``anthropic``)."""
    if not roles:
        return "anthropic"
    if "orchestrator" in roles:
        return str(roles["orchestrator"].provider)
    first = next(iter(roles.values()))
    return str(first.provider)


def _has_provider_credentials(provider: str, env: Mapping[str, str]) -> bool:
    """Return True when the environment supplies credentials or endpoint for ``provider``."""
    if provider == "anthropic":
        return bool(
            env.get("ANTHROPIC_API_KEY", "").strip()
            or env.get("ANTHROPIC_AUTH_TOKEN", "").strip()
            or env.get("ANTHROPIC_BASE_URL", "").strip()
        )
    if provider == "openai_compatible":
        return bool(
            env.get("GROWBRIDGE_OPENAI_API_KEY", "").strip()
            or env.get("OPENAI_API_KEY", "").strip()
            or env.get("GROWBRIDGE_OPENAI_BASE_URL", "").strip()
            or env.get("OPENAI_BASE_URL", "").strip()
        )
    return False


def resolve_six_chamber_ai_client(
    config: SixChamberWorkbenchConfig,
    runtime: Any,
    *,
    client: ModelClient | None = None,
    ai_engine_label: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[ModelClient, str, float]:
    """Select the AI ``ModelClient``, banner label, and agent poll interval for the 6-chamber app.

    - ``local``: always uses ``GuidedDesignModelClient`` (zero API key, 0.5s fast polling);
    - ``live``: requires an explicit live client (e.g. ``--claude-code``) or valid provider
      credentials/endpoint in the environment, failing cleanly without echoing secrets;
    - ``auto`` (default): uses a configured live client / provider when credentials are present,
      otherwise falls back seamlessly to ``GuidedDesignModelClient``.
    """
    mode = normalize_ai_mode(config.ai_mode)
    active_env = os.environ if env is None else env
    free_provider = _free_chambers_provider(runtime)

    if mode == AI_MODE_LOCAL:
        local_client = GuidedDesignModelClient(free_chambers_provider=free_provider)
        poll = (
            config.agent_poll_seconds
            if config.agent_poll_seconds is not None
            else DEFAULT_LOCAL_AGENT_POLL_SECONDS
        )
        return local_client, "local-guided (no API key needed)", poll

    roles = getattr(getattr(runtime, "settings", None), "roles", None) or {}
    if not roles and config.roles_path is not None:
        roles = load_role_models(config.roles_path)
    provider = _configured_live_provider(roles)
    has_creds = _has_provider_credentials(provider, active_env)

    if mode == AI_MODE_LIVE:
        poll = (
            config.agent_poll_seconds
            if config.agent_poll_seconds is not None
            else DEFAULT_LIVE_AGENT_POLL_SECONDS
        )
        if client is not None:
            return client, ai_engine_label or "live (custom)", poll
        if config.claude_code:
            raise ValueError(
                "--ai-mode live with --claude-code requires passing a ClaudeCodeClient instance"
            )
        if provider in ("claude_code", "scripted"):
            raise ValueError(
                f"--ai-mode live with provider {provider!r} requires passing an explicit client"
            )
        if not has_creds:
            raise ValueError(
                "--ai-mode live requires --claude-code or configured provider credentials "
                "(e.g. ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL or OPENAI_API_KEY / OPENAI_BASE_URL)"
            )
        try:
            live_client = build_model_client(provider)
        except Exception as exc:
            raise ValueError(f"live AI mode unavailable ({type(exc).__name__})") from None
        return live_client, ai_engine_label or f"live ({provider})", poll

    # mode == AI_MODE_AUTO
    if client is not None:
        is_local = isinstance(client, GuidedDesignModelClient)
        default_poll = (
            DEFAULT_LOCAL_AGENT_POLL_SECONDS if is_local else DEFAULT_LIVE_AGENT_POLL_SECONDS
        )
        default_label = "local-guided (no API key needed)" if is_local else "live (custom)"
        poll = config.agent_poll_seconds if config.agent_poll_seconds is not None else default_poll
        return client, ai_engine_label or default_label, poll

    if has_creds and provider not in ("claude_code", "scripted"):
        try:
            live_client = build_model_client(provider)
        except Exception as exc:
            log.warning(
                "live model client unavailable in auto mode (%s); "
                "falling back to local guided engine",
                type(exc).__name__,
            )
        else:
            poll = (
                config.agent_poll_seconds
                if config.agent_poll_seconds is not None
                else DEFAULT_LIVE_AGENT_POLL_SECONDS
            )
            return live_client, ai_engine_label or f"live ({provider})", poll

    local_client = GuidedDesignModelClient(free_chambers_provider=free_provider)
    poll = (
        config.agent_poll_seconds
        if config.agent_poll_seconds is not None
        else DEFAULT_LOCAL_AGENT_POLL_SECONDS
    )
    return local_client, "local-guided (no API key needed)", poll


@dataclass
class SixChamberWorkbench:
    """Running single-process 6-chamber simulated workbench with lifecycle and tick helpers."""

    config: SixChamberWorkbenchConfig
    settings: Settings
    sim: SixChamberSimulation
    runtime: Any
    accounts: dict[str, DemoAccount]
    authority: MultiChamberAuthorityService
    delegations: DynamicChamberDelegations
    router: Any
    app: Any = None
    client: ModelClient | None = None
    ai_engine_label: str = "local-guided (no API key needed)"
    agent_poll_seconds: float = DEFAULT_LOCAL_AGENT_POLL_SECONDS
    agents_runner: Callable[..., Any] | None = field(default=None, repr=False)
    _dispatcher_cache: dict[tuple[str, str], Any] = field(default_factory=dict, repr=False)
    _stopped: bool = False
    _cached_lock_rows: list[dict[str, Any]] = field(default_factory=list, repr=False)

    @property
    def authorities(self) -> Mapping[str, AgentAuthorityService]:
        return self.authority.services

    def authority_for(self, device_id: str) -> AgentAuthorityService:
        return self.authority.for_device(device_id)

    @property
    def port(self) -> int:
        return self.settings.port

    @property
    def base_url(self) -> str:
        return f"http://localhost:{self.port}"

    @property
    def loopback_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def workbench_url(self) -> str:
        return f"{self.base_url}/workbench"

    @property
    def workspace_url(self) -> str:
        return f"{self.base_url}/workbench#/workspace"

    async def step_tick(
        self,
        sim_seconds: float | None = None,
    ) -> list[PhenotypeCaptureRecord]:
        """Advance 6 chambers by ``sim_seconds`` (default ``fast_forward``), poll, and tick."""
        dt = self.config.fast_forward if sim_seconds is None else float(sim_seconds)
        completed = self.sim.advance(dt)
        for cid, cell in self.runtime.cells.items():
            chamber = self.sim.fleet.chambers[cid]
            if not chamber.is_connected():
                continue
            if cell.bridge.connected and cell.bridge.identity:
                try:
                    await cell.bridge.request("getDevSta")
                except Exception:
                    pass
        await self.runtime.tick()
        await self.runtime.settle()
        self.sim.ticks_executed += 1
        persist_sim_clock(Path(self.settings.data_dir), self.sim.clock)
        return completed

    async def smoke_run(
        self,
        ticks: int,
        *,
        sim_seconds_per_tick: float | None = None,
    ) -> dict[str, Any]:
        """Execute ``ticks`` fast-forward ticks non-blockingly and return a full status summary."""
        if ticks < 0:
            raise ValueError(f"ticks must be >= 0, got {ticks}")
        for _ in range(ticks):
            await self.step_tick(sim_seconds=sim_seconds_per_tick)
        return self.summary()

    def _dispatcher_for(
        self,
        *,
        team_spec: TeamSpec | None = None,
        harness_name: str | None = None,
    ) -> Any:
        """Return a cached ``Dispatcher`` wired to ``team_spec`` and ``harness_name``."""
        eff_spec = team_spec if team_spec is not None else self.sim.team_spec
        eff_harness_name = harness_name if harness_name is not None else self.sim.harness_name
        cache_key = (eff_spec.spec_id, eff_harness_name)
        cached = self._dispatcher_cache.get(cache_key)
        if cached is not None:
            return cached
        eff_harness = (
            self.sim.harness
            if eff_harness_name == self.sim.harness_name
            else resolve_harness(eff_harness_name)[1]
        )
        prev_spec = getattr(self.runtime, "team_spec", None)
        prev_harness = getattr(self.runtime, "agent_harness", None)
        try:
            self.runtime.team_spec = eff_spec
            self.runtime.agent_harness = eff_harness
            built = self.runtime.dispatcher(self.client)
        finally:
            self.runtime.team_spec = prev_spec
            self.runtime.agent_harness = prev_harness
        self._dispatcher_cache[cache_key] = built
        return built

    def _policy_for_project(self, project_id: str) -> tuple[TeamSpec, str]:
        """Resolve the authoritative ``(TeamSpec, harness_name)`` for ``project_id``."""
        harness_store = getattr(self.router, "harness_store", None)
        if harness_store is None:
            return self.sim.team_spec, self.sim.harness_name
        cfg = harness_store.get(project_id)
        spec_name = cfg.team_spec or self.sim.team_spec.name
        harness_name = cfg.harness or self.sim.harness_name
        try:
            spec = (
                self.sim.team_spec
                if spec_name == self.sim.team_spec.name
                else resolve_team_spec(spec_name)
            )
        except (FileNotFoundError, ValueError):
            spec = self.sim.team_spec
        return spec, harness_name

    async def run_agents_once(self) -> int:
        """Run one pass of ready agent tasks with strict per-project policy isolation.

        Groups ready tasks and due audits strictly by each project's effective
        ``(team_spec, harness)`` policy and passes ``project_ids`` to each group's cached
        ``Dispatcher`` so one user's ``team_spec``/``harness`` can never claim or execute tasks
        belonging to another user's project, and tasks disallowed by a project's stricter
        ``team_spec`` are never executed via a fallback dispatcher.
        """
        if self._stopped or self.client is None or getattr(self.runtime, "stopped", False):
            return 0
        self.runtime.team_spec = self.sim.team_spec
        self.runtime.agent_harness = self.sim.harness
        default_dispatcher = self._dispatcher_for()

        all_known_roles: set[str] = set(default_dispatcher.role_registry.names)
        harness_store = getattr(self.router, "harness_store", None)
        if harness_store is not None:
            for spec_name in harness_store.available_team_spec_names():
                with contextlib.suppress(FileNotFoundError, ValueError):
                    all_known_roles.update(resolve_team_spec(spec_name).role_names)

        # Partition ready tasks strictly by each project's resolved (team_spec, harness).
        grouped_projects: dict[tuple[str, str], tuple[TeamSpec, str, set[str]]] = {}
        grouped_tasks: dict[tuple[str, str], list[Any]] = {}
        for task in self.runtime.tasks.ready_tasks(all_known_roles):
            spec, harness_name = self._policy_for_project(task.project_id)
            if task.owner_role not in spec.roles:
                continue
            key = (spec.spec_id, harness_name)
            if key not in grouped_projects:
                grouped_projects[key] = (spec, harness_name, set())
                grouped_tasks[key] = []
            grouped_projects[key][2].add(task.project_id)
            grouped_tasks[key].append(task)

        # Include projects with stages due for a daily/end audit under their own policy.
        active_stages = (
            self.runtime.workflow.active_stages(include_released=True)
            if hasattr(self.runtime.workflow, "active_stages")
            else ()
        )
        now = self.runtime.clock.now()
        for stage in active_stages:
            due = stage.state in (StageState.ENDED, StageState.STOPPED) or (
                stage.state is StageState.RUNNING
                and stage.started_at is not None
                and (now - stage.started_at) >= 86400.0
            )
            if not due:
                continue
            spec, harness_name = self._policy_for_project(stage.project_id)
            if "auditor" not in spec.roles:
                continue
            key = (spec.spec_id, harness_name)
            if key not in grouped_projects:
                grouped_projects[key] = (spec, harness_name, set())
                grouped_tasks[key] = []
            grouped_projects[key][2].add(stage.project_id)

        if not grouped_projects:
            return 0

        total = 0
        runner = self.agents_runner
        runner_accepts_projects = (
            runner is not None and "project_ids" in inspect.signature(runner).parameters
        )
        for key, (spec, harness_name, project_ids) in grouped_projects.items():
            disp = self._dispatcher_for(team_spec=spec, harness_name=harness_name)
            if runner is not None and runner_accepts_projects:
                total += int(await runner(self.runtime, disp, project_ids=frozenset(project_ids)))
            else:
                # Strict per-project fallback without unfiltered runtime.run_agents() sweep.
                for task in grouped_tasks[key]:
                    try:
                        run = await disp.run_task(task.id)
                    except Exception:
                        log.exception("agent task %s failed", task.id)
                        continue
                    if run is not None:
                        total += 1
        return total

    async def stop(self) -> None:
        """Stop runtime cleanly, releasing all 6 ``DeviceCell`` bridges, locks, and databases."""
        if self._stopped:
            return
        self._live_lock_rows()
        self._stopped = True
        persist_sim_clock(Path(self.settings.data_dir), self.sim.clock)
        await self.runtime.stop()

    def _live_lock_rows(self) -> list[dict[str, Any]]:
        if self._stopped or getattr(self.runtime, "stopped", False):
            return list(self._cached_lock_rows)
        locks = getattr(getattr(self.runtime, "access_parts", None), "locks", None)
        if locks is None:
            return list(self._cached_lock_rows)
        try:
            rows = list(locks.overview())
        except sqlite3.ProgrammingError:
            return list(self._cached_lock_rows)
        self._cached_lock_rows = rows
        return rows

    def summary(self) -> dict[str, Any]:
        """Structured snapshot of all 6 chambers, accounts, live locks, L2 authority & faults."""
        lock_rows = self._live_lock_rows()
        holder_by_device = {str(row["device_id"]): row["holder"] for row in lock_rows}
        chambers_out: dict[str, dict[str, Any]] = {}
        active_faults = self.sim.active_faults_by_chamber()
        free_chambers: list[str] = []
        for cid in DEFAULT_CHAMBER_IDS:
            chamber = self.sim.fleet.chambers[cid]
            alloc = self.sim.fleet.allocations[cid]
            tel = chamber.read_telemetry()
            stage = self.runtime.workflow.active_stage(cid)
            exp_id = stage.experiment_id if stage is not None else alloc.experiment_id
            sample_count = len(self.runtime.archive.samples(exp_id))
            holder = holder_by_device.get(cid)
            if holder is None:
                free_chambers.append(cid)
            chambers_out[cid] = {
                "owner": holder,
                "locked": holder is not None,
                "greenhouse_id": self.settings.device_config(cid).greenhouse_id,
                "stage_id": None if stage is None else stage.stage_id,
                "stage_state": (
                    None
                    if stage is None
                    else (
                        stage.state.value
                        if isinstance(stage.state, StageState)
                        else str(stage.state)
                    )
                ),
                "experiment_id": exp_id,
                "archived_samples": sample_count,
                "connected": tel.connected,
                "temperature_c": tel.temperature_c,
                "humidity_rh": tel.humidity_rh,
                "vpd_kpa": tel.vpd_kpa,
                "co2_ppm": tel.co2_ppm,
                "ppfd_umol": tel.ppfd_umol,
                "soil_moisture_vwc_pct": tel.soil_moisture_vwc_pct,
                "pot_weight_g": tel.pot_weight_g,
                "offline_probes": list(tel.offline_probes),
                "crop_dry_weight_g": round(chamber.crop.dry_weight_g, 4),
                "crop_leaf_area_cm2": round(chamber.crop.leaf_area_cm2, 2),
                "crop_canopy_cover_pct": round(chamber.crop.canopy_cover_pct, 2),
                "active_faults": active_faults.get(cid, []),
                "configured_faults": [f.fault_id for f in self.sim.fault_script.get(cid, ())],
                "is_simulated": self.sim.drivers[cid].capabilities().is_simulated,
            }

        autonomy = self.runtime.workflow.autonomy
        users_out: dict[str, dict[str, Any]] = {}
        for username, account in self.accounts.items():
            pid = account.project_id
            sim_level = (
                autonomy.sim_level(pid).value
                if autonomy is not None and pid is not None
                else AuthorityLevel.L0.value
            )
            autonomy_on = bool(autonomy.is_on(pid)) if autonomy is not None and pid else False
            held_rows = [row for row in lock_rows if row["holder"] == username]
            live_chambers = (
                [str(row["device_id"]) for row in held_rows]
                if lock_rows
                else list(account.chambers)
            )
            live_greenhouses = (
                [str(row["id"]) for row in held_rows] if lock_rows else list(account.greenhouses)
            )
            users_out[username] = {
                "chambers": live_chambers,
                "greenhouses": live_greenhouses,
                "project_id": pid,
                "project_name": account.project_name,
                "autonomy_on": autonomy_on,
                "sim_authority_level": sim_level,
                "stage_ids": dict(account.stage_ids),
            }

        return {
            "port": self.port,
            "workbench_url": self.workbench_url,
            "workspace_url": self.workspace_url,
            "data_dir": str(self.settings.data_dir),
            "assignment_mode": self.config.assignment_mode,
            "free_chambers": free_chambers,
            "device_cell_count": len(self.runtime.cells),
            "device_ids": list(self.runtime.device_ids()),
            "ticks_executed": self.sim.ticks_executed,
            "elapsed_sim_seconds": round(self.sim.fleet.elapsed_seconds, 2),
            "fast_forward": self.config.fast_forward,
            "seed": self.config.seed,
            "harness": self.sim.harness_name,
            "ai_mode": normalize_ai_mode(self.config.ai_mode),
            "ai_engine": self.ai_engine_label,
            "team_spec": {
                "id": self.sim.team_spec.spec_id,
                "hash": self.sim.team_spec.spec_hash,
                "roles": sorted(self.sim.team_spec.roles),
            },
            "faults_enabled": self.config.faults,
            "fault_chambers": list(self.sim.fault_script),
            "users": users_out,
            "chambers": chambers_out,
            "imagers": self.sim.imager_pool.stats(),
            "completed_captures": len(self.sim.completed_captures),
        }

    def format_banner(self) -> str:
        """Human-readable startup banner with URLs, assignment mode, credentials & faults."""
        roles_csv = ", ".join(sorted(self.sim.team_spec.roles))
        device_csv = ", ".join(self.runtime.device_ids())
        lock_rows = self._live_lock_rows()
        free_count = sum(1 for row in lock_rows if row["holder"] is None)
        preassign = self.config.is_preassigned_two_plus_four
        title = (
            " DiAGRI Local 6-Chamber (2+4) Simulated Multi-Bot Workbench"
            if preassign
            else " DiAGRI Local 6-Chamber (Free-Claim) Simulated Multi-Bot Workbench"
        )
        lines = [
            "========================================================================",
            title,
            "========================================================================",
            f" Workbench UI     : {self.workbench_url}",
            f" 3-Column Bot UI  : {self.workspace_url}",
            f" Loopback URL     : {self.loopback_url}/workbench",
            f" Data Directory   : {self.settings.data_dir}",
            f" Device Cells     : {len(self.runtime.cells)} ({device_csv})",
        ]
        if preassign:
            lines.append(
                f" Assignment Mode  : 2+4 (preassigned: {self.config.user_a}=2, "
                f"{self.config.user_b}=4)"
            )
        else:
            lines.append(
                f" Assignment Mode  : free ({free_count}/{len(self.runtime.cells)} free; "
                "pass --preassign-2-4 for 2+4)"
            )
            if free_count == len(self.runtime.cells):
                lines.append(
                    f" Free-Claim Hint  : 全部 {len(self.runtime.cells)} 个 chamber 当前空闲，"
                    f"请登录 {self.config.user_a} / {self.config.user_b} "
                    "后在工作台左栏或温室页自由认领"
                )
            else:
                lines.append(
                    f" Free-Claim Hint  : 当前有 {free_count} 个 chamber 空闲，"
                    f"请登录 {self.config.user_a} / {self.config.user_b} "
                    "后在工作台左栏或温室页自由认领或释放"
                )
        lines.extend(
            [
                (
                    f" Team Spec        : {self.sim.team_spec.spec_id} "
                    f"({len(self.sim.team_spec.roles)} roles: {roles_csv})"
                ),
                f" Agent Harness    : {self.sim.harness_name}",
                (
                    f" AI Engine        : {self.ai_engine_label} "
                    f"(mode={normalize_ai_mode(self.config.ai_mode)})"
                ),
                f" Fast-Forward     : {self.config.fast_forward:g}x (sim seconds per tick)",
                f" Seed             : {self.config.seed}",
            ]
        )
        if self.config.faults:
            fault_desc = ", ".join(
                f"{cid}[{len(events)}]" for cid, events in self.sim.fault_script.items()
            )
            lines.append(f" Fault Script     : ENABLED ({fault_desc})")
        else:
            lines.append(" Fault Script     : disabled (pass --faults to inject 2-chamber faults)")
        lines.append("------------------------------------------------------------------------")
        lines.append(" Demo Accounts (runtime-generated credentials; never committed):")
        for username, account in self.accounts.items():
            cred_note = (
                "<existing password in reused data-dir>"
                if account.reused_existing
                else account.secret
            )
            ws_link = (
                f"{self.workspace_url}?project={account.project_id}"
                if account.project_id
                else self.workspace_url
            )
            held_chambers = (
                tuple(str(row["device_id"]) for row in lock_rows if row["holder"] == username)
                if lock_rows
                else account.chambers
            )
            chamber_desc = ", ".join(held_chambers) if held_chambers else "free to claim"
            l2_label = "L2=ON" if held_chambers else "L2=ready"
            lines.append(
                f"   - {username:<8} | chambers ({len(held_chambers)}): "
                f"{chamber_desc} | {l2_label} | project={account.project_id}"
            )
            lines.append(f"     password : {cred_note}")
            lines.append(f"     workspace: {ws_link}")
        lines.append("========================================================================")
        return "\n".join(lines)


def format_smoke_summary(summary: Mapping[str, Any]) -> str:
    """Format a compact 6-chamber status summary for ``--check-only`` / ``--smoke-ticks``."""
    mode = summary.get("assignment_mode", DEFAULT_ASSIGNMENT)
    lines = [
        (
            f"6-Chamber Smoke Summary | mode={mode} | ticks={summary['ticks_executed']} | "
            f"elapsed={summary['elapsed_sim_seconds']:.0f}s | "
            f"fast_forward={summary['fast_forward']:g}x | "
            f"harness={summary['harness']} | team={summary['team_spec']['id']} | "
            f"faults={'on' if summary['faults_enabled'] else 'off'}"
        ),
        (
            "Chamber | Owner | State   | Temp  | RH    | VPD  | CO2  | PPFD | "
            "VWC  | DryWt(g) | Samples | Faults"
        ),
        (
            "--------+-------+---------+-------+-------+------+------+------+-"
            "-----+----------+---------+-------"
        ),
    ]
    for cid, info in summary["chambers"].items():
        temp = "OFF " if info["temperature_c"] is None else f"{info['temperature_c']:5.1f}"
        humi = "OFF " if info["humidity_rh"] is None else f"{info['humidity_rh']:5.1f}"
        vpd = "OFF " if info["vpd_kpa"] is None else f"{info['vpd_kpa']:4.2f}"
        co2 = "OFF " if info["co2_ppm"] is None else f"{info['co2_ppm']:4.0f}"
        ppfd = "OFF " if info["ppfd_umol"] is None else f"{info['ppfd_umol']:4.0f}"
        vwc = (
            "OFF "
            if info["soil_moisture_vwc_pct"] is None
            else f"{info['soil_moisture_vwc_pct']:4.1f}"
        )
        faults = ",".join(info["active_faults"]) if info["active_faults"] else "-"
        state = str(info["stage_state"] or "idle")
        owner = str(info["owner"] or "free")
        lines.append(
            f"{cid:<7} | {owner:<5} | {state:<7} | {temp:>5} | {humi:>5} | "
            f"{vpd:>4} | {co2:>4} | {ppfd:>4} | {vwc:>4} | {info['crop_dry_weight_g']:>8.4f} | "
            f"{info['archived_samples']:>7} | {faults}"
        )
    imagers = summary["imagers"]
    lines.append(
        f"Imagers: completed={imagers['completed']}/{imagers['total_requests']} "
        f"pending={imagers['pending']} contention={imagers['contention_events']}"
    )
    return "\n".join(lines)


async def assemble_six_chamber_workbench(
    config: SixChamberWorkbenchConfig,
    *,
    runtime_builder: Callable[..., Any],
    app_builder: Callable[..., Any] | None = None,
    model_actions_builder: Callable[..., Any] | None = None,
    agents_runner: Callable[..., Any] | None = None,
    resolved_port: int | None = None,
    clock: FakeClock | None = None,
    on_shutdown: Callable[[], Any] | None = None,
    client: ModelClient | None = None,
    ai_engine_label: str | None = None,
) -> SixChamberWorkbench:
    """Assemble and start the complete single-process 6-chamber simulated workbench.

    ``runtime_builder`` must match ``growbridge.runtime.build_runtime``; ``app_builder`` (when
    given) must match ``growbridge.api.create_app``.
    """
    fresh = is_fresh_data_dir(Path(config.data_dir))
    settings = build_six_chamber_settings(config, resolved_port=resolved_port)
    sim = build_six_chamber_simulation(config, clock=clock)
    runtime = runtime_builder(
        settings,
        lambda cfg: sim.transports[cfg.device],
        sim.clock,
        channels={},
        drivers=sim.drivers,
    )
    runtime.team_spec = sim.team_spec
    runtime.agent_harness = sim.harness
    try:
        accounts, authority, delegations = await prepare_six_chamber_runtime(
            runtime,
            sim,
            config,
            fresh=fresh,
            model_actions_builder=model_actions_builder,
        )
        resolved_client, resolved_label, poll_seconds = resolve_six_chamber_ai_client(
            config,
            runtime,
            client=client,
            ai_engine_label=ai_engine_label,
        )
        # Do not advertise a live Protocol Guide LLM advisor when running the offline
        # GuidedDesignModelClient; live clients still power GuideAdvisor normally.
        workbench_client = (
            None if isinstance(resolved_client, GuidedDesignModelClient) else resolved_client
        )
        router = runtime.workbench({}, client=workbench_client)
        _wire_workbench_governance(
            router,
            runtime,
            sim,
            accounts,
            authority,
            getattr(runtime, "model_actions", None),
        )
        persist_sim_clock(Path(config.data_dir), sim.clock)
        app = None
        if app_builder is not None:
            app = app_builder(
                settings,
                bridge=runtime.bridge,
                workbench=router,
                on_shutdown=on_shutdown,
            )
    except BaseException:
        await runtime.stop()
        raise
    return SixChamberWorkbench(
        config=config,
        settings=settings,
        sim=sim,
        runtime=runtime,
        accounts=accounts,
        authority=authority,
        delegations=delegations,
        router=router,
        app=app,
        client=resolved_client,
        ai_engine_label=resolved_label,
        agent_poll_seconds=poll_seconds,
        agents_runner=agents_runner,
    )


async def tick_workbench_forever(
    workbench: SixChamberWorkbench,
    *,
    interval_seconds: float = 1.0,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> None:
    """Background fast-forward loop driving all 6 chambers, shared imagers, and runtime ticks."""
    while True:
        try:
            await workbench.step_tick()
        except Exception:
            log.exception("six-chamber background tick failed")
        await sleep(interval_seconds)


async def agents_workbench_forever(
    workbench: SixChamberWorkbench,
    *,
    interval_seconds: float | None = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> None:
    """Background agent consumer loop driving Orchestrator / specialist bots cleanly.

    Uses fast polling in local guided mode (default 0.5s) and immediately drains short multi-bot
    delegation chains (e.g. Orchestrator -> Planner -> follow-up) so operators see responses within
    one second. Propagates ``asyncio.CancelledError`` cleanly on shutdown.
    """
    poll = (
        float(interval_seconds)
        if interval_seconds is not None
        else float(workbench.agent_poll_seconds)
    )
    burst = 0
    while True:
        ran = 0
        try:
            ran = await workbench.run_agents_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("six-chamber background agent pass failed")
        if ran > 0 and burst < _MAX_AGENT_BURST_PASSES:
            burst += 1
            await sleep(min(_AGENT_BURST_YIELD_SECONDS, poll))
        else:
            burst = 0
            await sleep(poll)


__all__ = [
    "AI_MODE_AUTO",
    "AI_MODE_LIVE",
    "AI_MODE_LOCAL",
    "ASSIGNMENT_FREE",
    "ASSIGNMENT_TWO_PLUS_FOUR",
    "DEFAULT_AI_MODE",
    "DEFAULT_ASSIGNMENT",
    "DEFAULT_CHAMBER_IDS",
    "DEFAULT_FAST_FORWARD",
    "DEFAULT_FAULT_CHAMBERS",
    "DEFAULT_HARNESS",
    "DEFAULT_LIVE_AGENT_POLL_SECONDS",
    "DEFAULT_LOCAL_AGENT_POLL_SECONDS",
    "DEFAULT_PORT",
    "DEFAULT_SEED",
    "DEFAULT_TEAM_SPEC",
    "DEFAULT_USER_A",
    "DEFAULT_USER_A_CHAMBERS",
    "DEFAULT_USER_B",
    "DEFAULT_USER_B_CHAMBERS",
    "SIM_CLOCK_FILE",
    "SUPPORTED_AI_MODES",
    "SUPPORTED_ASSIGNMENTS",
    "SUPPORTED_HARNESSES",
    "SUPPORTED_TEAM_SPECS",
    "DemoAccount",
    "DynamicChamberDelegations",
    "MultiChamberAuthorityService",
    "SixChamberSimulation",
    "SixChamberWorkbench",
    "SixChamberWorkbenchConfig",
    "agents_workbench_forever",
    "assemble_six_chamber_workbench",
    "bind_listen_socket",
    "build_six_chamber_settings",
    "build_six_chamber_simulation",
    "default_l2_soft_bounds",
    "deterministic_fault_script",
    "format_smoke_summary",
    "generate_runtime_secret",
    "is_fresh_data_dir",
    "load_role_models",
    "normalize_ai_mode",
    "normalize_assignment_mode",
    "normalize_harness_name",
    "persist_sim_clock",
    "pick_free_port",
    "prepare_six_chamber_runtime",
    "resolve_harness",
    "resolve_six_chamber_ai_client",
    "resolve_team_spec",
    "restore_sim_clock",
    "sync_transport_from_telemetry",
    "tick_workbench_forever",
]
