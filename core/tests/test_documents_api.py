"""The write path and search through the real ASGI app, on the in-memory index (no
Elasticsearch needed). The Elasticsearch backend itself is tested in
``test_elasticsearch_integration.py``."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from fastapi import FastAPI

from aisearch.config import Settings
from aisearch.ingestion import IngestionService
from aisearch.models import SiteRef
from tests.conftest import DOCUMENT, TenantKeys, bearer, services_of
from tests.memory_index import MemoryIndex

TICKETS = DOCUMENT | {
    "id": "1:fr",
    "title": "Changer un billet",
    "body": "Vous pouvez changer votre billet jusqu'a 24 heures avant le depart.",
    "type": "page",
}
BAGGAGE = DOCUMENT | {
    "id": "2:fr",
    "url": "https://www.example.com/fr/bagages",
    "title": "Bagages",
    "body": "Chaque voyageur a droit a deux bagages enregistres.",
    "type": "news",
    "taxonomy": {"topic": ["Bagages"]},
}
ENGLISH = DOCUMENT | {
    "id": "1:en",
    "locale": "en",
    "url": "https://www.example.com/en/tickets",
    "title": "Change a ticket",
    "body": "You can change your ticket up to 24 hours before departure.",
}


def memory(app: FastAPI) -> MemoryIndex:
    index = services_of(app).index
    assert isinstance(index, MemoryIndex)
    return index


# --- PUT and DELETE of one document ---


async def test_put_is_201_then_200_and_the_body_id_must_match_the_path(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    headers = bearer(tenant.secret)
    created = await client.put("/v1/documents/1%3Afr", json=TICKETS, headers=headers)
    assert created.status_code == 201
    assert created.headers["location"] == "/v1/documents/1%3Afr"
    assert created.json() == {"id": "1:fr", "chunks": 1}

    replaced = await client.put("/v1/documents/1:fr", json=TICKETS, headers=headers)  # raw colon
    assert replaced.status_code == 200
    assert "location" not in replaced.headers

    mismatch = await client.put("/v1/documents/9%3Afr", json=TICKETS, headers=headers)
    assert mismatch.status_code == 422
    assert mismatch.json()["errors"][0]["pointer"] == "/id"


async def test_a_body_that_is_empty_after_cleaning_is_422(
    client: httpx.AsyncClient, tenant: TenantKeys, app: FastAPI
) -> None:
    empty = TICKETS | {"body": "<script>x()</script><p> </p>"}
    response = await client.put("/v1/documents/1%3Afr", json=empty, headers=bearer(tenant.secret))
    assert response.status_code == 422
    assert response.json()["errors"][0]["pointer"] == "/body"
    assert not memory(app).sites.get("aisearch-demo")


async def test_markup_is_stripped_before_the_text_is_stored(
    client: httpx.AsyncClient, tenant: TenantKeys, app: FastAPI
) -> None:
    html = TICKETS | {"body": "<p>Changer&nbsp;un <b>billet</b></p><script>evil()</script>"}
    await client.put("/v1/documents/1%3Afr", json=html, headers=bearer(tenant.secret))
    (stored,) = memory(app).sites["aisearch-demo"].values()
    assert stored.chunk.text == "Changer un billet"
    assert stored.chunk.embedding_model_version == "hashing-v1-1024"


async def test_delete_one_is_204_even_when_absent(
    client: httpx.AsyncClient, tenant: TenantKeys, app: FastAPI
) -> None:
    headers = bearer(tenant.secret)
    await client.put("/v1/documents/1%3Afr", json=TICKETS, headers=headers)
    assert (await client.delete("/v1/documents/1%3Afr", headers=headers)).status_code == 204
    assert (await client.delete("/v1/documents/1%3Afr", headers=headers)).status_code == 204
    assert not memory(app).documents(
        SiteRef(tenant.tenant_id, "demo", "aisearch-demo", ("fr", "en"))
    )


async def test_delete_all_by_type_and_locale_counts_documents(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    headers = bearer(tenant.secret)
    for document in (TICKETS, BAGGAGE, ENGLISH):
        await client.put(f"/v1/documents/{document['id']}", json=document, headers=headers)
    by_type = await client.delete("/v1/documents?type=news", headers=headers)
    assert by_type.json() == {"deleted": 1}
    both = await client.delete("/v1/documents?type=page&locale=en", headers=headers)
    assert both.json() == {"deleted": 1}
    everything = await client.delete("/v1/documents", headers=headers)
    assert everything.json() == {"deleted": 1}
    assert (await client.delete("/v1/documents", headers=headers)).json() == {"deleted": 0}


# --- bulk and reindex ---


async def test_bulk_reports_each_rejected_document_and_writes_the_rest(
    client: httpx.AsyncClient, tenant: TenantKeys, app: FastAPI
) -> None:
    batch = [
        TICKETS,
        BAGGAGE | {"access": "private"},  # invalid
        ENGLISH | {"body": "<p></p>"},  # empty once cleaned
        TICKETS | {"title": "Same id, second time"},  # duplicate within the batch
        {"id": 7, "title": "not even a document"},
        ENGLISH,
    ]
    response = await client.post(
        "/v1/documents:bulk",
        json={"generation": "g1", "documents": batch},
        headers=bearer(tenant.secret),
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["generation"], body["accepted"]) == ("g1", 2)
    rejected = {r["index"]: r for r in body["rejected"]}
    assert set(rejected) == {1, 2, 3, 4}
    assert rejected[1]["id"] == "2:fr"
    assert rejected[1]["problem"]["status"] == 422
    assert rejected[1]["problem"]["errors"][0]["pointer"] == "/documents/1/access"
    assert rejected[2]["problem"]["errors"][0]["pointer"] == "/documents/2/body"
    assert rejected[3]["problem"]["errors"][0]["pointer"] == "/documents/3/id"
    assert rejected[4]["id"] is None
    stored = {s.chunk.document_id for s in memory(app).sites["aisearch-demo"].values()}
    assert stored == {"1:fr", "1:en"}
    assert memory(app).sites["aisearch-demo"]["1:fr#0"].chunk.title == "Changer un billet"


async def test_a_locale_the_site_does_not_serve_is_rejected_per_document(app: FastAPI) -> None:
    site = SiteRef("t", "french-only", "aisearch-french-only", ("fr",))
    result = await IngestionService(services_of(app)).bulk_upsert(site, "g", [TICKETS, ENGLISH])
    assert result.accepted == 1
    assert result.rejected[0].problem.errors[0].pointer == "/documents/1/locale"


# --- the url host must be a registered domain ---


async def test_a_foreign_url_host_is_rejected_per_document_in_a_batch(
    client: httpx.AsyncClient, tenant: TenantKeys, app: FastAPI
) -> None:
    batch = {
        "generation": "g",
        "documents": [TICKETS, BAGGAGE | {"url": "https://evil.example.net/bagages"}],
    }
    response = await client.post("/v1/documents:bulk", json=batch, headers=bearer(tenant.secret))
    assert response.status_code == 200
    result = response.json()
    assert result["accepted"] == 1
    assert result["rejected"][0]["index"] == 1
    assert result["rejected"][0]["problem"]["errors"][0]["pointer"] == "/documents/1/url"
    assert {s.chunk.document_id for s in memory(app).sites["aisearch-demo"].values()} == {"1:fr"}


@pytest.mark.parametrize(
    "url",
    [
        "https://www.example.com/fr/billets",  # registered host
        "https://WWW.Example.COM:8443/fr/billets",  # case and port do not matter
        "https://www.example.com./fr/billets",  # trailing dot (fully qualified)
        "https://shop.demo.test/fr/billets",  # "*.demo.test" covers subdomains
    ],
)
async def test_a_registered_host_or_wildcard_subdomain_is_accepted(
    client: httpx.AsyncClient, tenant: TenantKeys, url: str
) -> None:
    response = await client.put(
        "/v1/documents/1%3Afr", json=TICKETS | {"url": url}, headers=bearer(tenant.secret)
    )
    assert response.status_code == 201


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.net/fr/billets",  # plainly foreign
        "https://demo.test/fr/billets",  # "*.demo.test" is subdomains only
        "https://evildemo.test/fr/billets",  # a suffix is not a subdomain
        "https://www.example.com.evil.net/fr/billets",
        "https://www.example.com@evil.net/fr/billets",  # the host is after the "@"
    ],
)
async def test_a_foreign_or_look_alike_host_is_422_with_the_url_pointer(
    client: httpx.AsyncClient, tenant: TenantKeys, url: str
) -> None:
    response = await client.put(
        "/v1/documents/1%3Afr", json=TICKETS | {"url": url}, headers=bearer(tenant.secret)
    )
    assert response.status_code == 422
    assert response.json()["errors"][0]["pointer"] == "/url"


async def test_a_url_without_a_usable_host_says_so(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    url = "https://www.example.com:99999/fr/billets"  # passes the schema, but no valid port
    response = await client.put(
        "/v1/documents/1%3Afr", json=TICKETS | {"url": url}, headers=bearer(tenant.secret)
    )
    assert response.status_code == 422
    error = response.json()["errors"][0]
    assert error["pointer"] == "/url"
    assert "no usable host" in error["detail"]


async def test_a_unicode_host_matches_its_registered_xn_form(app: FastAPI) -> None:
    site = SiteRef("t", "idn", "aisearch-idn", ("fr", "en"), ("xn--exmple-cua.com",))
    unicode_host = TICKETS | {"url": "https://exämple.com/fr/billets"}
    result = await IngestionService(services_of(app)).bulk_upsert(site, "g", [unicode_host])
    assert result.accepted == 1
    assert not result.rejected


async def test_a_site_without_registered_domains_accepts_any_url_host(app: FastAPI) -> None:
    site = SiteRef("t", "open", "aisearch-open", ("fr", "en"))
    foreign = TICKETS | {"url": "https://anywhere.example.net/fr/billets"}
    result = await IngestionService(services_of(app)).bulk_upsert(site, "g", [foreign])
    assert result.accepted == 1
    assert not result.rejected


async def test_reindex_completion_deletes_stale_and_is_idempotent(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    headers = bearer(tenant.secret)
    await client.put("/v1/documents/2%3Afr", json=BAGGAGE, headers=headers)  # stale at the end
    bulk = {"generation": "g1", "documents": [TICKETS]}
    assert (await client.post("/v1/documents:bulk", json=bulk, headers=headers)).status_code == 200
    first = await client.post("/v1/reindex/g1:complete", headers=headers)
    assert first.json() == {"generation": "g1", "deleted": 1}
    assert (await client.post("/v1/reindex/g1:complete", headers=headers)).json()["deleted"] == 1

    late = await client.post("/v1/documents:bulk", json=bulk, headers=headers)
    assert late.status_code == 409
    assert late.json()["type"] == "urn:tink:ai-search:problem:generation-completed"


async def test_completing_a_generation_that_never_received_a_batch_is_404_and_deletes_nothing(
    client: httpx.AsyncClient, tenant: TenantKeys, app: FastAPI
) -> None:
    headers = bearer(tenant.secret)
    await client.put("/v1/documents/1%3Afr", json=TICKETS, headers=headers)
    response = await client.post("/v1/reindex/nope:complete", headers=headers)
    assert response.status_code == 404
    assert len(memory(app).sites["aisearch-demo"]) == 1


# --- the body limit while reading ---


@pytest.fixture
def small_limit_app(make_settings: Callable[..., Settings]) -> FastAPI:
    from aisearch.app import create_app

    return create_app(make_settings(max_body_bytes=2048))


async def test_a_chunked_body_over_the_limit_is_413_without_a_content_length(
    small_limit_app: FastAPI,
    make_client: Callable[..., httpx.AsyncClient],
) -> None:
    from aisearch.db import session_scope
    from aisearch.tenants.service import TenantService

    with session_scope(services_of(small_limit_app).session_factory) as session:
        service = TenantService(session)
        created = service.create_tenant("Small", slug="small", allowed_domains=["a.example.com"])
        secret = service.issue_key(created.id, "secret").plaintext

    async def stream() -> AsyncIterator[bytes]:
        yield b'{"generation": "g", "documents": ['
        for _ in range(10):
            yield b" " * 1024  # no Content-Length with a generator body

    async with make_client(small_limit_app) as client:
        response = await client.post(
            "/v1/documents:bulk",
            content=stream(),
            headers=bearer(secret) | {"Content-Type": "application/json"},
        )
    assert response.status_code == 413
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["type"] == "urn:tink:ai-search:problem:payload-too-large"


# --- search ---


async def seed(client: httpx.AsyncClient, tenant: TenantKeys, *documents: dict) -> None:
    for document in documents:
        response = await client.put(
            f"/v1/documents/{document['id']}", json=document, headers=bearer(tenant.secret)
        )
        assert response.status_code == 201


async def test_search_is_filtered_by_locale_and_type_and_returns_one_hit_per_document(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    many_chunks = BAGGAGE | {"body": " ".join(["bagages valises sacs"] * 400)}  # several chunks
    await seed(client, tenant, TICKETS, many_chunks, ENGLISH)
    headers = bearer(tenant.secret)

    fr = await client.post(
        "/v1/search", json={"query": "changer billet bagages", "locale": "fr"}, headers=headers
    )
    hits = fr.json()["hits"]
    assert sorted(h["id"] for h in hits) == ["1:fr", "2:fr"]  # no English document, one hit each
    assert hits[0]["score"] == 1.0
    assert all(0 <= h["score"] <= 1 and len(h["snippet"]) <= 303 for h in hits)

    only_news = await client.post(
        "/v1/search",
        json={"query": "changer billet bagages", "locale": "fr", "filters": {"type": ["news"]}},
        headers=headers,
    )
    assert [h["id"] for h in only_news.json()["hits"]] == ["2:fr"]

    by_term = await client.post(
        "/v1/search",
        json={
            "query": "changer billet bagages",
            "locale": "fr",
            "filters": {"taxonomy": {"topic": ["Bagages"]}},
        },
        headers=headers,
    )
    assert [h["id"] for h in by_term.json()["hits"]] == ["2:fr"]


async def test_search_pages_with_a_cursor_that_is_bound_to_its_query(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    await seed(client, tenant, TICKETS, BAGGAGE, DOCUMENT | {"id": "3:fr", "title": "Billet"})
    headers = bearer(tenant.secret)
    request = {"query": "billet bagages depart", "locale": "fr", "limit": 2}

    first = (await client.post("/v1/search", json=request, headers=headers)).json()
    assert len(first["hits"]) == 2
    assert first["next_cursor"]
    second = (
        await client.post(
            "/v1/search", json=request | {"cursor": first["next_cursor"]}, headers=headers
        )
    ).json()
    assert len(second["hits"]) == 1
    assert second["next_cursor"] is None
    ids = [h["id"] for h in first["hits"] + second["hits"]]
    assert len(set(ids)) == 3

    other = await client.post(
        "/v1/search",
        json=request | {"query": "autre chose", "cursor": first["next_cursor"]},
        headers=headers,
    )
    assert other.status_code == 422
    assert other.json()["errors"][0]["pointer"] == "/cursor"
    garbage = await client.post(
        "/v1/search", json=request | {"cursor": "not-a-cursor"}, headers=headers
    )
    assert garbage.status_code == 422


async def test_search_on_a_site_with_no_documents_is_an_empty_page(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    response = await client.post(
        "/v1/search", json={"query": "billet", "locale": "fr"}, headers=bearer(tenant.secret)
    )
    assert response.json() == {"hits": [], "next_cursor": None}


async def test_only_the_document_routes_take_a_large_body(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    headers = bearer(tenant.secret) | {"Content-Type": "application/json"}
    big = b" " * (100 * 1024)  # over the 64 KiB of the other routes, far under the 16 MiB

    search = await client.post("/v1/search", content=big, headers=headers)
    assert search.status_code == 413
    assert search.headers["content-type"].startswith("application/problem+json")
    assert search.json()["type"] == "urn:tink:ai-search:problem:payload-too-large"
    assert search.json()["instance"] == "/v1/search"
    assert "64 KiB" in search.json()["detail"]

    for method, path in (("POST", "/v1/documents:bulk"), ("PUT", "/v1/documents/123%3Afr")):
        response = await client.request(method, path, content=big, headers=headers)
        assert response.status_code != 413, path  # refused as a body, not for its size

    async def stream() -> AsyncIterator[bytes]:
        for _ in range(100):
            yield b" " * 1024  # no Content-Length with a generator body

    chunked = await client.post("/v1/search", content=stream(), headers=headers)
    assert chunked.status_code == 413


def test_the_large_body_routes_are_real_routes(app: FastAPI) -> None:
    from aisearch.api.v1.documents import LARGE_BODY_ROUTES

    paths = app.openapi()["paths"]
    for method, path in LARGE_BODY_ROUTES:
        assert method.lower() in paths[path], (method, path)
