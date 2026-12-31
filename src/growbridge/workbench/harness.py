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
from growbridge.control.agent_authority import parse_authority_level
from growbridge.ports import Actor, Denied
from growbridge.workbench.common import Body
from growbridge.workbench.events import WorkbenchEventStore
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


def harness_view(
    store: ProjectHarnessStore,
    workflow: WorkflowService,
    project_id: str,
    actor: Actor,
    access: Access | None,
) -> dict[str, Any]:
    cfg = store.get(project_id)
    spec = store.load_spec(cfg.team_spec)
    autonomy_switch_on = False
    if workflow.autonomy is not None:
        autonomy_switch_on = bool(workflow.autonomy.status(project_id).active)
    can_switch = access is None or workflow.store.project_owner(project_id) == actor.id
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
        "available_authority_levels": list(AUTHORITY_LEVELS),
    }


def add_harness_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    store: ProjectHarnessStore,
    *,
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
        return harness_view(store, workflow, project_id, actor, access)

    @router.post("/projects/{project_id}/harness")
    async def update_harness(project_id: PathId, body: HarnessUpdateIn, actor: Operator):
        unknown = denials.unknown("project", project_id)
        project_write(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown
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
        return harness_view(store, workflow, project_id, actor, access)
