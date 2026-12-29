"""Declarative TOML team specifications, validation, and deterministic content hashing.

Loads packaged team specs via ``importlib.resources`` from ``growbridge.agents/specs/*.toml``
(``classic-5``, ``research-8``, ``steward-per-chamber``) or external TOML files by path,
validates safety and topology invariants, computes a deterministic SHA-256 ``spec_hash`` over
both spec metadata and resolved prompts, and projects into ``RoleRegistry``.
"""

from __future__ import annotations

import hashlib
import json
import math
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from growbridge.agents.role_registry import (
    CONTROL_TOOLS,
    DEFAULT_ROLE_SPECS,
    RoleRegistry,
    RoleSpec,
    SystemPrompt,
    ToolBuilder,
    _lazy_builder,
)
from growbridge.agents.roles import (
    AUDITOR,
    LITERATURE,
    PLANNER,
    RESEARCHER,
    orchestrator_system,
)
from growbridge.agents.tool_gateway import AutonomyTier
from growbridge.ports import Denied

SPECS_PACKAGE = "growbridge.agents"
SPECS_SUBDIR = "specs"
DEFAULT_TEAM_SPEC = "classic-5"

# Built-in web-reading tools: any role declaring one MUST set reads_web = true.
KNOWN_WEB_READING_TOOLS: frozenset[str] = frozenset(
    {"search_papers", "search_web", "fetch_source", "read_source"}
)

# Simulated-chamber setpoint write tools: only roles with holds_chamber_right = true may declare.
KNOWN_SETPOINT_TOOLS: frozenset[str] = frozenset({"propose_or_apply_sim_setpoint"})

KNOWN_WAKE_EVENTS: frozenset[str] = frozenset(
    {
        "user.message",
        "task.assigned",
        "task.done",
        "action.out_of_scope",
        "chamber.takeover",
        "chamber.drift",
        "chamber.alarm",
        "stage.started",
        "stage.audit_due",
        "stage.ended",
        "imaging.done",
        "allocation.changed",
        "queue.starved",
    }
)

VALID_INSTANCE_PER: frozenset[str] = frozenset({"project", "chamber"})
# L3 is explicitly excluded under D-sim-ai-setpoint-autonomy (stage controls remain operator-only).
VALID_AUTONOMY_TIERS: frozenset[str] = frozenset({"L0", "L1", "L2"})

_BUILTIN_PROMPTS: dict[str, SystemPrompt] = {
    "builtin:orchestrator": orchestrator_system,
    "builtin:planner": PLANNER.system,
    "builtin:researcher": RESEARCHER.system,
    "builtin:auditor": AUDITOR.system,
    "builtin:literature": LITERATURE.system,
}

_BUILTIN_TOOL_BUILDERS: dict[str, tuple[frozenset[str], ToolBuilder | None]] = {
    spec.name: (spec.tools, spec.tool_builder) for spec in DEFAULT_ROLE_SPECS
}

_SPECIALIST_TOOL_BUILDERS: dict[str, tuple[frozenset[str], ToolBuilder]] = {
    "controller": (
        frozenset(
            {
                "list_project_rounds",
                "read_round_history",
                "get_project_state",
                "get_run_status",
                "get_device_capabilities",
                "inspect_stage_data",
                "query_evidence",
                "read_chamber_setpoints",
                "propose_or_apply_sim_setpoint",
            }
        ),
        _lazy_builder("growbridge.agents.handlers_controller", "build_controller_tools"),
    ),
    "phenotyper": (
        frozenset(
            {
                "list_project_rounds",
                "read_round_history",
                "inspect_stage_data",
                "freeze_dataset",
                "run_local_analysis",
                "query_evidence",
                "list_phenotype_captures",
                "request_phenotype_capture",
            }
        ),
        _lazy_builder("growbridge.agents.handlers_phenotyper", "build_phenotyper_tools"),
    ),
    "coordinator": (
        frozenset(
            {
                "list_project_rounds",
                "read_round_history",
                "get_project_state",
                "get_run_status",
                "create_research_task",
                "delegate_task",
                "get_task_status",
                "read_artifact",
                "query_evidence",
                "list_project_chambers",
                "draft_chamber_allocation",
            }
        ),
        _lazy_builder("growbridge.agents.handlers_coordinator", "build_coordinator_tools"),
    ),
}

_TEAM_FIELDS = frozenset({"name", "version", "lead", "topology", "description"})
_ROLE_FIELDS = frozenset(
    {
        "title",
        "description",
        "system",
        "prompt_ref",
        "tools",
        "is_lead",
        "delegatable",
        "can_delegate_to",
        "delegates_to",
        "reads_web",
        "include_memory_tools",
        "deliverables",
        "undelivered_reason",
        "deadline_margin",
        "autonomy_tier",
        "wakes_on",
        "holds_chamber_right",
        "max_parallel",
        "instance_per",
    }
)


@dataclass(frozen=True)
class TeamRoleSpec:
    """Declarative role definition inside a ``TeamSpec``."""

    name: str
    title: str
    tools: frozenset[str]
    system: SystemPrompt
    prompt_ref: str | None = None
    include_memory_tools: bool = True
    is_lead: bool = False
    delegatable: bool = False
    can_delegate_to: frozenset[str] | None = frozenset()
    reads_web: bool = False
    deliverables: Mapping[str, str | None] = field(default_factory=dict)
    undelivered_reason: str = ""
    deadline_margin: float | None = None
    description: str = ""
    autonomy_tier: AutonomyTier = AutonomyTier.L0
    wakes_on: frozenset[str] = frozenset()
    holds_chamber_right: bool = False
    max_parallel: int | None = None
    instance_per: Literal["project", "chamber"] = "project"

    def __post_init__(self) -> None:
        object.__setattr__(self, "deliverables", MappingProxyType(dict(self.deliverables)))

    def to_role_spec(self) -> RoleSpec:
        """Convert to a runtime ``RoleSpec``, keeping built-in tool builders when compatible."""
        tool_builder: ToolBuilder | None = None
        builtin = _BUILTIN_TOOL_BUILDERS.get(self.name)
        if builtin is not None and builtin[0] == self.tools:
            tool_builder = builtin[1]
        else:
            specialist = _SPECIALIST_TOOL_BUILDERS.get(self.name)
            if specialist is not None and specialist[0] == self.tools:
                raw_builder = specialist[1]
                if self.name == "controller":
                    holds = self.holds_chamber_right

                    def _bound_controller(
                        deps: Any,
                        *,
                        _raw: ToolBuilder = raw_builder,
                        _holds: bool = holds,
                        **kwargs: Any,
                    ) -> Sequence[Any]:
                        return _raw(deps, holds_chamber_right=_holds, **kwargs)

                    tool_builder = _bound_controller
                else:
                    tool_builder = raw_builder
        return RoleSpec(
            name=self.name,
            tools=self.tools,
            system=self.system,
            tool_builder=tool_builder,
            include_memory_tools=self.include_memory_tools,
            is_lead=self.is_lead,
            delegatable=self.delegatable,
            can_delegate_to=self.can_delegate_to,
            reads_web=self.reads_web,
            deliverables=dict(self.deliverables),
            undelivered_reason=self.undelivered_reason,
            deadline_margin=self.deadline_margin,
            description=self.description,
        )

    def canonical_dict(self) -> dict[str, Any]:
        """Deterministic JSON-serializable representation used for ``TeamSpec.spec_hash``.

        Includes both ``prompt_ref`` and the resolved prompt text (both ``literature=True`` and
        ``literature=False`` variants for callable prompts) so any prompt edit updates the hash.
        """
        resolved_prompt: Any
        if callable(self.system):
            resolved_prompt = {
                "literature_true": self.system(True),
                "literature_false": self.system(False),
            }
        else:
            resolved_prompt = self.system
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "prompt_ref": self.prompt_ref,
            "resolved_prompt": resolved_prompt,
            "tools": sorted(self.tools),
            "include_memory_tools": self.include_memory_tools,
            "is_lead": self.is_lead,
            "delegatable": self.delegatable,
            "can_delegate_to": (
                None if self.can_delegate_to is None else sorted(self.can_delegate_to)
            ),
            "reads_web": self.reads_web,
            "deliverables": {k: self.deliverables[k] for k in sorted(self.deliverables)},
            "undelivered_reason": self.undelivered_reason,
            "deadline_margin": self.deadline_margin,
            "autonomy_tier": self.autonomy_tier.value,
            "wakes_on": sorted(self.wakes_on),
            "holds_chamber_right": self.holds_chamber_right,
            "max_parallel": self.max_parallel,
            "instance_per": self.instance_per,
        }


@dataclass(frozen=True)
class TeamSpec:
    """Validated declarative team specification with deterministic SHA-256 content hash."""

    name: str
    version: str
    lead: str
    topology: str
    description: str
    roles: Mapping[str, TeamRoleSpec]
    spec_hash: str
    source_path: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "roles", MappingProxyType(dict(self.roles)))

    @property
    def spec_id(self) -> str:
        """Compact identifier pairing spec name and short hash prefix."""
        return f"{self.name}@{self.spec_hash[:12]}"

    @property
    def role_names(self) -> tuple[str, ...]:
        return tuple(self.roles)

    def role(self, name: str) -> TeamRoleSpec:
        if name not in self.roles:
            raise KeyError(f"role {name!r} is not defined in team spec {self.name!r}")
        return self.roles[name]

    def per_chamber_roles(self) -> tuple[str, ...]:
        return tuple(name for name, spec in self.roles.items() if spec.instance_per == "chamber")

    def to_role_registry(self) -> RoleRegistry:
        """Build a validated ``RoleRegistry`` from this team specification."""
        return RoleRegistry(
            tuple(role_spec.to_role_spec() for role_spec in self.roles.values()),
            lead=self.lead,
        )


def _compute_spec_hash(
    *,
    name: str,
    version: str,
    lead: str,
    topology: str,
    description: str,
    roles: Mapping[str, TeamRoleSpec],
) -> str:
    canonical = {
        "team": {
            "name": name,
            "version": version,
            "lead": lead,
            "topology": topology,
            "description": description,
        },
        "roles": {role_name: roles[role_name].canonical_dict() for role_name in sorted(roles)},
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _parse_bool(
    raw: Mapping[str, Any],
    key: str,
    default: bool,
    *,
    role_name: str,
) -> bool:
    if key not in raw:
        return default
    val = raw[key]
    if not isinstance(val, bool):
        raise ValueError(f"role {role_name!r} {key!r} must be a boolean, got {type(val).__name__}")
    return val


def _parse_str_list(value: Any, *, field_name: str, role_name: str) -> list[str]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise ValueError(f"role {role_name!r} {field_name!r} must be a list of strings")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"role {role_name!r} {field_name!r} entries must be non-empty strings")
        items.append(item.strip())
    return items


def _parse_role(role_name: str, raw: Mapping[str, Any]) -> TeamRoleSpec:
    if not isinstance(role_name, str) or not role_name.strip():
        raise ValueError("role name must be a non-empty string")
    if not isinstance(raw, Mapping):
        raise ValueError(f"role {role_name!r} section must be a table")
    unknown = set(raw) - _ROLE_FIELDS
    if unknown:
        raise ValueError(f"unknown field(s) in role {role_name!r}: {sorted(unknown)}")

    # Prompt resolution: either prompt_ref or explicit system text (not both empty)
    prompt_ref = raw.get("prompt_ref")
    raw_system = raw.get("system")
    if prompt_ref is not None and raw_system is not None:
        raise ValueError(f"role {role_name!r} cannot specify both 'prompt_ref' and 'system'")
    system: SystemPrompt
    if prompt_ref is not None:
        if not isinstance(prompt_ref, str) or prompt_ref not in _BUILTIN_PROMPTS:
            raise ValueError(f"role {role_name!r} references unknown prompt_ref {prompt_ref!r}")
        system = _BUILTIN_PROMPTS[prompt_ref]
    elif isinstance(raw_system, str) and raw_system.strip():
        system = raw_system.strip()
    else:
        raise ValueError(f"role {role_name!r} requires non-empty 'system' or valid 'prompt_ref'")

    tools = frozenset(
        _parse_str_list(raw.get("tools", ()), field_name="tools", role_name=role_name)
    )
    forbidden = tools & CONTROL_TOOLS
    if forbidden:
        first = sorted(forbidden)[0]
        raise Denied(
            "model_role",
            f"role {role_name!r} in team spec may not declare control tool {first!r}",
            reason="tool_not_allowed",
            params={"role": role_name},
        )

    reads_web = _parse_bool(raw, "reads_web", False, role_name=role_name)
    web_tools_present = tools & KNOWN_WEB_READING_TOOLS
    if web_tools_present and not reads_web:
        raise ValueError(
            f"role {role_name!r} declares web-reading tool(s) {sorted(web_tools_present)} "
            "but does not set reads_web = true"
        )

    is_lead = _parse_bool(raw, "is_lead", False, role_name=role_name)
    if is_lead and reads_web:
        raise ValueError(f"lead role {role_name!r} cannot set reads_web = true")

    delegatable = _parse_bool(raw, "delegatable", False, role_name=role_name)
    include_memory_tools = _parse_bool(raw, "include_memory_tools", True, role_name=role_name)
    holds_chamber_right = _parse_bool(raw, "holds_chamber_right", False, role_name=role_name)
    if reads_web and holds_chamber_right:
        raise ValueError(
            f"role {role_name!r} cannot combine reads_web = true with holds_chamber_right = true"
        )
    setpoint_tools_present = tools & KNOWN_SETPOINT_TOOLS
    if setpoint_tools_present and not holds_chamber_right:
        raise ValueError(
            f"role {role_name!r} declares setpoint tool(s) {sorted(setpoint_tools_present)} "
            "but does not set holds_chamber_right = true"
        )

    if "can_delegate_to" in raw and "delegates_to" in raw:
        raise ValueError(f"role {role_name!r} cannot specify both can_delegate_to and delegates_to")
    raw_targets = raw.get("can_delegate_to", raw.get("delegates_to"))
    if raw_targets is None:
        can_delegate_to: frozenset[str] | None = None if is_lead else frozenset()
    else:
        can_delegate_to = frozenset(
            _parse_str_list(raw_targets, field_name="can_delegate_to", role_name=role_name)
        )

    raw_deliverables = raw.get("deliverables", {})
    if not isinstance(raw_deliverables, Mapping):
        raise ValueError(f"role {role_name!r} 'deliverables' must be a table")
    deliverables: dict[str, str | None] = {}
    for tool_name, field_check in raw_deliverables.items():
        if field_check is True or field_check == "":
            deliverables[str(tool_name)] = None
        elif isinstance(field_check, str):
            deliverables[str(tool_name)] = field_check
        else:
            raise ValueError(
                f"role {role_name!r} deliverable {tool_name!r} must be true or a result field name"
            )
    missing_deliverables = set(deliverables) - tools
    if missing_deliverables:
        raise ValueError(
            f"role {role_name!r} deliverables {sorted(missing_deliverables)} are not in its tools"
        )

    margin = raw.get("deadline_margin")
    if margin is not None:
        if (
            isinstance(margin, bool)
            or not isinstance(margin, int | float)
            or not math.isfinite(float(margin))
            or float(margin) <= 0
        ):
            raise ValueError(
                f"role {role_name!r} 'deadline_margin' must be a finite positive number"
            )
        margin = float(margin)

    raw_tier = raw.get("autonomy_tier", "L0")
    if isinstance(raw_tier, str) and raw_tier.strip().upper() == "L3":
        raise Denied(
            "model_role",
            f"role {role_name!r} cannot declare autonomy_tier = 'L3': "
            "L3 stage autonomy is forbidden under D-sim-ai-setpoint-autonomy",
            reason="model_no_controls",
            params={"role": role_name},
        )
    if not isinstance(raw_tier, str) or raw_tier not in VALID_AUTONOMY_TIERS:
        raise ValueError(
            f"role {role_name!r} invalid autonomy_tier {raw_tier!r}; "
            f"expected one of {sorted(VALID_AUTONOMY_TIERS)}"
        )
    autonomy_tier = AutonomyTier(raw_tier)

    wakes_on = frozenset(
        _parse_str_list(raw.get("wakes_on", ()), field_name="wakes_on", role_name=role_name)
    )
    unknown_events = wakes_on - KNOWN_WAKE_EVENTS
    if unknown_events:
        raise ValueError(
            f"role {role_name!r} references unknown wakes_on event(s): {sorted(unknown_events)}"
        )

    raw_instance_per = raw.get("instance_per", "project")
    if not isinstance(raw_instance_per, str) or raw_instance_per not in VALID_INSTANCE_PER:
        raise ValueError(
            f"role {role_name!r} invalid instance_per {raw_instance_per!r}; "
            f"expected one of {sorted(VALID_INSTANCE_PER)}"
        )
    instance_per: Literal["project", "chamber"] = (
        "chamber" if raw_instance_per == "chamber" else "project"
    )

    max_parallel = raw.get("max_parallel")
    if max_parallel is not None:
        if isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or max_parallel < 1:
            raise ValueError(f"role {role_name!r} 'max_parallel' must be a positive integer")

    return TeamRoleSpec(
        name=role_name,
        title=str(raw.get("title", role_name)),
        tools=tools,
        system=system,
        prompt_ref=prompt_ref,
        include_memory_tools=include_memory_tools,
        is_lead=is_lead,
        delegatable=delegatable,
        can_delegate_to=can_delegate_to,
        reads_web=reads_web,
        deliverables=deliverables,
        undelivered_reason=str(raw.get("undelivered_reason", "")),
        deadline_margin=margin,
        description=str(raw.get("description", "")),
        autonomy_tier=autonomy_tier,
        wakes_on=wakes_on,
        holds_chamber_right=holds_chamber_right,
        max_parallel=max_parallel,
        instance_per=instance_per,
    )


def _validate_topology(lead: str, roles: Mapping[str, TeamRoleSpec]) -> None:
    if lead not in roles:
        raise ValueError(f"team lead role {lead!r} is not defined in [roles]")
    if not roles[lead].is_lead:
        raise ValueError(f"team lead role {lead!r} must declare is_lead = true")

    extra_leads = sorted(name for name, spec in roles.items() if spec.is_lead and name != lead)
    if extra_leads:
        raise ValueError(
            f"only team lead {lead!r} may declare is_lead = true; unexpected lead(s): {extra_leads}"
        )

    # At most one role per team may hold the chamber write right (PR #246 §5.3)
    right_holders = [name for name, spec in roles.items() if spec.holds_chamber_right]
    if len(right_holders) > 1:
        raise ValueError(
            f"at most one role may set holds_chamber_right = true, got {sorted(right_holders)}"
        )

    # Validate delegation edges and detect cycles
    edges: dict[str, set[str]] = {}
    all_delegatable = {name for name, spec in roles.items() if spec.delegatable}
    for name, spec in roles.items():
        if spec.can_delegate_to is None:
            targets = all_delegatable - {name} if spec.is_lead else set()
        else:
            targets = set(spec.can_delegate_to)
            unknown_targets = targets - set(roles)
            if unknown_targets:
                raise ValueError(
                    f"role {name!r} delegates to unknown role(s): {sorted(unknown_targets)}"
                )
            if name in targets:
                raise ValueError(f"role {name!r} cannot delegate to itself")
            non_delegatable = sorted(t for t in targets if not roles[t].delegatable)
            if non_delegatable:
                raise ValueError(
                    f"role {name!r} cannot delegate to non-delegatable role(s): {non_delegatable}"
                )
        edges[name] = targets

    # DFS cycle detection
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def dfs(node: str, stack: list[str]) -> None:
        state[node] = 1
        for nxt in sorted(edges.get(node, ())):
            st = state.get(nxt, 0)
            if st == 1:
                cycle = " -> ".join([*stack[stack.index(nxt) :], nxt])
                raise ValueError(f"delegation cycle detected: {cycle}")
            if st == 0:
                dfs(nxt, [*stack, nxt])
        state[node] = 2

    for role_name in sorted(roles):
        if state.get(role_name, 0) == 0:
            dfs(role_name, [role_name])


def parse_team_spec_toml(text: str, *, source_path: Path | None = None) -> TeamSpec:
    """Parse and strictly validate a TOML team specification string."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid team spec TOML: {exc}") from exc

    team_section = data.get("team")
    if not isinstance(team_section, Mapping):
        raise ValueError("team spec requires a [team] table")
    unknown_team = set(team_section) - _TEAM_FIELDS
    if unknown_team:
        raise ValueError(f"unknown field(s) in [team]: {sorted(unknown_team)}")

    name = str(team_section.get("name", "")).strip()
    if not name:
        raise ValueError("[team].name must be a non-empty string")
    version = str(team_section.get("version", "1.0")).strip() or "1.0"
    lead = str(team_section.get("lead", "")).strip()
    if not lead:
        raise ValueError("[team].lead must be a non-empty string")
    topology = str(team_section.get("topology", "hub-and-spoke")).strip() or "hub-and-spoke"
    description = str(team_section.get("description", "")).strip()

    raw_roles = data.get("roles")
    if not isinstance(raw_roles, Mapping) or not raw_roles:
        raise ValueError("team spec requires a non-empty [roles] table")

    roles: dict[str, TeamRoleSpec] = {}
    for role_name, role_data in raw_roles.items():
        roles[str(role_name)] = _parse_role(str(role_name), role_data)

    _validate_topology(lead, roles)
    spec_hash = _compute_spec_hash(
        name=name,
        version=version,
        lead=lead,
        topology=topology,
        description=description,
        roles=roles,
    )
    return TeamSpec(
        name=name,
        version=version,
        lead=lead,
        topology=topology,
        description=description,
        roles=roles,
        spec_hash=spec_hash,
        source_path=source_path,
    )


def _packaged_specs_root() -> Any:
    return resources.files(SPECS_PACKAGE).joinpath(SPECS_SUBDIR)


def list_builtin_team_specs() -> tuple[str, ...]:
    """Return sorted names of all packaged TOML team specifications via ``importlib.resources``."""
    root = _packaged_specs_root()
    if not root.is_dir():
        return ()
    return tuple(
        sorted(
            entry.name[:-5]
            for entry in root.iterdir()
            if entry.is_file() and entry.name.endswith(".toml")
        )
    )


def load_team_spec(name_or_path: str | Path = DEFAULT_TEAM_SPEC) -> TeamSpec:
    """Load and validate a packaged team spec by name or a custom TOML file by path."""
    if isinstance(name_or_path, Path):
        path = name_or_path
        if not path.is_file():
            raise FileNotFoundError(f"team spec file not found: {path}")
        return parse_team_spec_toml(path.read_text(encoding="utf-8"), source_path=path)

    raw = str(name_or_path).strip()
    if not raw:
        raise ValueError("team spec name_or_path must be non-empty")

    # Check packaged specs via importlib.resources when a bare name (or name.toml) is given
    if "/" not in raw and "\\" not in raw:
        stem = raw[:-5] if raw.endswith(".toml") else raw
        packaged = _packaged_specs_root().joinpath(f"{stem}.toml")
        if packaged.is_file():
            resolved_path = packaged if isinstance(packaged, Path) else None
            return parse_team_spec_toml(
                packaged.read_text(encoding="utf-8"),
                source_path=resolved_path,
            )

    candidate = Path(raw)
    if candidate.is_file():
        return parse_team_spec_toml(candidate.read_text(encoding="utf-8"), source_path=candidate)

    available = ", ".join(list_builtin_team_specs())
    raise FileNotFoundError(f"unknown team spec {name_or_path!r}; available built-ins: {available}")
