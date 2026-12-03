"""A small in-memory :class:`IndexBackend` for tests that exercise the API and the retrieval
service without Elasticsearch. Keyword search is term overlap, kNN is cosine similarity, and the
generation rules follow the interface docstring. The real backend is tested against a real
Elasticsearch in ``test_elasticsearch_integration.py``."""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aisearch.interfaces import (
    GenerationClosedError,
    GenerationUnknownError,
    IndexBackend,
    IndexSpec,
)
from aisearch.models import (
    Chunk,
    GenerationState,
    Passage,
    RetrievalQuery,
    SiteRef,
    UpsertResult,
)
from aisearch.text import content_tokens


@dataclass
class _Stored:
    chunk: Chunk
    generation: str | None
    written_at: datetime


class MemoryIndex(IndexBackend):
    name = "memory"

    def __init__(self) -> None:
        self.sites: dict[str, dict[str, _Stored]] = {}
        self.generations: dict[tuple[str, str], GenerationState] = {}
        self._ticks = itertools.count()
        self.specs: list[IndexSpec] = []

    def _now(self) -> datetime:
        # A strictly increasing clock: two writes never share a timestamp.
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=next(self._ticks))

    def documents(self, site: SiteRef) -> set[str]:
        return {s.chunk.document_id for s in self.sites.get(site.index_alias, {}).values()}

    async def ensure_index(self, site: SiteRef, spec: IndexSpec) -> None:
        self.specs.append(spec)
        self.sites.setdefault(site.index_alias, {})

    async def upsert_document(
        self,
        site: SiteRef,
        document_id: str,
        chunks: Sequence[Chunk],
        *,
        generation: str | None = None,
    ) -> UpsertResult:
        store = self.sites.setdefault(site.index_alias, {})
        existing = [k for k, s in store.items() if s.chunk.document_id == document_id]
        for key in existing:
            del store[key]
        now = self._now()
        for chunk in chunks:
            store[chunk.id] = _Stored(chunk, generation, now)
        return UpsertResult(created=not existing, chunks=len(chunks))

    async def delete_document(self, site: SiteRef, document_id: str) -> bool:
        store = self.sites.get(site.index_alias, {})
        doomed = [k for k, s in store.items() if s.chunk.document_id == document_id]
        for key in doomed:
            del store[key]
        return bool(doomed)

    async def delete_documents(
        self, site: SiteRef, *, doc_type: str | None = None, locale: str | None = None
    ) -> int:
        store = self.sites.get(site.index_alias, {})
        doomed = {
            k: s.chunk.document_id
            for k, s in store.items()
            if (doc_type is None or s.chunk.type == doc_type)
            and (locale is None or s.chunk.locale == locale)
        }
        for key in doomed:
            del store[key]
        return len(set(doomed.values()))

    async def mark_generation(self, site: SiteRef, generation: str) -> GenerationState:
        key = (site.index_alias, generation)
        state = self.generations.get(key)
        if state is None:
            state = self.generations[key] = GenerationState(generation, self._now())
        if state.completed:
            raise GenerationClosedError(generation)
        return state

    async def purge_stale(self, site: SiteRef, generation: str) -> int:
        key = (site.index_alias, generation)
        state = self.generations.get(key)
        if state is None:
            raise GenerationUnknownError(generation)
        if state.completed:
            return state.deleted or 0
        store = self.sites.get(site.index_alias, {})
        stale = {
            k: s.chunk.document_id
            for k, s in store.items()
            if s.generation != generation and s.written_at < state.started_at
        }
        for chunk_id in stale:
            del store[chunk_id]
        deleted = len(set(stale.values()))
        self.generations[key] = GenerationState(generation, state.started_at, True, deleted)
        return deleted

    def _candidates(self, site: SiteRef, query: RetrievalQuery) -> list[Chunk]:
        return [
            s.chunk
            for s in self.sites.get(site.index_alias, {}).values()
            if s.chunk.locale == query.locale
            and (not query.types or s.chunk.type in query.types)
            and all(
                set(terms) & set(s.chunk.taxonomy.get(vocabulary, []))
                for vocabulary, terms in query.taxonomy.items()
            )
        ]

    @staticmethod
    def _passage(chunk: Chunk, score: float, source: str) -> Passage:
        return Passage(
            chunk.id,
            chunk.document_id,
            chunk.ordinal,
            chunk.text,
            chunk.url,
            chunk.title,
            chunk.locale,
            chunk.type,
            score,
            source,  # type: ignore[arg-type]
        )

    async def bm25_search(self, site: SiteRef, query: RetrievalQuery) -> list[Passage]:
        wanted = set(content_tokens(query.text))
        scored = []
        for chunk in self._candidates(site, query):
            overlap = len(wanted & set(content_tokens(f"{chunk.title} {chunk.text}")))
            if overlap:
                scored.append((overlap, chunk))
        scored.sort(key=lambda item: (-item[0], item[1].id))
        return [self._passage(c, float(s), "bm25") for s, c in scored[: query.limit]]

    async def knn_search(
        self, site: SiteRef, vector: Sequence[float], query: RetrievalQuery
    ) -> list[Passage]:
        scored = [
            (sum(a * b for a, b in zip(vector, chunk.vector, strict=True)), chunk)
            for chunk in self._candidates(site, query)
        ]
        scored.sort(key=lambda item: (-item[0], item[1].id))
        return [
            self._passage(c, (1 + s) / 2, "knn")
            for s, c in scored[: query.limit]
            if not math.isnan(s)
        ]
