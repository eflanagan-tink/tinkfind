"""The Elasticsearch backend, and upsert to search, against the real local Elasticsearch.

Marked ``integration``: skipped cleanly when Elasticsearch is not reachable (start it with
``docker compose up -d``; credentials come from the repo-root ``.env``). Every test uses its own
throwaway index prefix (``zz-test-<random>``) and deletes its indexes afterwards.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from typer.testing import CliRunner, Result

from aisearch import registry
from aisearch.backends.elasticsearch import ElasticsearchIndexBackend, index_name
from aisearch.cli import app as cli_app
from aisearch.config import Settings
from aisearch.embedders.hashing import HashingEmbedder, embed_text
from aisearch.errors import IndexMismatchError, UnavailableError
from aisearch.ingestion.chunking import embedding_text
from aisearch.interfaces import GenerationClosedError, GenerationUnknownError, IndexSpec
from aisearch.models import Chunk, RetrievalQuery, SiteRef
from aisearch.reembed import ReindexError, reembed_site, switch_site
from aisearch.tenants.integrity import check_indexes
from tests.conftest import TenantKeys, bearer, raw_sql, services_of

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


# --- a model change: re-embed into a new index, then switch the alias ---


class AltEmbedder(HashingEmbedder):
    """Another "model" of the same shape: its own version and vectors (as bge-m3 is to hashing)."""

    name = "alt"
    model_version = "alt-test-v1"

    async def embed(
        self, texts: Sequence[str], *, kind: Literal["document", "query"] = "document"
    ) -> list[list[float]]:
        return await super().embed([f"alt {text}" for text in texts], kind=kind)


ALT = AltEmbedder()
ALT_SPEC = IndexSpec(ALT.dimensions, ALT.model_version)


async def seed(backend: ElasticsearchIndexBackend, site: SiteRef) -> str:
    """Three chunks in two documents, on the hashing model. Returns the live index name."""
    first = chunks(
        "1:fr",
        ["Vous pouvez changer votre billet", "Les bagages sont limités"],
        title="Billets",
        taxonomy={"topic": ["tickets"]},
    )
    await backend.upsert_document(site, "1:fr", first)
    await backend.upsert_document(site, "2:en", chunks("2:en", ["You can change your ticket"]))
    await backend.refresh(site)
    return index_name(site.index_alias, SPEC.embedding_model_version)


async def test_ensure_index_never_builds_a_second_index_for_a_site_that_has_one(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    """The documented limit: with the alias in place, another model is refused, not created."""
    live = index_name(site.index_alias, SPEC.embedding_model_version)
    backend._ensured.clear()
    with pytest.raises(IndexMismatchError):
        await backend.ensure_index(site, ALT_SPEC)
    assert await backend.alias_indexes(site) == [live]
    alt_index = index_name(site.index_alias, ALT.model_version)
    assert await backend.index_model_version(alt_index) is None


async def test_reembed_copies_every_chunk_with_new_vectors_and_leaves_the_live_index(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    live = await seed(backend, site)
    result = await reembed_site(backend, ALT, site, batch_size=2)  # 2 steps: exercises paging

    target = index_name(site.index_alias, ALT.model_version)
    assert (result.source_index, result.target_index, result.chunks) == (live, target, 3)
    assert await backend.alias_indexes(site) == [live]  # still the old one behind the alias
    assert await backend.chunk_count(target) == await backend.chunk_count(live) == 3
    assert await backend.index_model_version(target) == ALT.model_version
    # The search through the alias is untouched.
    assert set((await search_ids(backend, site, RetrievalQuery("billet", "fr", 5)))[0]) == {"1:fr"}

    # The copy: the nearest chunk to the alt vector of chunk 0 is chunk 0, with a cosine of 1.
    [vector] = await ALT.embed([embedding_text("Billets", "Vous pouvez changer votre billet")])
    response = await backend._client.post(
        f"/{target}/_search",
        json={"knn": {"field": "vector", "query_vector": vector, "k": 1, "num_candidates": 10}},
    )
    best = response.json()["hits"]["hits"][0]
    assert best["_id"] == "1:fr#0"
    assert best["_score"] == pytest.approx(1.0, abs=1e-3)
    assert best["_source"]["model_version"] == ALT.model_version
    assert best["_source"]["taxonomy"] == {"topic": ["tickets"]}
    # and the analysed copy for BM25 was rebuilt, not lost (the live source excludes it)
    keyword = await backend._client.post(
        f"/{target}/_search", json={"query": {"match": {"text_fr": "billet"}}}
    )
    assert [h["_id"] for h in keyword.json()["hits"]["hits"]] == ["1:fr#0"]


async def test_switching_moves_the_alias_atomically_and_can_go_back(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    live = await seed(backend, site)
    await reembed_site(backend, ALT, site)
    target = index_name(site.index_alias, ALT.model_version)

    switched = await switch_site(backend, site, ALT.model_version)
    assert (switched.previous_indexes, switched.index, switched.chunks) == ([live], target, 3)
    assert await backend.alias_indexes(site) == [target]
    # ensure_index now agrees with the new model and refuses the old one
    await backend.ensure_index(site, ALT_SPEC)
    with pytest.raises(IndexMismatchError):
        await backend.ensure_index(site, SPEC)
    # search through the alias, with vectors of the new model
    [vector] = await ALT.embed([embedding_text("Billets", "Vous pouvez changer votre billet")])
    query = RetrievalQuery("billet", "fr", 5)
    found = await backend.knn_search(site, vector, query)
    assert found[0].chunk_id == "1:fr#0"
    assert {p.document_id for p in await backend.bm25_search(site, query)} == {"1:fr"}

    back = await switch_site(backend, site, SPEC.embedding_model_version)
    assert (back.previous_indexes, back.index) == ([target], live)  # the old index was kept
    assert await backend.alias_indexes(site) == [live]


async def test_reembedding_twice_replaces_and_never_duplicates(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    await seed(backend, site)
    first = await reembed_site(backend, ALT, site)
    second = await reembed_site(backend, ALT, site)
    assert first.chunks == second.chunks == 3
    assert await backend.chunk_count(second.target_index) == 3


async def test_a_repeat_reembed_drops_what_the_live_index_lost(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    await seed(backend, site)
    first = await reembed_site(backend, ALT, site)
    assert await backend.delete_document(site, "2:en")
    second = await reembed_site(backend, ALT, site)
    assert second.chunks == 2
    assert await backend.chunk_count(first.target_index) == 2  # 2:en is not brought back


async def test_a_switch_is_refused_without_the_new_index_or_with_an_unfinished_copy(
    backend: ElasticsearchIndexBackend, site: SiteRef
) -> None:
    live = await seed(backend, site)
    with pytest.raises(ReindexError, match="no index"):
        await switch_site(backend, site, ALT.model_version)

    await reembed_site(backend, ALT, site)
    added = chunks("3:fr", ["Un document ajouté après la copie"])
    await backend.upsert_document(site, "3:fr", added)
    with pytest.raises(ReindexError, match="unfinished"):
        await switch_site(backend, site, ALT.model_version)
    assert await backend.alias_indexes(site) == [live]
    forced = await switch_site(backend, site, ALT.model_version, force=True)
    assert forced.index == index_name(site.index_alias, ALT.model_version)


async def test_reembed_refuses_the_model_already_live_and_a_site_without_an_index(
    backend: ElasticsearchIndexBackend, site: SiteRef, prefix: str
) -> None:
    with pytest.raises(ReindexError, match="already uses"):
        await reembed_site(backend, HashingEmbedder(), site)
    nobody = SiteRef("t", "nobody", f"{prefix}-nobody", ("fr",))
    with pytest.raises(ReindexError, match="no index"):
        await reembed_site(backend, ALT, nobody)


def index_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prefix: str, embedder: str
) -> Callable[..., Awaitable[Result]]:
    """The CLI on a throwaway tenant store and the test's index prefix."""
    environment = {
        "DATABASE_URL": f"sqlite:///{tmp_path}/tenants.db",
        "INDEX_PREFIX": prefix,
        "INDEX_BACKEND": "elasticsearch",
        "EMBEDDER": embedder,
        "LOG_LEVEL": "WARNING",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    runner = CliRunner()

    async def run(*args: str) -> Result:
        # The CLI runs its own event loop, so it runs in a thread, away from the test's.
        return await asyncio.to_thread(runner.invoke, cli_app, list(args))

    return run


async def test_the_cli_reembeds_and_switches(
    backend: ElasticsearchIndexBackend,
    site: SiteRef,
    prefix: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.EMBEDDERS["alt"] = lambda _settings: ALT
    run = index_cli(monkeypatch, tmp_path, prefix, "alt")

    created = await run("tenant", "create", "Backend", "--slug", "bk")
    assert created.exit_code == 0, created.output
    live = await seed(backend, site)
    target = index_name(site.index_alias, ALT.model_version)

    copied = await run("index", "reembed", "bk")
    assert copied.exit_code == 0, copied.output
    assert f"3 chunks of {live} embedded with {ALT.model_version} into {target}" in copied.output
    assert await backend.alias_indexes(site) == [live]

    switched = await run("index", "switch-alias", "bk")
    assert switched.exit_code == 0, switched.output
    assert f"now points at {target} (3 chunks)" in switched.output
    assert await backend.alias_indexes(site) == [target]

    again = await run("index", "reembed", "bk")
    assert again.exit_code == 1 and "already uses" in again.output
    unknown = await run("index", "reembed", "nosuch")
    assert unknown.exit_code == 1 and "No site" in unknown.output

    old = SPEC.embedding_model_version
    back = await run("index", "switch-alias", "bk", "--model-version", old)
    assert back.exit_code == 0, back.output
    assert await backend.alias_indexes(site) == [live]


# --- tenant check ---


async def index_findings(
    backend: ElasticsearchIndexBackend, sites: list[SiteRef], prefix: str, **options: bool
) -> list[tuple[str, str | None, str]]:
    found = await check_indexes(backend, sites, prefix, SPEC.embedding_model_version, **options)
    return [(f.code, f.site, f.detail) for f in found]


async def test_check_finds_nothing_wrong_with_a_healthy_site(
    backend: ElasticsearchIndexBackend, site: SiteRef, prefix: str
) -> None:
    await seed(backend, site)
    await backend.mark_generation(site, "g1")
    healthy = replace(site, allowed_domains=("www.example.com",))
    assert await index_findings(backend, [healthy], prefix, chunks=True) == []


async def test_check_reports_an_alias_on_several_indexes_and_owns_all_of_them(
    backend: ElasticsearchIndexBackend, site: SiteRef, prefix: str
) -> None:
    extra = f"{prefix}-restored"  # named for no site: only the alias makes it this one's
    await backend._client.post(f"/{extra}/_doc", json={"x": 1})
    await backend._client.post(
        "/_aliases", json={"actions": [{"add": {"index": extra, "alias": site.index_alias}}]}
    )
    # With the scan: an index that holds no chunks must not make it fail and hide the findings.
    found = await index_findings(backend, [site], prefix, chunks=True)
    assert [code for code, _, _ in found] == ["alias-multi", "alias-foreign", "index-model"]
    assert extra in found[1][2] and extra in found[2][2]


async def test_check_reports_orphan_indexes_by_exact_ownership(
    backend: ElasticsearchIndexBackend, prefix: str
) -> None:
    foo = SiteRef("t1", "foo", f"{prefix}-foo", ("fr",))
    foo_bar = SiteRef("t2", "foo-bar", f"{prefix}-foo-bar", ("fr",))
    for owner in (foo, foo_bar):
        await backend.ensure_index(owner, SPEC)
        await backend.mark_generation(owner, "g1")
    await backend.create_model_index(foo, ALT_SPEC)  # as kept for a rollback

    assert await index_findings(backend, [foo, foo_bar], prefix) == []
    # Without the site "foo-bar", "foo" does not claim its indexes by their common start.
    found = await index_findings(backend, [foo], prefix)
    assert [(code, detail.split()[0]) for code, _, detail in found] == [
        ("index-orphan", f"{foo_bar.index_alias}-generations"),
        ("index-orphan", index_name(foo_bar.index_alias, SPEC.embedding_model_version)),
    ]
    assert await index_findings(backend, [foo], prefix, orphans=False) == []


async def test_the_cli_checks_chunks_against_the_sites_current_settings(
    backend: ElasticsearchIndexBackend,
    site: SiteRef,
    prefix: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = index_cli(monkeypatch, tmp_path, prefix, "hashing")

    for slug in ("bk", "empty"):
        created = await run("tenant", "create", slug, "--slug", slug, "-d", "www.example.com")
        assert created.exit_code == 0, created.output
    await seed(backend, site)

    clean = await run("tenant", "check", "--chunks", "--json")
    assert clean.exit_code == 0, clean.output  # a site not ingested yet is only a warning
    assert [(f["code"], f["site"]) for f in json.loads(clean.stdout)] == [
        ("alias-missing", "empty")
    ]

    updated = await run("tenant", "update", "bk", "-d", "other.example.org", "-l", "en")
    assert updated.exit_code == 0, updated.output
    unasked = await run("tenant", "check", "bk", "--json")
    assert unasked.exit_code == 0, unasked.output  # chunks are read only if asked
    failed = await run("tenant", "check", "bk", "--chunks", "--json")
    assert failed.exit_code == 1, failed.output
    details = {f["code"]: f["detail"] for f in json.loads(failed.stdout)}
    assert details.keys() == {"chunk-host", "chunk-locale"}
    assert details["chunk-host"].startswith("3 chunk(s)")
    assert details["chunk-host"].endswith("e.g. in 1:fr, 2:en")
    assert details["chunk-locale"].startswith("2 chunk(s)")


async def test_check_fails_an_alias_on_the_index_of_another_site(
    backend: ElasticsearchIndexBackend,
    prefix: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = index_cli(monkeypatch, tmp_path, prefix, "hashing")
    sites, own = {}, {}
    # "foo-v1-x" is a slug whose index names begin as those of "foo" do.
    for slug in ("foo", "foo-bar", "foo-v1-x"):
        created = await run("tenant", "create", slug, "--slug", slug)
        assert created.exit_code == 0, created.output
        sites[slug] = SiteRef(slug, slug, f"{prefix}-{slug}", ("fr", "en"))
        await backend.ensure_index(sites[slug], SPEC)
        own[slug] = index_name(sites[slug].index_alias, SPEC.embedding_model_version)
    assert (await run("tenant", "check")).exit_code == 0

    await backend.switch_alias(sites["foo"], own["foo-bar"])

    for args in ((), ("foo",)):
        failed = await run("tenant", "check", *args, "--json")
        assert failed.exit_code == 1, failed.output
        assert [(f["code"], f["site"]) for f in json.loads(failed.stdout)] == [
            ("alias-foreign", "foo")
        ]
    neighbour = await run("tenant", "check", "foo-bar", "--json")
    assert (neighbour.exit_code, json.loads(neighbour.stdout)) == (0, [])

    await backend.switch_alias(sites["foo"], own["foo-v1-x"])
    found = await index_findings(backend, [sites["foo"]], prefix, orphans=False)
    assert [code for code, _, _ in found] == ["alias-foreign"]


async def test_check_reports_an_index_in_the_place_of_the_alias(
    backend: ElasticsearchIndexBackend, prefix: str
) -> None:
    site = SiteRef("tenant", "bk", f"{prefix}-bk", ("fr",))
    (await backend._client.put(f"/{site.index_alias}")).raise_for_status()
    # Neither "missing" nor an orphan: the site is served from it.
    found = await index_findings(backend, [site], prefix)
    assert [(code, slug) for code, slug, _ in found] == [("alias-is-index", "bk")]


async def test_one_unreadable_index_does_not_discard_the_report(
    backend: ElasticsearchIndexBackend,
    site: SiteRef,
    prefix: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = index_cli(monkeypatch, tmp_path, prefix, "hashing")
    for slug in ("bk", "other"):  # "other" registers a domain its chunks are not on
        created = await run("tenant", "create", slug, "--slug", slug, "-d", "www.example.net")
        assert created.exit_code == 0, created.output
    raw_sql(
        tmp_path / "tenants.db",
        "UPDATE tenants SET created_at = '0000-00-00' WHERE slug = 'bk'",
    )
    live = await seed(backend, site)
    other = SiteRef("t2", "other", f"{prefix}-other", ("fr", "en"))
    await backend.ensure_index(other, SPEC)
    await backend.upsert_document(other, "3:fr", chunks("3:fr", ["Un texte"]))
    (await backend._client.post(f"/{live}/_close")).raise_for_status()

    result = await run("tenant", "check", "--chunks", "--json")

    assert result.exit_code == 1, result.output
    findings = json.loads(result.stdout)
    assert [(f["code"], f["site"]) for f in findings] == [
        ("date-invalid", "bk"),
        ("index-unreadable", "bk"),
        ("chunk-host", "other"),
    ]
    assert live in findings[1]["detail"]


async def test_a_refused_index_listing_does_not_discard_the_report(
    backend: ElasticsearchIndexBackend, prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = backend._client.request

    async def no_listing(method: str, url: str, **options: Any) -> httpx.Response:
        if url.startswith("/_cat/"):
            return httpx.Response(403, json={})
        return await request(method, url, **options)

    monkeypatch.setattr(backend._client, "request", no_listing)
    site = SiteRef("tenant", "bk", f"{prefix}-bk", ("fr",))
    found = await index_findings(backend, [site], prefix)
    assert [(code, slug) for code, slug, _ in found] == [
        ("alias-missing", "bk"),
        ("index-unreadable", None),
    ]


@pytest.mark.parametrize("failure", ["gone", "refusing"])
async def test_check_stops_when_elasticsearch_fails_altogether_midway(
    backend: ElasticsearchIndexBackend,
    site: SiteRef,
    prefix: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    await seed(backend, site)
    request = backend._client.request
    failing = False

    async def until_the_scan(method: str, url: str, **options: Any) -> httpx.Response:
        nonlocal failing
        failing = failing or url.endswith("/_search")
        if not failing:
            return await request(method, url, **options)
        if failure == "gone":
            raise httpx.ConnectError("gone")
        return httpx.Response(401, json={})

    monkeypatch.setattr(backend._client, "request", until_the_scan)
    with pytest.raises(UnavailableError):
        await index_findings(backend, [site], prefix, chunks=True)
    assert failing  # it did get as far as the scan
