"""Paper search over OpenAlex: titles, abstracts and open-access links for a query.

Only the query text and the configured contact address (``mailto``, OpenAlex's polite pool)
leave this module. Each record keeps the work's canonical JSON so what was seen can be stored.
"""

import json
from dataclasses import dataclass
from typing import Any

import httpx

from growbridge.literature.quotes import doi_key

OPENALEX_URL = "https://api.openalex.org/works"
OPENALEX_SELECT = (
    "id,doi,title,publication_year,primary_location,authorships,"
    "cited_by_count,abstract_inverted_index,best_oa_location"
)
MAX_LIMIT = 10
MAX_AUTHORS = 3


class PapersUnavailable(Exception):
    """OpenAlex could not be reached or gave an answer that cannot be read."""


@dataclass(frozen=True)
class PaperRecord:
    openalex_id: str
    doi: str
    title: str
    year: int | None
    venue: str
    authors: tuple[str, ...]
    cited_by: int
    abstract: str
    oa_url: str
    raw: bytes


def rebuild_abstract(index: dict[str, list[int]] | None) -> str:
    if not index:
        return ""
    placed = [(position, word) for word, positions in index.items() for position in positions]
    return " ".join(word for _, word in sorted(placed))


def _oa_url(work: dict[str, Any]) -> str:
    location = work.get("best_oa_location") or {}
    return location.get("pdf_url") or location.get("landing_page_url") or ""


def _venue(work: dict[str, Any]) -> str:
    source = (work.get("primary_location") or {}).get("source") or {}
    return source.get("display_name") or ""


def _authors(work: dict[str, Any]) -> tuple[str, ...]:
    names = ((a.get("author") or {}).get("display_name") for a in work.get("authorships") or [])
    return tuple(name for name in names if name)[:MAX_AUTHORS]


def record_from_work(work: dict[str, Any]) -> PaperRecord:
    return PaperRecord(
        openalex_id=work.get("id") or "",
        doi=doi_key(work.get("doi") or ""),
        title=work.get("title") or "",
        year=work.get("publication_year"),
        venue=_venue(work),
        authors=_authors(work),
        cited_by=work.get("cited_by_count") or 0,
        abstract=rebuild_abstract(work.get("abstract_inverted_index")),
        oa_url=_oa_url(work),
        raw=json.dumps(work, sort_keys=True, ensure_ascii=False).encode(),
    )


class OpenAlex:
    def __init__(
        self,
        *,
        email: str | None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 20.0,
    ):
        self._email = email
        self._transport = transport
        self._timeout = timeout_seconds

    async def search(self, query: str, limit: int) -> tuple[PaperRecord, ...]:
        params = {
            "search": query,
            "per-page": str(max(1, min(limit, MAX_LIMIT))),
            "select": OPENALEX_SELECT,
        }
        if self._email:
            params["mailto"] = self._email
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout) as http:
                response = await http.get(OPENALEX_URL, params=params)
            response.raise_for_status()
            works = response.json()["results"]
            return tuple(record_from_work(work) for work in works)
        except httpx.HTTPStatusError as error:
            # Never str(error): it carries the request URL, with the contact address and query.
            status = error.response.status_code
            raise PapersUnavailable(f"OpenAlex answered HTTP {status}") from error
        except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as error:
            raise PapersUnavailable(
                f"OpenAlex gave no usable answer ({type(error).__name__})"
            ) from error
