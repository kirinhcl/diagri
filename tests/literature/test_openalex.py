import json

import httpx
import pytest

from growbridge.literature.openalex import (
    OPENALEX_URL,
    OpenAlex,
    PapersUnavailable,
    rebuild_abstract,
)

WORK = {
    "id": "https://openalex.org/W1",
    "doi": "https://doi.org/10.1/X",
    "title": "Tomato growth under heat",
    "publication_year": 2021,
    "primary_location": {"source": {"display_name": "Plant Journal"}},
    "authorships": [{"author": {"display_name": name}} for name in ("A", "B", "C", "D")],
    "cited_by_count": 12,
    "abstract_inverted_index": {"growth": [1], "Tomato": [0], "slows": [2]},
    "best_oa_location": {"pdf_url": "https://oa.example/p.pdf", "landing_page_url": "https://oa"},
}


def client_for(results, seen, email="lab@example.org", status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"results": results})

    return OpenAlex(email=email, transport=httpx.MockTransport(handler))


async def test_a_search_sends_the_query_the_limit_and_the_contact_email():
    seen = []
    await client_for([WORK], seen).search("tomato heat", 5)
    request = seen[0]
    assert str(request.url).startswith(OPENALEX_URL)
    params = request.url.params
    assert params["search"] == "tomato heat"
    assert params["per-page"] == "5"
    assert params["mailto"] == "lab@example.org"
    assert "abstract_inverted_index" in params["select"]


async def test_without_an_email_no_mailto_is_sent():
    seen = []
    await client_for([WORK], seen, email=None).search("tomato", 3)
    assert "mailto" not in seen[0].url.params


async def test_the_limit_is_capped_at_ten():
    seen = []
    await client_for([], seen).search("tomato", 50)
    await client_for([], seen).search("tomato", 0)
    assert seen[0].url.params["per-page"] == "10"
    assert seen[1].url.params["per-page"] == "1"


def test_the_abstract_is_rebuilt_in_word_order():
    assert rebuild_abstract({"growth": [1], "Tomato": [0], "slows": [2]}) == "Tomato growth slows"
    assert rebuild_abstract(None) == ""


async def test_a_record_carries_its_normalised_doi_and_canonical_json():
    (record,) = await client_for([WORK], []).search("tomato", 5)
    assert record.doi == "10.1/x"
    assert record.raw == json.dumps(WORK, sort_keys=True, ensure_ascii=False).encode()
    assert record.openalex_id == "https://openalex.org/W1"
    assert record.title == "Tomato growth under heat"
    assert record.year == 2021
    assert record.venue == "Plant Journal"
    assert record.authors == ("A", "B", "C")
    assert record.cited_by == 12
    assert record.abstract == "Tomato growth slows"
    assert record.oa_url == "https://oa.example/p.pdf"


async def test_a_sparse_work_gets_empty_defaults():
    (record,) = await client_for([{"id": "W2", "title": None, "doi": None}], []).search("x", 5)
    assert (record.doi, record.title, record.venue, record.oa_url, record.abstract) == ("",) * 5
    assert record.year is None and record.authors == () and record.cited_by == 0


async def test_the_landing_page_is_the_fallback_open_access_link():
    work = {**WORK, "best_oa_location": {"pdf_url": None, "landing_page_url": "https://oa"}}
    (record,) = await client_for([work], []).search("x", 5)
    assert record.oa_url == "https://oa"


@pytest.mark.parametrize("status", [500, 429])
async def test_a_server_error_makes_papers_unavailable(status):
    with pytest.raises(PapersUnavailable):
        await client_for([], [], status=status).search("x", 5)


async def test_a_non_json_answer_makes_papers_unavailable():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>"))
    with pytest.raises(PapersUnavailable):
        await OpenAlex(email=None, transport=transport).search("x", 5)


async def test_an_unreachable_server_makes_papers_unavailable():
    def handler(request):
        raise httpx.ConnectError("down")

    with pytest.raises(PapersUnavailable):
        await OpenAlex(email=None, transport=httpx.MockTransport(handler)).search("x", 5)


@pytest.mark.parametrize("status", [500, 429])
async def test_the_error_message_never_carries_the_contact_email_or_the_query(status):
    with pytest.raises(PapersUnavailable) as caught:
        await client_for([], [], status=status).search("secret topic", 5)
    assert "lab@example.org" not in str(caught.value)
    assert "secret topic" not in str(caught.value)
    assert str(status) in str(caught.value)


@pytest.mark.parametrize("body", [{}, {"results": None}, {"results": 5}, [], {"results": [3]}])
async def test_a_malformed_body_makes_papers_unavailable(body):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    with pytest.raises(PapersUnavailable):
        await OpenAlex(email="lab@example.org", transport=transport).search("x", 5)
