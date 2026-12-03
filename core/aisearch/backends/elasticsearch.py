"""Elasticsearch :class:`~aisearch.interfaces.IndexBackend`.

FOUNDATION STAGE: only ``health`` is implemented, so ``/v1/health`` reports the real cluster.
Every other method raises ``NotImplementedError``; the ingestion and search work item fills
them in (mappings, replace-by-document-id, generations, BM25 and kNN queries). Keep the class
name and ``from_settings`` so the registry entry ``INDEX_BACKEND=elasticsearch`` keeps working.
"""

from __future__ import annotations

import time
from collections.abc import Sequence

import httpx

from aisearch.config import Settings
from aisearch.interfaces import IndexBackend, IndexSpec
from aisearch.models import (
    Chunk,
    DependencyStatus,
    GenerationState,
    Passage,
    RetrievalQuery,
    SiteRef,
    UpsertResult,
)

_TODO = "Not implemented yet: ingestion and search work item (see core/README.md)."


class ElasticsearchIndexBackend(IndexBackend):
    name = "elasticsearch"

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings) -> ElasticsearchIndexBackend:
        auth = None
        if settings.elasticsearch_username and settings.elasticsearch_password:
            auth = httpx.BasicAuth(
                settings.elasticsearch_username,
                settings.elasticsearch_password.get_secret_value(),
            )
        client = httpx.AsyncClient(
            base_url=settings.elasticsearch_url,
            auth=auth,
            timeout=httpx.Timeout(settings.health_timeout_seconds, connect=1.0),
        )
        return cls(client)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def health(self) -> DependencyStatus:
        started = time.perf_counter()
        try:
            response = await self._client.get("/_cluster/health")
            response.raise_for_status()
            cluster_status = response.json().get("status")
        except (httpx.HTTPError, ValueError):
            return DependencyStatus(status="down")
        # yellow is normal on a single node (replicas cannot be assigned); red is not.
        if cluster_status not in ("green", "yellow"):
            return DependencyStatus(status="down")
        return DependencyStatus(
            status="up", latency_ms=round((time.perf_counter() - started) * 1000)
        )

    async def ensure_index(self, site: SiteRef, spec: IndexSpec) -> None:
        raise NotImplementedError(_TODO)

    async def upsert_document(
        self,
        site: SiteRef,
        document_id: str,
        chunks: Sequence[Chunk],
        *,
        generation: str | None = None,
    ) -> UpsertResult:
        raise NotImplementedError(_TODO)

    async def delete_document(self, site: SiteRef, document_id: str) -> bool:
        raise NotImplementedError(_TODO)

    async def delete_documents(
        self, site: SiteRef, *, doc_type: str | None = None, locale: str | None = None
    ) -> int:
        raise NotImplementedError(_TODO)

    async def mark_generation(self, site: SiteRef, generation: str) -> GenerationState:
        raise NotImplementedError(_TODO)

    async def purge_stale(self, site: SiteRef, generation: str) -> int:
        raise NotImplementedError(_TODO)

    async def bm25_search(self, site: SiteRef, query: RetrievalQuery) -> list[Passage]:
        raise NotImplementedError(_TODO)

    async def knn_search(
        self, site: SiteRef, vector: Sequence[float], query: RetrievalQuery
    ) -> list[Passage]:
        raise NotImplementedError(_TODO)
