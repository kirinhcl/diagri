"""Binds each model role's tools to the real services (architecture doc §4, §5.2).

``build_role_tools`` returns, per model role, exactly the tools of ``tools.ROLE_TOOLS[role]``.
Only the literature role reaches the web: its paper search, web search and page fetch use the
``literature`` dependency (``LiteratureBackends``; ``None`` means literature search is off).
There is no handler for any tool in ``tools.CONTROL_TOOLS``.
"""

from __future__ import annotations

from growbridge.agents.handlers_common import Deps
from growbridge.agents.role_registry import RoleRegistry, default_role_registry
from growbridge.agents.tools import Tool

__all__ = ["Deps", "build_role_tools"]


def build_role_tools(deps: Deps, *, registry: RoleRegistry | None = None) -> dict[str, list[Tool]]:
    active = registry if registry is not None else default_role_registry()
    return active.build_role_tools(deps)
