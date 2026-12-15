"""The literature role's three outside services, built from the settings (design §6.2, §6.7).

Building touches no network and imports no optional SDK: the web search makes its model client
at its first search, so a deployment without the ``anthropic`` package still starts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from growbridge.agents.dispatch import role_price
from growbridge.archive.clock import Clock
from growbridge.config import RoleModel, Settings
from growbridge.literature.fetch import SafeFetcher
from growbridge.literature.openalex import OpenAlex
from growbridge.literature.web_search import AnthropicWebSearch


@dataclass(frozen=True)
class LiteratureBackends:
    papers: Any  # search(query, limit) -> tuple[PaperRecord, ...]
    web: Any  # search(query) -> WebSearchResult
    fetcher: Any  # fetch(url) -> FetchedPage


def build_backends(settings: Settings, clock: Clock, role: RoleModel) -> LiteratureBackends:
    """OpenAlex with the deployment's contact address, the web search on the literature role's
    own model and price, and the fetcher within the configured limits."""
    limits = settings.literature_limits
    return LiteratureBackends(
        papers=OpenAlex(email=settings.ncbi_email),
        web=AnthropicWebSearch(model=role.model, price=role_price(role)),
        fetcher=SafeFetcher(
            clock=clock,
            timeout_seconds=limits.fetch_timeout_seconds,
            max_bytes=limits.max_source_bytes,
        ),
    )
