"""Looks scientific names up in NCBI Taxonomy (E-utilities esearch, then one esummary).

Only the scientific name leaves this module: names that may come from a model are checked
against ``NAME_PATTERN`` first, and nothing else about the project or the session is sent.
Every request carries ``tool`` as NCBI asks of automated clients, plus ``email`` when one is
configured. Without an API key NCBI allows 3 requests per second, so requests are spaced
``NCBI_MIN_INTERVAL`` seconds apart.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any

import httpx
from pydantic import Field

from growbridge.archive.models import Model

NAME_PATTERN = re.compile(r"^[A-Z][a-z-]+(?: [a-z×.-]+){0,4}$")
MAX_NAME_LENGTH = 100
SPECIES_RANKS = frozenset({"species", "subspecies", "varietas", "forma"})
NCBI_TIMEOUT_SECONDS = 10.0
NCBI_MIN_INTERVAL = 0.34
NCBI_RETMAX = 5
MAX_NAMES = 3
# A name given to look up, by the researcher or in a draft: never empty, never past the bound, so
# whatever is recorded of it (an offer's terms, a draft's unverified names) stays bounded.
ScientificName = Annotated[str, Field(min_length=1, max_length=MAX_NAME_LENGTH)]
NCBI_BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NCBI_TOOL = "growbridge"


class TaxonHit(Model):
    taxid: int
    scientific_name: str
    rank: str
    common_name: str = ""
    division: str = ""
    genbank_division: str = ""

    @property
    def curie(self) -> str:
        return f"NCBITaxon:{self.taxid}"


class DroppedTaxon(Model):
    term: str
    reason: str
    taxid: int | None = None


class Lookup(Model):
    terms: tuple[str, ...]
    hits: tuple[TaxonHit, ...]
    dropped: tuple[DroppedTaxon, ...]


class TaxonomyUnavailable(Exception):
    """NCBI could not be reached or gave an answer that cannot be read."""


def is_scientific_name(name: str) -> bool:
    return len(name) <= MAX_NAME_LENGTH and NAME_PATTERN.match(name) is not None


def hit_from_summary(record: dict[str, Any]) -> TaxonHit:
    return TaxonHit(
        taxid=int(record["taxid"]),
        scientific_name=record.get("scientificname", ""),
        rank=record.get("rank", ""),
        common_name=record.get("commonname", ""),
        division=record.get("division", ""),
        genbank_division=record.get("genbankdivision", ""),
    )


def filter_records(
    found: dict[int, str], records: dict[str, dict[str, Any]]
) -> tuple[tuple[TaxonHit, ...], tuple[DroppedTaxon, ...]]:
    """Keep active species-level records; say why each other taxid was dropped."""
    hits: list[TaxonHit] = []
    rejected: list[DroppedTaxon] = []
    for taxid, name in found.items():
        record = records.get(str(taxid))
        if record is None or "error" in record:
            reason = "not_found"
        elif record.get("status") != "active":
            reason = "inactive"
        elif record.get("rank", "") not in SPECIES_RANKS:
            reason = f"rank:{record.get('rank', '')}"
        else:
            hits.append(hit_from_summary(record))
            continue
        rejected.append(DroppedTaxon(term=name, reason=reason, taxid=taxid))
    return tuple(hits), tuple(rejected)


class NcbiTaxonomy:
    def __init__(
        self,
        *,
        email: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = NCBI_TIMEOUT_SECONDS,
        min_interval: float = NCBI_MIN_INTERVAL,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._email = email
        self._transport = transport
        self._timeout = timeout
        self._min_interval = min_interval
        self._sleep = sleep
        self._monotonic = monotonic
        self._lock = asyncio.Lock()
        self._last_request: float | None = None

    async def lookup(self, terms: Sequence[str]) -> Lookup:
        candidates = tuple(terms)[:MAX_NAMES]
        names = tuple(t for t in candidates if is_scientific_name(t))
        dropped = [DroppedTaxon(term=t, reason="bad_name") for t in candidates if t not in names]
        if not names:
            return Lookup(terms=(), hits=(), dropped=tuple(dropped))
        async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout) as client:
            found: dict[int, str] = {}
            for name in names:
                ids = await self._search(client, name)
                if not ids:
                    dropped.append(DroppedTaxon(term=name, reason="not_found"))
                for taxid in ids:
                    found.setdefault(taxid, name)
            records = await self._summarize(client, list(found)) if found else {}
        try:
            hits, rejected = filter_records(found, records)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise TaxonomyUnavailable("NCBI esummary record has an unexpected shape") from error
        return Lookup(terms=names, hits=hits, dropped=(*dropped, *rejected))

    async def _search(self, client: httpx.AsyncClient, name: str) -> list[int]:
        params = {"db": "taxonomy", "term": f"{name}[All Names]", "retmax": str(NCBI_RETMAX)}
        body = await self._get(client, "esearch", params)
        try:
            ids = body["esearchresult"]["idlist"]
            return list(dict.fromkeys(int(i) for i in ids))
        except (KeyError, TypeError, ValueError) as error:
            raise TaxonomyUnavailable("NCBI esearch answer has an unexpected shape") from error

    async def _summarize(
        self, client: httpx.AsyncClient, taxids: list[int]
    ) -> dict[str, dict[str, Any]]:
        params = {"db": "taxonomy", "id": ",".join(map(str, taxids))}
        body = await self._get(client, "esummary", params)
        try:
            result = body["result"]
            return {uid: result[uid] for uid in result["uids"]}
        except (KeyError, TypeError) as error:
            raise TaxonomyUnavailable("NCBI esummary answer has an unexpected shape") from error

    async def _get(
        self, client: httpx.AsyncClient, endpoint: str, params: dict[str, str]
    ) -> dict[str, Any]:
        query = {**params, "retmode": "json", "tool": NCBI_TOOL}
        if self._email:
            query["email"] = self._email
        await self._pace()
        try:
            response = await client.get(f"{NCBI_BASE_URL}/{endpoint}.fcgi", params=query)
            if response.status_code != 200:
                raise TaxonomyUnavailable(f"NCBI answered HTTP {response.status_code}")
            body = response.json()
        except httpx.HTTPError as error:
            raise TaxonomyUnavailable(f"NCBI could not be reached: {error}") from error
        except ValueError as error:
            raise TaxonomyUnavailable("NCBI answer is not JSON") from error
        if not isinstance(body, dict):
            raise TaxonomyUnavailable("NCBI answer is not a JSON object")
        return body

    async def _pace(self) -> None:
        async with self._lock:
            if self._last_request is not None:
                wait = self._last_request + self._min_interval - self._monotonic()
                if wait > 0:
                    await self._sleep(wait)
            self._last_request = self._monotonic()
