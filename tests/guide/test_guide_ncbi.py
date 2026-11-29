"""NCBI lookup: only clean scientific names go out, only active species-level records stay."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from growbridge.guide.ncbi import NcbiTaxonomy, TaxonomyUnavailable

LETTUCE = {
    "uid": "4236",
    "status": "active",
    "rank": "species",
    "division": "eudicots",
    "scientificname": "Lactuca sativa",
    "commonname": "garden lettuce",
    "taxid": 4236,
    "akataxid": "",
    "genus": "",
    "species": "",
    "subsp": "",
    "modificationdate": "2023/02/10 00:00",
    "genbankdivision": "Plants and Fungi",
}


def record(taxid: int, **changes: Any) -> dict[str, Any]:
    return {**LETTUCE, "uid": str(taxid), "taxid": taxid, **changes}


class FakeNcbi:
    """Answers esearch from ``ids_by_term`` and esummary from ``records``; logs every request."""

    def __init__(
        self,
        ids_by_term: dict[str, list[str]],
        records: list[dict[str, Any]],
        on_request: Callable[[httpx.Request], None] | None = None,
    ) -> None:
        self.ids_by_term = ids_by_term
        self.records = {str(r["taxid"]): r for r in records}
        self.requests: list[httpx.Request] = []
        self._on_request = on_request

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._on_request:
            self._on_request(request)
        params = request.url.params
        if request.url.path.endswith("/esearch.fcgi"):
            ids = self.ids_by_term.get(params["term"], [])
            return httpx.Response(
                200, json={"esearchresult": {"count": str(len(ids)), "idlist": ids}}
            )
        ids = params["id"].split(",")
        result: dict[str, Any] = {"uids": ids}
        result.update({i: self.records[i] for i in ids})
        return httpx.Response(200, json={"result": result})

    def client(self, **kwargs: Any) -> NcbiTaxonomy:
        return NcbiTaxonomy(transport=httpx.MockTransport(self.handler), **kwargs)


def term(name: str) -> str:
    return f"{name}[All Names]"


async def test_species_hit_becomes_a_hit() -> None:
    fake = FakeNcbi({term("Lactuca sativa"): ["4236"]}, [LETTUCE])
    result = await fake.client().lookup(["Lactuca sativa"])
    assert result.terms == ("Lactuca sativa",)
    assert result.dropped == ()
    hit = result.hits[0]
    assert hit.curie == "NCBITaxon:4236"
    assert hit.rank == "species"
    assert hit.scientific_name == "Lactuca sativa"
    assert hit.common_name == "garden lettuce"
    assert hit.genbank_division == "Plants and Fungi"


async def test_variety_is_kept() -> None:
    variety = record(
        4237, rank="varietas", scientificname="Lactuca sativa var. capitata", commonname=""
    )
    fake = FakeNcbi({term("Lactuca sativa var. capitata"): ["4237"]}, [variety])
    result = await fake.client().lookup(["Lactuca sativa var. capitata"])
    assert [(h.taxid, h.rank) for h in result.hits] == [(4237, "varietas")]


async def test_genus_and_unknown_names_are_dropped() -> None:
    genus = record(4235, rank="genus", scientificname="Lactuca")
    fake = FakeNcbi({term("Lactuca"): ["4235"], term("Foo bar"): []}, [genus])
    result = await fake.client().lookup(["Lactuca", "Foo bar"])
    assert result.hits == ()
    reasons = {(d.term, d.reason, d.taxid) for d in result.dropped}
    assert reasons == {("Lactuca", "rank:genus", 4235), ("Foo bar", "not_found", None)}


async def test_inactive_record_is_dropped() -> None:
    old = record(999, status="deleted")
    fake = FakeNcbi({term("Lactuca sativa"): ["999"]}, [old])
    result = await fake.client().lookup(["Lactuca sativa"])
    assert result.hits == ()
    assert [(d.reason, d.taxid) for d in result.dropped] == [("inactive", 999)]


async def test_names_that_are_not_scientific_names_are_never_sent() -> None:
    fake = FakeNcbi({}, [])
    names = ["Lactuca OR Homo", "NCBITaxon:4236", "lettuce"]
    result = await fake.client().lookup(names)
    assert [d.reason for d in result.dropped] == ["bad_name"] * 3
    assert [d.term for d in result.dropped] == names
    assert fake.requests == []


async def test_requests_carry_tool_and_only_the_name() -> None:
    fake = FakeNcbi({term("Lactuca sativa"): ["4236"]}, [LETTUCE])
    await fake.client().lookup(["Lactuca sativa"])
    search, summary = fake.requests
    assert dict(search.url.params) == {
        "db": "taxonomy",
        "term": "Lactuca sativa[All Names]",
        "retmode": "json",
        "retmax": "5",
        "tool": "growbridge",
    }
    assert dict(summary.url.params) == {
        "db": "taxonomy",
        "id": "4236",
        "retmode": "json",
        "tool": "growbridge",
    }


async def test_email_is_sent_only_when_configured() -> None:
    fake = FakeNcbi({term("Lactuca sativa"): ["4236"]}, [LETTUCE])
    await fake.client(email="lab@example.org").lookup(["Lactuca sativa"])
    assert [r.url.params["email"] for r in fake.requests] == ["lab@example.org"] * 2


async def test_requests_are_spaced() -> None:
    clock = [100.0]
    starts: list[float] = []

    async def sleep(seconds: float) -> None:
        clock[0] += seconds

    names = ["Lactuca sativa", "Zea mays", "Oryza sativa"]
    ids = {term(n): [str(i)] for i, n in enumerate(names, start=1)}
    fake = FakeNcbi(
        ids,
        [record(i) for i in (1, 2, 3)],
        on_request=lambda _: starts.append(clock[0]),
    )
    await fake.client(sleep=sleep, monotonic=lambda: clock[0]).lookup(names)
    assert len(starts) == 4
    assert all(b - a >= 0.34 for a, b in zip(starts, starts[1:], strict=False))


def raising(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("slow", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        raising,
        lambda request: httpx.Response(500, text="oops"),
        lambda request: httpx.Response(200, text="<html>not json</html>"),
    ],
    ids=["timeout", "status_500", "not_json"],
)
async def test_unreachable_or_broken_answers_raise(
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    ncbi = NcbiTaxonomy(transport=httpx.MockTransport(handler))
    with pytest.raises(TaxonomyUnavailable):
        await ncbi.lookup(["Lactuca sativa"])


async def test_error_entry_for_an_unknown_id_is_not_found() -> None:
    unknown = {"uid": "4236000000", "error": "cannot get document summary"}
    fake = FakeNcbi({term("Lactuca sativa"): ["4236", "4236000000"]}, [LETTUCE])
    fake.records["4236000000"] = unknown
    result = await fake.client().lookup(["Lactuca sativa"])
    assert [h.taxid for h in result.hits] == [4236]
    assert [(d.reason, d.taxid) for d in result.dropped] == [("not_found", 4236000000)]


@pytest.mark.parametrize(
    "bad_record",
    [
        "not a dict",
        {**LETTUCE, "taxid": None},
        {**LETTUCE, "taxid": "abc"},
        {k: v for k, v in LETTUCE.items() if k != "taxid"},
        {**LETTUCE, "scientificname": None},
    ],
    ids=["not_dict", "taxid_none", "taxid_text", "taxid_missing", "name_none"],
)
async def test_malformed_record_raises_unavailable(bad_record: Any) -> None:
    fake = FakeNcbi({term("Lactuca sativa"): ["4236"]}, [LETTUCE])
    fake.records["4236"] = bad_record
    with pytest.raises(TaxonomyUnavailable):
        await fake.client().lookup(["Lactuca sativa"])


async def test_homonyms_are_both_offered_with_their_division() -> None:
    plant = record(1, scientificname="Ficus alba", genbankdivision="Plants and Fungi")
    animal = record(2, scientificname="Ficus alba", genbankdivision="Invertebrates")
    fake = FakeNcbi({term("Ficus alba"): ["1", "2", "1"]}, [plant, animal])
    result = await fake.client().lookup(["Ficus alba"])
    assert [(h.taxid, h.genbank_division) for h in result.hits] == [
        (1, "Plants and Fungi"),
        (2, "Invertebrates"),
    ]
    assert fake.requests[-1].url.params["id"] == "1,2"
