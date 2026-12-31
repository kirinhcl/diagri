"""Project-level Harness, TeamSpec, and simulated-chamber authority tier settings under ``/wb``.

- ``GET /wb/projects/{project_id}/harness``: inspect the project's active TeamSpec, Harness,
  execution mode, and authority tier alongside the available packaged TeamSpecs
  (``classic-5``, ``research-8``, ``steward-per-chamber``) and registered Harnesses
  (``builtin``, ``scripted``, ``claude-agent-sdk``).
- ``POST /wb/projects/{project_id}/harness``: project-owner update of TeamSpec, Harness, and/or
  authority tier (L0/L1/L2 only; L3 is unconditionally refused).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import Field

from growbridge.agents.harness import (
    BUILTIN_HARNESS_ALIAS,
    BUILTIN_HARNESS_NAME,
    CLAUDE_AGENT_SDK_ALIAS,
    CLAUDE_AGENT_SDK_NAME,
    SCRIPTED_HARNESS_NAME,
    HarnessRegistry,
    create_standard_harness_registry,
)
from growbridge.agents.team_specs import (
    DEFAULT_TEAM_SPEC,
    TeamSpec,
    list_builtin_team_specs,
    load_team_spec,
)
from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.config import Settings
from growbridge.control import refusals
from growbridge.control.agent_authority import parse_authority_level
from growbridge.control.driver import is_driver_simulated
from growbridge.ports import Actor, Denied
from growbridge.workbench.common import Body
from growbridge.workbench.events import WorkbenchEventStore
from growbridge.workbench.model_actions import ChamberGovernance
from growbridge.workbench.rounds import PathId
from growbridge.workbench.scope import project_read, project_write
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.service import WorkflowService

Dependency = Callable[..., Awaitable[Actor]]

NAMESPACE = "workbench_harness"
STEPS = (
    "CREATE TABLE wb_project_harness("
    " project_id TEXT PRIMARY KEY,"
    " team_spec TEXT NOT NULL,"
    " harness_name TEXT NOT NULL,"
    " authority_level TEXT NOT NULL DEFAULT 'L0',"
    " updated_by TEXT NOT NULL,"
    " updated_at REAL NOT NULL"
    ")",
)

HARNESS_ALIASES: dict[str, str] = {
    BUILTIN_HARNESS_NAME: BUILTIN_HARNESS_ALIAS,
    BUILTIN_HARNESS_ALIAS: BUILTIN_HARNESS_ALIAS,
    SCRIPTED_HARNESS_NAME: SCRIPTED_HARNESS_NAME,
    CLAUDE_AGENT_SDK_NAME: CLAUDE_AGENT_SDK_NAME,
    CLAUDE_AGENT_SDK_ALIAS: CLAUDE_AGENT_SDK_NAME,
}
HARNESS_CANONICAL: dict[str, str] = {
    BUILTIN_HARNESS_ALIAS: BUILTIN_HARNESS_NAME,
    SCRIPTED_HARNESS_NAME: SCRIPTED_HARNESS_NAME,
    CLAUDE_AGENT_SDK_NAME: CLAUDE_AGENT_SDK_NAME,
}
AUTHORITY_LEVELS: tuple[str, ...] = ("L0", "L1", "L2")


@dataclass(frozen=True)
class ProjectHarnessConfig:
    project_id: str
    team_spec: str = DEFAULT_TEAM_SPEC
    harness: str = BUILTIN_HARNESS_ALIAS
    authority_level: str = "L0"
    updated_by: str | None = None
    updated_at: float | None = None

    @property
    def execution_mode(self) -> str:
        return "single_queue" if self.team_spec == DEFAULT_TEAM_SPEC else "concurrent_lanes"


class HarnessUpdateIn(Body):
    team_spec: str | None = Field(default=None, min_length=1, max_length=64)
    harness: str | None = Field(default=None, min_length=1, max_length=64)
    authority_level: str | None = Field(default=None, min_length=1, max_length=16)


class ProjectHarnessStore:
    """SQLite-backed per-project TeamSpec, Harness, and authority tier configuration."""

    def __init__(
        self,
        db: Database,
        clock: Clock,
        registry: HarnessRegistry | None = None,
    ) -> None:
        self.db = db
        self.clock = clock
        self.registry = registry or create_standard_harness_registry()
        self._migrated = False
        self._spec_cache: dict[str, TeamSpec] = {}

    def _ensure_table(self) -> None:
        if not self._migrated:
            self.db.migrate(NAMESPACE, STEPS)
            self._migrated = True

    def _has_table(self) -> bool:
        if self._migrated:
            return True
        row = self.db.one(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'wb_project_harness'"
        )
        return row is not None

    def get(self, project_id: str) -> ProjectHarnessConfig:
        if not self._has_table():
            return ProjectHarnessConfig(project_id=project_id)
        row = self.db.one(
            "SELECT * FROM wb_project_harness WHERE project_id = ?",
            (project_id,),
        )
        if row is None:
            return ProjectHarnessConfig(project_id=project_id)
        return ProjectHarnessConfig(
            project_id=str(row["project_id"]),
            team_spec=str(row["team_spec"]),
            harness=str(row["harness_name"]),
            authority_level=str(row["authority_level"]),
            updated_by=str(row["updated_by"]),
            updated_at=float(row["updated_at"]),
        )

    def available_team_spec_names(self) -> tuple[str, ...]:
        return list_builtin_team_specs()

    def load_spec(self, name: str) -> TeamSpec:
        cached = self._spec_cache.get(name)
        if cached is not None:
            return cached
        spec = load_team_spec(name)
        self._spec_cache[name] = spec
        return spec

    def available_team_specs(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for name in self.available_team_spec_names():
            spec = self.load_spec(name)
            rows.append(
                {
                    "name": spec.name,
                    "version": spec.version,
                    "lead": spec.lead,
                    "topology": spec.topology,
                    "description": spec.description,
                    "spec_hash": spec.spec_hash,
                    "roles": [
                        {
                            "name": role.name,
                            "title": role.title,
                            "is_lead": role.is_lead,
                            "holds_chamber_right": role.holds_chamber_right,
                            "autonomy_tier": role.autonomy_tier.value,
                            "reads_web": role.reads_web,
                            "instance_per": role.instance_per,
                        }
                        for role in spec.roles.values()
                    ],
                }
            )
        return rows

    def available_harness_names(self) -> tuple[str, ...]:
        seen: list[str] = []
        for raw in self.registry.names():
            display = HARNESS_ALIASES.get(raw, raw)
            if display not in seen:
                seen.append(display)
        return tuple(seen)

    def available_harnesses(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for name in self.available_harness_names():
            canonical = HARNESS_CANONICAL.get(name, name)
            rows.append(
                {
                    "name": name,
                    "canonical": canonical,
                    "available": canonical in self.registry or name in self.registry,
                }
            )
        return rows

    def _resolve_harness_name(self, raw: str) -> str:
        cleaned = raw.strip()
        normalized = HARNESS_ALIASES.get(cleaned, cleaned)
        available = self.available_harness_names()
        if normalized not in available:
            raise Denied(
                "param",
                f"harness must be one of {', '.join(available)}; got {raw!r}",
                reason="param_not_in_choices",
                params={"field": "harness", "choices": list(available)},
            )
        return normalized

    def _resolve_team_spec(self, raw: str) -> str:
        cleaned = raw.strip()
        available = self.available_team_spec_names()
        if cleaned not in available:
            raise Denied(
                "param",
                f"team_spec must be one of {', '.join(available)}; got {raw!r}",
                reason="param_not_in_choices",
                params={"field": "team_spec", "choices": list(available)},
            )
        return cleaned

    def update(
        self,
        project_id: str,
        actor: Actor,
        *,
        team_spec: str | None = None,
        harness: str | None = None,
        authority_level: str | None = None,
    ) -> ProjectHarnessConfig:
        current = self.get(project_id)
        next_spec = current.team_spec if team_spec is None else self._resolve_team_spec(team_spec)
        next_harness = current.harness if harness is None else self._resolve_harness_name(harness)
        next_level = (
            current.authority_level
            if authority_level is None
            else parse_authority_level(authority_level).value
        )
        self._ensure_table()
        now = self.clock.now()
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO wb_project_harness("
                " project_id, team_spec, harness_name, authority_level, updated_by, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(project_id) DO UPDATE SET"
                " team_spec = excluded.team_spec,"
                " harness_name = excluded.harness_name,"
                " authority_level = excluded.authority_level,"
                " updated_by = excluded.updated_by,"
                " updated_at = excluded.updated_at",
                (project_id, next_spec, next_harness, next_level, actor.id, now),
            )
        return self.get(project_id)


def _project_target_devices(
    workflow: WorkflowService,
    project_id: str,
    actor: Actor,
    access: Access | None,
    governance: ChamberGovernance | None,
    settings: Settings | None,
) -> tuple[str, ...]:
    """Devices associated with ``project_id`` (stages, explicit assignments, else owner's locks
    or local deployment devices)."""
    devices: list[str] = []
    for row in workflow.store.db.query(
        "SELECT DISTINCT device_id FROM wf_stages WHERE project_id = ?",
        (project_id,),
    ):
        dev = str(row["device_id"] or "")
        if dev and dev not in devices:
            devices.append(dev)
    local_ids = (
        tuple(settings.device_ids)
        if settings is not None
        else (tuple(sorted(governance.local_devices)) if governance is not None else ())
    )
    if governance is not None:
        for dev in local_ids:
            try:
                assignment = governance.authority_for(dev).assignment_of(dev)
            except Exception:
                assignment = None
            if (
                assignment is not None
                and assignment.project_id == project_id
                and dev not in devices
            ):
                devices.append(dev)
    if not devices:
        if access is not None:
            owner = workflow.store.project_owner(project_id) or actor.id
            for row in access.locks.overview():
                dev = row["device_id"]
                if row["holder"] == owner and access.is_local(dev) and dev not in devices:
                    devices.append(dev)
        else:
            for dev in local_ids:
                if dev not in devices:
                    devices.append(dev)
    return tuple(devices)


def _is_verified_simulated_device(
    device_id: str,
    governance: ChamberGovernance | None,
    settings: Settings | None,
) -> bool:
    """Fail-closed check: only a local device with a birth-time-verified simulated driver
    (and ``kind == "simulated"`` in config when settings are provided) may enable L1/L2."""
    if governance is None or not governance.is_local(device_id):
        return False
    if settings is not None:
        try:
            spec = settings.device_config(device_id)
        except KeyError:
            return False
        if spec.kind != "simulated":
            return False
    driver = governance.driver_for(device_id)
    if driver is None or not is_driver_simulated(driver):
        return False
    return driver.capabilities().is_simulated is True


def _project_allows_sim_authority(
    workflow: WorkflowService,
    project_id: str,
    actor: Actor,
    access: Access | None,
    governance: ChamberGovernance | None,
    settings: Settings | None,
) -> bool:
    targets = _project_target_devices(workflow, project_id, actor, access, governance, settings)
    return bool(targets) and all(
        _is_verified_simulated_device(dev, governance, settings) for dev in targets
    )


def harness_view(
    store: ProjectHarnessStore,
    workflow: WorkflowService,
    project_id: str,
    actor: Actor,
    access: Access | None,
    *,
    settings: Settings | None = None,
    governance: ChamberGovernance | None = None,
) -> dict[str, Any]:
    cfg = store.get(project_id)
    spec = store.load_spec(cfg.team_spec)
    autonomy_switch_on = False
    if workflow.autonomy is not None:
        autonomy_switch_on = bool(workflow.autonomy.status(project_id).active)
    can_switch = access is None or workflow.store.project_owner(project_id) == actor.id
    sim_eligible = _project_allows_sim_authority(
        workflow, project_id, actor, access, governance, settings
    )
    return {
        "project_id": project_id,
        "current": {
            "team_spec": cfg.team_spec,
            "team_spec_hash": spec.spec_hash,
            "harness": cfg.harness,
            "mode": cfg.execution_mode,
            "authority_level": cfg.authority_level,
            "autonomy_enabled": workflow.autonomy is not None,
            "autonomy_switch_on": autonomy_switch_on,
            "updated_by": cfg.updated_by,
            "updated_at": cfg.updated_at,
        },
        "can_switch": can_switch,
        "available_team_specs": store.available_team_specs(),
        "available_harnesses": store.available_harnesses(),
        "available_authority_levels": list(AUTHORITY_LEVELS) if sim_eligible else ["L0"],
    }


def add_harness_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    store: ProjectHarnessStore,
    *,
    settings: Settings | None = None,
    governance: ChamberGovernance | None = None,
    access: Access | None = None,
    events: WorkbenchEventStore | None = None,
) -> None:
    """Mount ``GET/POST /wb/projects/{project_id}/harness``."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/projects/{project_id}/harness")
    async def get_harness(project_id: PathId, actor: Operator):
        unknown = denials.unknown("project", project_id)
        project_read(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown
        return harness_view(
            store, workflow, project_id, actor, access, settings=settings, governance=governance
        )

    @router.post("/projects/{project_id}/harness")
    async def update_harness(project_id: PathId, body: HarnessUpdateIn, actor: Operator):
        unknown = denials.unknown("project", project_id)
        project_write(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown
        if body.authority_level is not None:
            requested = parse_authority_level(body.authority_level).value
            if requested != "L0" and not _project_allows_sim_authority(
                workflow, project_id, actor, access, governance, settings
            ):
                raise refusals.agent_not_allowed_on_real_device(requested)
        updated = store.update(
            project_id,
            actor,
            team_spec=body.team_spec,
            harness=body.harness,
            authority_level=body.authority_level,
        )
        if events is not None:
            events.publish_best_effort(
                "bot.state",
                {
                    "action": "harness_updated",
                    "team_spec": updated.team_spec,
                    "harness": updated.harness,
                    "authority_level": updated.authority_level,
                    "operator": actor.id,
                },
                project_id=project_id,
            )
        return harness_view(
            store, workflow, project_id, actor, access, settings=settings, governance=governance
        )
