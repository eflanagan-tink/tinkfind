"""The Elasticsearch backend, and upsert to search, against the real local Elasticsearch.

Marked ``integration``: skipped cleanly when Elasticsearch is not reachable (start it with
``docker compose up -d``; credentials come from the repo-root ``.env``). Every test uses its own
throwaway index prefix (``zz-test-<random>``) and deletes its indexes afterwards.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from aisearch.backends.elasticsearch import ElasticsearchIndexBackend
from aisearch.config import Settings
from aisearch.embedders.hashing import HashingEmbedder, embed_text
from aisearch.errors import IndexMismatchError
from aisearch.interfaces import GenerationClosedError, GenerationUnknownError, IndexSpec
from aisearch.models import Chunk, RetrievalQuery, SiteRef
from tests.conftest import TenantKeys, bearer, services_of

pytestmark = pytest.mark.integration

SPEC = IndexSpec(HashingEmbedder.dimensions, HashingEmbedder.model_version)
T0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)


class Clock:
    """The backend's clock, set by the test so generation timing is exact."""

    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def at(self, minutes: int) -> None:
        self.now = T0 + timedelta(minutes=minutes)


async def _delete_indexes(client: httpx.AsyncClient, prefix: str) -> None:
    listed = await client.get(f"/_cat/indices/{prefix}-*", params={"format": "json", "h": "index"})
    if listed.status_code == 200:
        for row in listed.json():
            await client.delete(f"/{row['index']}")


@pytest.fixture
async def es_settings() -> Settings:
    settings = Settings()  # ../.env: URL and credentials of the local Elasticsearch
    probe = ElasticsearchIndexBackend.from_settings(settings)
    try:
        if (await probe.health()).status != "up":
            pytest.skip("Elasticsearch is not reachable (docker compose up -d)")
    finally:
        await probe.aclose()
    return settings


@pytest.fixture
def prefix() -> str:
    return f"zz-test-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(autouse=True)
async def _remove_test_indexes(es_settings: Settings, prefix: str) -> AsyncIterator[None]:
    """Whatever a test (or the app it builds) created under the test prefix goes away."""
    yield
    cleaner = ElasticsearchIndexBackend.from_settings(es_settings)
    try:
        await _delete_indexes(cleaner._client, prefix)
    finally:
        await cleaner.aclose()


@pytest.fixture
async def backend(es_settings: Settings, clock: Clock) -> AsyncIterator[ElasticsearchIndexBackend]:
    backend = ElasticsearchIndexBackend.from_settings(es_settings)
    backend._clock = clock
    try:
        yield backend
    finally:
        await backend.aclose()


@pytest.fixture
async def site(backend: ElasticsearchIndexBackend, prefix: str) -> SiteRef:
    site = SiteRef("tenant", "bk", f"{prefix}-bk", ("fr", "en"))
    await backend.ensure_index(site, SPEC)
    return site


def chunks(
    document_id: str,
    texts: list[str],
    *,
    title: str = "Titre",
    doc_type: str = "page",
    taxonomy: dict[str, list[str]] | None = None,
) -> list[Chunk]:
    locale = document_id.rsplit(":", 1)[-1]
    return [
        Chunk(
            document_id=document_id,
            ordinal=i,
            text=text,
            vector=embed_text(f"{title}\n\n{text}"),
            embedding_model_version=SPEC.embedding_model_version,
            url=f"https://www.example.com/{locale}/{document_id.split(':')[0]}",
            title=title,
            locale=locale,
            type=doc_type,
            updated_at=T0,
            taxonomy=taxonomy or {},
        )
        for i, text in enumerate(texts)
    ]


async def total_chunks(backend: ElasticsearchIndexBackend, site: SiteRef, **term: str) -> int:
    await backend.refresh(site)
    query: dict[str, Any] = {"bool": {"filter": [{"term": {k: v}} for k, v in term.items()]}}
    response = await backend._client.post(f"/{site.index_alias}/_count", json={"query": query})
    return int(response.json()["count"])


async def search_ids(backend: ElasticsearchIndexBackend, site: SiteRef, query: RetrievalQuery):
    await backend.refresh(site)
    bm25 = await backend.bm25_search(site, query)
    knn = await backend.knn_search(site, embed_text(query.text), query)
    return [p.document_id for p in bm25], [p.document_id for p in knn]


# --- replace semantics ---


async def test_update_replaces_every_chunk_and_leaves_no_old_tail(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    first = await backend.upsert_document(
        site, "1:fr", chunks("1:fr", ["alpha un", "beta deux", "gamma trois"])
    )
    # No refresh in between: the old chunk count must come from a real-time read.
    second = await backend.upsert_document(site, "1:fr", chunks("1:fr", ["delta quatre"]))
    assert (first.created, first.chunks) == (True, 3)
    assert (second.created, second.chunks) == (False, 1)

    assert await total_chunks(backend, site, doc_id="1:fr") == 1
    query = RetrievalQuery("gamma", "fr", 10)
    assert await search_ids(backend, site, query) == (
        [],
        ["1:fr"],
    )  # kNN always returns the nearest
    passages = await backend.bm25_search(site, RetrievalQuery("delta", "fr", 10))
    assert [p.text for p in passages] == ["delta quatre"]


async def test_delete_document_removes_all_chunks_and_is_idempotent(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    await backend.upsert_document(site, "1:fr", chunks("1:fr", ["un", "deux", "trois"]))
    assert await backend.delete_document(site, "1:fr") is True
    assert await backend.delete_document(site, "1:fr") is False
    assert await total_chunks(backend, site) == 0


# --- delete by type and locale ---


async def test_delete_by_type_and_locale_counts_documents_not_chunks(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    for document_id, doc_type in [("1:fr", "page"), ("2:fr", "news"), ("1:en", "page")]:
        await backend.upsert_document(
            site, document_id, chunks(document_id, ["a", "b", "c"], doc_type=doc_type)
        )
    assert await backend.delete_documents(site, doc_type="news") == 1
    assert await backend.delete_documents(site, doc_type="page", locale="en") == 1
    assert await total_chunks(backend, site, doc_id="1:fr") == 3  # untouched
    assert await backend.delete_documents(site, locale="en") == 0  # nothing left to match
    assert await backend.delete_documents(site) == 1
    assert await total_chunks(backend, site) == 0


# --- generations ---


async def test_purge_stale_keeps_stamped_documents_and_a_put_made_during_the_reindex(
    backend: ElasticsearchIndexBackend, site: SiteRef, clock: Clock
) -> None:
    clock.at(0)
    for document_id in ("old-1:fr", "old-2:fr", "kept:fr"):
        await backend.upsert_document(site, document_id, chunks(document_id, ["texte", "suite"]))

    clock.at(10)
    state = await backend.mark_generation(site, "g1")
    assert state.started_at == T0 + timedelta(minutes=10)
    clock.at(11)
    assert (await backend.mark_generation(site, "g1")).started_at == state.started_at  # idempotent

    clock.at(12)
    await backend.upsert_document(site, "kept:fr", chunks("kept:fr", ["neuf"]), generation="g1")
    clock.at(13)  # a live edit through a plain PUT while the reindex runs, with no generation
    await backend.upsert_document(site, "live:fr", chunks("live:fr", ["edition en direct"]))

    clock.at(20)
    assert await backend.purge_stale(site, "g1") == 2  # old-1 and old-2, as documents
    assert await backend.purge_stale(site, "g1") == 2  # repeating returns the stored result

    await backend.refresh(site)
    remaining = {
        p.document_id
        for p in await backend.bm25_search(
            site, RetrievalQuery("texte neuf edition direct", "fr", 50)
        )
    }
    assert remaining == {"kept:fr", "live:fr"}
    with pytest.raises(GenerationClosedError):
        await backend.mark_generation(site, "g1")


async def test_completing_a_generation_that_never_started_deletes_nothing(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    await backend.upsert_document(site, "1:fr", chunks("1:fr", ["texte"]))
    with pytest.raises(GenerationUnknownError):
        await backend.purge_stale(site, "never-sent")
    assert await total_chunks(backend, site) == 1


# --- search ---


async def test_both_searches_are_filtered_by_locale_type_and_taxonomy(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    await backend.upsert_document(
        site,
        "1:fr",
        chunks("1:fr", ["Changer un billet avant le départ"], taxonomy={"topic": ["Billets"]}),
    )
    await backend.upsert_document(
        site, "1:en", chunks("1:en", ["Change a ticket before departure"])
    )
    await backend.upsert_document(
        site,
        "2:fr",
        chunks("2:fr", ["Changer de bagage"], doc_type="news", taxonomy={"topic": ["Bagages"]}),
    )

    fr = RetrievalQuery("changer billet", "fr", 10)
    bm25, knn = await search_ids(backend, site, fr)
    assert set(bm25) <= {"1:fr", "2:fr"} and set(knn) == {"1:fr", "2:fr"}  # never 1:en
    en = RetrievalQuery("change ticket", "en", 10)
    assert await search_ids(backend, site, en) == (["1:en"], ["1:en"])

    news = RetrievalQuery("changer", "fr", 10, types=("news",))
    assert await search_ids(backend, site, news) == (["2:fr"], ["2:fr"])
    topic = RetrievalQuery("changer", "fr", 10, taxonomy={"topic": ["Billets", "Autre"]})
    assert await search_ids(backend, site, topic) == (["1:fr"], ["1:fr"])
    both = RetrievalQuery("changer", "fr", 10, taxonomy={"topic": ["Billets"], "x": ["y"]})
    assert await search_ids(backend, site, both) == ([], [])  # every vocabulary must match


async def test_accents_are_folded_and_french_is_stemmed(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    await backend.upsert_document(
        site, "1:fr", chunks("1:fr", ["Les billets sont remboursés avant l'été"])
    )
    await backend.refresh(site)
    for words in ("billet", "rembourses", "ete"):
        found = await backend.bm25_search(site, RetrievalQuery(words, "fr", 5))
        assert [p.document_id for p in found] == ["1:fr"], words


async def test_an_index_of_another_embedding_model_is_refused(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    backend._ensured.clear()
    with pytest.raises(IndexMismatchError):
        await backend.ensure_index(site, IndexSpec(1024, "bge-m3-v1"))


async def test_searching_a_site_without_an_index_is_empty(
    backend: ElasticsearchIndexBackend, prefix: str
) -> None:
    nobody = SiteRef("t", "nobody", f"{prefix}-nobody", ("fr",))
    assert await backend.bm25_search(nobody, RetrievalQuery("x", "fr", 5)) == []


# --- upsert to search, through the API ---


@pytest.fixture
def settings(
    make_settings: Callable[..., Settings], es_settings: Settings, prefix: str
) -> Settings:
    """Overrides the conftest fixture: the app of this module uses the real index backend."""
    return make_settings(
        index_backend="elasticsearch",
        index_prefix=prefix,
        elasticsearch_url=es_settings.elasticsearch_url,
        elasticsearch_username=es_settings.elasticsearch_username,
        elasticsearch_password=es_settings.elasticsearch_password,
    )


async def test_put_then_search_end_to_end(
    app: Any, client: httpx.AsyncClient, tenant: TenantKeys, prefix: str
) -> None:
    headers = bearer(tenant.secret)
    document = {
        "id": "123:fr",
        "url": "https://www.example.com/fr/billets/changer",
        "title": "Changer un billet",
        "body": "<p>Vous pouvez changer votre billet jusqu'à 24 heures avant le départ.</p>",
        "locale": "fr",
        "type": "page",
        "access": "public",
        "updated_at": "2026-11-20T15:04:05Z",
    }
    other = document | {
        "id": "124:fr",
        "url": "https://www.example.com/fr/bagages",
        "title": "Bagages",
        "body": "Chaque voyageur a droit à deux bagages enregistrés.",
    }
    english = document | {
        "id": "123:en",
        "locale": "en",
        "title": "Change a ticket",
        "body": "You can change your ticket up to 24 hours before departure.",
    }
    for item in (document, other, english):
        response = await client.put(f"/v1/documents/{item['id']}", json=item, headers=headers)
        assert response.status_code == 201
    site = SiteRef(tenant.tenant_id, "demo", f"{prefix}-demo", ("fr", "en"))
    await services_of(app).index.refresh(site)  # type: ignore[attr-defined]

    found = await client.post(
        "/v1/search", json={"query": "changer mon billet", "locale": "fr"}, headers=headers
    )
    hits = found.json()["hits"]
    assert hits[0]["id"] == "123:fr"
    assert hits[0]["url"] == "https://www.example.com/fr/billets/changer"
    assert "<p>" not in hits[0]["snippet"] and hits[0]["snippet"].startswith("Vous pouvez")
    assert "123:en" not in {h["id"] for h in hits}

    deleted = await client.delete("/v1/documents/123%3Afr", headers=headers)
    assert deleted.status_code == 204
    await services_of(app).index.refresh(site)  # type: ignore[attr-defined]
    again = await client.post(
        "/v1/search", json={"query": "changer mon billet", "locale": "fr"}, headers=headers
    )
    assert "123:fr" not in {h["id"] for h in again.json()["hits"]}
