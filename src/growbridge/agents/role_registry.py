"""Declarative role registry for DiAGRI model roles.

Unifies the role definitions previously spread across ``tools.py`` (tool whitelists),
``handlers.py`` (tool builders), ``roles.py`` (system prompts), ``dispatch.py`` (lead role and
deadlines), ``handlers_orchestrator.py`` (delegatable targets), and ``run_end.py`` (deliverables
and web-reading isolation).

Model roles can never hold any tool in ``CONTROL_TOOLS``, regardless of how they are registered.
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from growbridge.agents.roles import (
    AUDITOR,
    LITERATURE,
    PLANNER,
    RESEARCHER,
    orchestrator_system,
)
from growbridge.ports import Denied

if TYPE_CHECKING:
    from growbridge.agents.tools import Tool, Toolset

SystemPrompt = str | Callable[[bool], str]
ToolBuilder = Callable[..., Sequence["Tool"]]

REPORT_TOOL = "publish_research_report"
# A claimed literature task's deadline lies this far past its run cap: the call under way, a
# restart and slack (design 2026-12-14, dependency wait).
LITERATURE_DEADLINE_MARGIN = 3000.0

# Stage and device control: never reachable from a model role, whatever the configuration says.
CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        "start_approved_stage",
        "pause_stage",
        "resume_stage",
        "stop_stage",
        "get_stage_status",
        "get_action_receipt",
        "record_manual_measurement",
        "approve_run_sheet",
        "approve_stage",
        "set_light",
        "set_exhaust",
        "set_fan",
        "set_outlet",
        "run_pump",
    }
)

_CONFIG_FIELDS = frozenset(
    {
        "tools",
        "system",
        "is_lead",
        "delegatable",
        "can_delegate_to",
        "reads_web",
        "deliverables",
        "undelivered_reason",
        "include_memory_tools",
        "deadline_margin",
        "description",
    }
)


@dataclass(frozen=True)
class RoleSpec:
    """Declarative specification of one model role."""

    name: str
    tools: frozenset[str]
    system: SystemPrompt
    tool_builder: ToolBuilder | None = None
    include_memory_tools: bool = True
    is_lead: bool = False
    delegatable: bool = False
    # None on a lead role means it may delegate to every registered ``delegatable`` role;
    # an explicit frozenset restricts delegation to that allowlist (empty = cannot delegate).
    can_delegate_to: frozenset[str] | None = frozenset()
    reads_web: bool = False
    deliverables: Mapping[str, str | None] = field(default_factory=dict)
    undelivered_reason: str = ""
    deadline_margin: float | None = None
    description: str = ""

    def render_system(self, *, literature: bool = True) -> str:
        if callable(self.system):
            return self.system(literature)
        return self.system

    @classmethod
    def from_config(
        cls,
        name: str,
        config: Mapping[str, Any],
        *,
        tool_builder: ToolBuilder | None = None,
    ) -> RoleSpec:
        """Build a ``RoleSpec`` from a declarative mapping (for example a TOML/JSON block)."""
        unknown = set(config) - _CONFIG_FIELDS
        if unknown:
            raise ValueError(f"unknown role config field(s) for {name!r}: {sorted(unknown)}")
        raw_system = config.get("system")
        if not isinstance(raw_system, str) or not raw_system.strip():
            raise ValueError(f"role {name!r} requires a non-empty 'system' prompt")
        raw_tools = config.get("tools", ())
        if isinstance(raw_tools, str) or not isinstance(raw_tools, Sequence | set | frozenset):
            raise ValueError(f"role {name!r} 'tools' must be a sequence or set of tool names")
        tools = frozenset(str(t) for t in raw_tools)
        is_lead = bool(config.get("is_lead", False))
        raw_targets = config.get("can_delegate_to")
        if raw_targets is None:
            can_delegate_to: frozenset[str] | None = None if is_lead else frozenset()
        elif isinstance(raw_targets, str) or not isinstance(
            raw_targets, Sequence | set | frozenset
        ):
            raise ValueError(
                f"role {name!r} 'can_delegate_to' must be a sequence or set of role names"
            )
        else:
            can_delegate_to = frozenset(str(r) for r in raw_targets)
        raw_deliverables = config.get("deliverables", {})
        if not isinstance(raw_deliverables, Mapping):
            raise ValueError(f"role {name!r} 'deliverables' must be a mapping")
        deliverables = {
            str(k): (None if v is None else str(v)) for k, v in raw_deliverables.items()
        }
        margin = config.get("deadline_margin")
        if margin is not None:
            if isinstance(margin, bool) or not isinstance(margin, int | float):
                raise ValueError(
                    f"role {name!r} 'deadline_margin' must be a finite positive number"
                )
            margin = float(margin)
            if not math.isfinite(margin) or margin <= 0:
                raise ValueError(
                    f"role {name!r} 'deadline_margin' must be a finite positive number"
                )
        return cls(
            name=name,
            tools=tools,
            system=raw_system,
            tool_builder=tool_builder,
            include_memory_tools=bool(config.get("include_memory_tools", False)),
            is_lead=is_lead,
            delegatable=bool(config.get("delegatable", False)),
            can_delegate_to=can_delegate_to,
            reads_web=bool(config.get("reads_web", False)),
            deliverables=deliverables,
            undelivered_reason=str(config.get("undelivered_reason", "")),
            deadline_margin=margin,
            description=str(config.get("description", "")),
        )


def _builder_accepts(builder: ToolBuilder, param: str) -> bool:
    try:
        sig = inspect.signature(builder)
    except (TypeError, ValueError):
        return False
    if param in sig.parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


class RoleRegistry:
    """Data-driven registry of model roles, tool whitelists, prompts, and delegation rules."""

    def __init__(self, specs: Sequence[RoleSpec] = (), *, lead: str | None = None):
        self._specs: dict[str, RoleSpec] = {}
        self._explicit_lead: str | None = lead
        for spec in specs:
            self.register(spec)
        if self._explicit_lead is not None and self._explicit_lead not in self._specs:
            raise ValueError(f"lead role {self._explicit_lead!r} is not registered")

    def register(self, spec: RoleSpec, *, replace: bool = False) -> RoleSpec:
        """Register one role after verifying it holds no control tool."""
        if not isinstance(spec.name, str) or not spec.name.strip():
            raise ValueError("role name must be a non-empty string")
        if spec.name in self._specs and not replace:
            raise ValueError(f"role {spec.name!r} is already registered")
        forbidden = spec.tools & CONTROL_TOOLS
        if forbidden:
            first = sorted(forbidden)[0]
            raise Denied(
                "model_role",
                f"role {spec.name!r} may not use tool {first!r}",
                reason="tool_not_allowed",
                params={"role": spec.name},
            )
        if spec.reads_web and "propose_or_apply_sim_setpoint" in spec.tools:
            raise ValueError(
                f"role {spec.name!r} cannot combine reads_web=True with setpoint write tools"
            )
        missing_deliverables = set(spec.deliverables) - spec.tools
        if missing_deliverables:
            raise ValueError(
                f"role {spec.name!r} deliverables {sorted(missing_deliverables)} are not in its "
                "tool whitelist"
            )
        self._specs[spec.name] = spec
        return spec

    def register_config(
        self,
        name: str,
        config: Mapping[str, Any],
        *,
        tool_builder: ToolBuilder | None = None,
        replace: bool = False,
    ) -> RoleSpec:
        """Declaratively build and register a role from a mapping."""
        spec = RoleSpec.from_config(name, config, tool_builder=tool_builder)
        return self.register(spec, replace=replace)

    def copy(self) -> RoleRegistry:
        """Return an independent copy of this registry."""
        return RoleRegistry(tuple(self._specs.values()), lead=self._explicit_lead)

    def get(self, role: str) -> RoleSpec:
        spec = self._specs.get(role)
        if spec is None:
            raise Denied(
                "model_role",
                f"{role!r} is not a model role",
                reason="unknown_role",
                params={"role": role},
            )
        return spec

    def find(self, role: str) -> RoleSpec | None:
        return self._specs.get(role)

    def __contains__(self, role: object) -> bool:
        return role in self._specs

    def __iter__(self) -> Iterator[str]:
        return iter(self._specs)

    def __len__(self) -> int:
        return len(self._specs)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._specs)

    @property
    def role_tools(self) -> dict[str, frozenset[str]]:
        return {name: spec.tools for name, spec in self._specs.items()}

    def tools_for(self, role: str) -> frozenset[str]:
        return self.get(role).tools

    def system_for(self, role: str, *, literature: bool = True) -> str:
        return self.get(role).render_system(literature=literature)

    @property
    def lead_roles(self) -> frozenset[str]:
        return frozenset(name for name, spec in self._specs.items() if spec.is_lead)

    @property
    def lead_role(self) -> str:
        if self._explicit_lead is not None:
            return self._explicit_lead
        leads = [name for name, spec in self._specs.items() if spec.is_lead]
        if "orchestrator" in leads:
            return "orchestrator"
        if leads:
            return leads[0]
        raise LookupError("no lead role is registered")

    def is_lead(self, role: str) -> bool:
        spec = self._specs.get(role)
        return bool(spec and spec.is_lead)

    @property
    def web_reading_roles(self) -> frozenset[str]:
        return frozenset(name for name, spec in self._specs.items() if spec.reads_web)

    def is_web_reading(self, role: str) -> bool:
        spec = self._specs.get(role)
        return bool(spec and spec.reads_web)

    def deliverables_for(self, role: str) -> Mapping[str, str | None]:
        spec = self._specs.get(role)
        return spec.deliverables if spec is not None else {}

    def undelivered_reason(self, role: str) -> str:
        spec = self._specs.get(role)
        if spec is not None and spec.undelivered_reason:
            return spec.undelivered_reason
        return f"ended without delivering a required result for {role}"

    def delegatable_targets(self, from_role: str | None = None) -> frozenset[str]:
        """Roles that may receive delegated tasks (globally or from ``from_role``)."""
        all_delegatable = frozenset(name for name, spec in self._specs.items() if spec.delegatable)
        if from_role is None:
            return all_delegatable
        spec = self.get(from_role)
        if spec.can_delegate_to is None:
            return all_delegatable - {from_role} if spec.is_lead else frozenset()
        return frozenset(name for name in spec.can_delegate_to if name in self._specs)

    def can_delegate(self, from_role: str, to_role: str) -> bool:
        if from_role not in self._specs:
            return False
        return to_role in self.delegatable_targets(from_role)

    def validate_delegation(self, from_role: str, to_role: str) -> None:
        """Raise ``Denied("model_role")`` if ``from_role`` may not delegate to ``to_role``."""
        self.get(from_role)
        if to_role not in self.delegatable_targets(from_role):
            raise Denied(
                "model_role",
                f"role {from_role!r} may not delegate to role {to_role!r}",
                reason="unknown_role",
                params={"role": to_role},
            )

    def validate_tools(self, role: str, allowed: Sequence[str] = ()) -> frozenset[str]:
        """Validate ``allowed`` against ``role``'s tool whitelist and ``CONTROL_TOOLS``."""
        role_set = self.get(role).tools
        for name in allowed:
            if name in CONTROL_TOOLS or name not in role_set:
                raise Denied(
                    "model_role",
                    f"role {role!r} may not use tool {name!r}",
                    reason="tool_not_allowed",
                    params={"role": role},
                )
        return frozenset(allowed) if allowed else role_set

    def build_toolset(
        self, role: str, tools: Sequence[Tool], allowed: Sequence[str] = ()
    ) -> Toolset:
        """Select the tools ``role`` may use, enforcing its whitelist and ``CONTROL_TOOLS``."""
        from growbridge.agents.tools import Toolset

        wanted = self.validate_tools(role, allowed)
        return Toolset(role, [t for t in tools if t.name in wanted and t.name not in CONTROL_TOOLS])

    def build_role_tools(self, deps: Any) -> dict[str, list[Tool]]:
        """Build tools for each role with a ``tool_builder``, checking each against its spec."""
        from growbridge.agents.handlers_memory import memory_tools

        built_all: dict[str, list[Tool]] = {}
        for name, spec in self._specs.items():
            if spec.tool_builder is None:
                continue
            kwargs: dict[str, Any] = {}
            if _builder_accepts(spec.tool_builder, "registry"):
                kwargs["registry"] = self
            if _builder_accepts(spec.tool_builder, "role"):
                kwargs["role"] = name
            built = list(spec.tool_builder(deps, **kwargs))
            if spec.include_memory_tools:
                built.extend(memory_tools(deps))
            names = {tool.name for tool in built}
            if names != spec.tools or names & CONTROL_TOOLS:
                raise RuntimeError(f"handlers for {name!r} do not match the role's tool list")
            if any(tool.reads_web for tool in built) and not spec.reads_web:
                raise RuntimeError(
                    f"role {name!r} includes web-reading tool(s) and must declare reads_web=True"
                )
            built_all[name] = built
        return built_all


def _lazy_builder(module: str, attr: str) -> ToolBuilder:
    """Resolve a built-in handler factory lazily to avoid circular imports at module load time."""

    def builder(deps: Any, **kwargs: Any) -> Sequence[Tool]:
        import importlib

        fn = getattr(importlib.import_module(module), attr)
        if not kwargs:
            return fn(deps)
        accepted = {k: v for k, v in kwargs.items() if _builder_accepts(fn, k)}
        return fn(deps, **accepted)

    builder.__name__ = attr
    return builder


DEFAULT_ROLE_SPECS: tuple[RoleSpec, ...] = (
    RoleSpec(
        name="orchestrator",
        tools=frozenset(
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
            }
        ),
        system=orchestrator_system,
        tool_builder=_lazy_builder(
            "growbridge.agents.handlers_orchestrator", "build_orchestrator_tools"
        ),
        is_lead=True,
        delegatable=False,
        can_delegate_to=None,
        description="Coordinates research tasks and summarizes results for the operator.",
    ),
    RoleSpec(
        name="planner",
        tools=frozenset(
            {
                "list_project_rounds",
                "read_round_history",
                "get_device_capabilities",
                "find_prior_runs",
                "check_experimental_design",
                "estimate_sample_size",
                "validate_run_sheet",
                "save_plan_draft",
                "query_evidence",
            }
        ),
        system=PLANNER.system,
        tool_builder=_lazy_builder("growbridge.agents.handlers_planner", "build_planner_tools"),
        delegatable=True,
        deliverables={"save_plan_draft": "saved"},
        undelivered_reason="ended without saving a run sheet draft",
        description="Designs experiments and run sheets.",
    ),
    RoleSpec(
        name="researcher",
        tools=frozenset(
            {
                "list_project_rounds",
                "read_round_history",
                "inspect_stage_data",
                "freeze_dataset",
                "query_evidence",
                "run_local_analysis",
                "submit_compute_job",
                "get_compute_job",
                "fetch_compute_artifacts",
                REPORT_TOOL,
            }
        ),
        system=RESEARCHER.system,
        tool_builder=_lazy_builder(
            "growbridge.agents.handlers_researcher", "build_researcher_tools"
        ),
        delegatable=True,
        deliverables={
            "freeze_dataset": None,
            "submit_compute_job": None,
            "fetch_compute_artifacts": None,
            REPORT_TOOL: None,
        },
        undelivered_reason="ended without freezing data, computing or publishing a report",
        description="Analyses frozen data and writes reports.",
    ),
    RoleSpec(
        name="auditor",
        tools=frozenset(
            {
                "list_project_rounds",
                "read_round_history",
                "get_project_state",
                "get_run_status",
                "inspect_stage_data",
                "get_stage_records",
                "raise_audit_finding",
            }
        ),
        system=AUDITOR.system,
        tool_builder=_lazy_builder("growbridge.agents.handlers_auditor", "build_auditor_tools"),
        delegatable=False,
        description="Audits stage execution against the approved plan.",
    ),
    RoleSpec(
        name="literature",
        tools=frozenset(
            {
                "list_project_rounds",
                "read_round_history",
                "query_evidence",
                "search_papers",
                "search_web",
                "fetch_source",
                "read_source",
                "propose_evidence_card",
                "report_no_sources",
                "propose_evidence_relation",
            }
        ),
        system=LITERATURE.system,
        tool_builder=_lazy_builder(
            "growbridge.agents.handlers_literature", "build_literature_tools"
        ),
        delegatable=True,
        reads_web=True,
        deliverables={"propose_evidence_card": None, "report_no_sources": None},
        undelivered_reason=(
            "ended without proposing an evidence card or reporting that no sources were found"
        ),
        deadline_margin=LITERATURE_DEADLINE_MARGIN,
        description="Searches papers and handbooks and proposes evidence cards.",
    ),
)


def create_default_role_registry() -> RoleRegistry:
    """Create a fresh ``RoleRegistry`` populated with DiAGRI's five built-in model roles."""
    return RoleRegistry(DEFAULT_ROLE_SPECS)


_DEFAULT_ROLE_REGISTRY = create_default_role_registry()


def default_role_registry() -> RoleRegistry:
    """The shared default ``RoleRegistry`` for the five built-in model roles."""
    return _DEFAULT_ROLE_REGISTRY


ROLE_TOOLS: dict[str, frozenset[str]] = _DEFAULT_ROLE_REGISTRY.role_tools
