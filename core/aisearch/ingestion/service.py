"""The write path: validate, clean, chunk, embed, upsert (and delete, and reindex generations).

Handlers in ``aisearch.api.v1.documents`` stay thin and call :class:`IngestionService`.

Limits of ``docs/api/openapi.yaml`` and where they are enforced:

* at most 500 documents per ``documents:bulk`` batch, ``body`` at most 200 000 characters, a
  well-formed ``Document``: by the request models (``BulkRequest``, ``Document``);
* request body at most 16 MiB: ``BodyLimitMiddleware`` (``Content-Length``, and the bytes
  actually read when the client sends none);
* the cleaned body must not be empty, the locale must be one the site serves, the URL host must
  be one of the site's registered domains (when it has any), ids must be unique within a batch:
  here, per document. A bulk batch reports such failures in ``rejected``
  and writes the rest; ``PUT`` answers 422.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from aisearch.api.schemas import (
    BulkResult,
    DeleteResult,
    Problem,
    ReindexResult,
    RejectedDocument,
)
from aisearch.errors import (
    GenerationCompletedError,
    NotFoundError,
    UnavailableError,
    ValidationProblem,
)
from aisearch.ingestion.chunking import embedding_text, split_chunks
from aisearch.ingestion.clean import clean_body, clean_title
from aisearch.interfaces import GenerationClosedError, GenerationUnknownError, IndexSpec
from aisearch.logconfig import get_logger
from aisearch.models import Chunk, Document, SiteRef, UpsertResult
from aisearch.services import Services
from aisearch.tenants.domains import host_allowed, origin_host

log = get_logger(__name__)

WRITE_CONCURRENCY = 8


class DocumentRejected(ValidationProblem):
    """One document cannot be indexed (422 for a ``PUT``, an entry of ``rejected`` in a batch)."""


@dataclass(frozen=True, slots=True)
class _Prepared:
    document: Document
    title: str
    texts: list[str]  # chunk texts, without the title


def _pointer(location: Sequence[Any], prefix: str) -> str:
    parts = (str(p).replace("~", "~0").replace("/", "~1") for p in location)
    return prefix + "".join(f"/{p}" for p in parts)


def prepare(document: Document, site: SiteRef, *, prefix: str = "") -> _Prepared:
    """Clean and chunk one valid document. ``prefix`` is the JSON pointer of the document
    inside the request body. Raises :class:`DocumentRejected`."""
    if site.locales and document.locale not in site.locales:
        raise DocumentRejected(
            [
                {
                    "pointer": f"{prefix}/locale",
                    "detail": f"This site accepts: {', '.join(site.locales)}.",
                }
            ]
        )
    if site.allowed_domains:
        host = origin_host(document.url)
        if not host_allowed(host, site.allowed_domains):
            detail = (
                "The host is not one of the site's registered domains."
                if host
                else "The URL has no usable host (check the host and port)."
            )
            raise DocumentRejected([{"pointer": f"{prefix}/url", "detail": detail}])
    title = clean_title(document.title)
    if not title:
        raise DocumentRejected(
            [{"pointer": f"{prefix}/title", "detail": "The title is empty after cleaning."}]
        )
    body = clean_body(document.body)
    texts = split_chunks(body)
    if not texts:
        raise DocumentRejected(
            [{"pointer": f"{prefix}/body", "detail": "The body is empty after cleaning."}]
        )
    return _Prepared(document, title, texts)


class IngestionService:
    def __init__(self, services: Services) -> None:
        self._services = services

    # --- single document ---

    async def upsert_document(self, site: SiteRef, document: Document) -> UpsertResult:
        """Replace all chunks of ``document.id``. Synchronous: when this returns the content is
        durable (searchable after Elasticsearch's refresh)."""
        prepared = prepare(document, site)
        await self._ensure_index(site)
        chunks = (await self._chunks([prepared]))[0]
        return await self._services.index.upsert_document(site, document.id, chunks)

    async def delete_document(self, site: SiteRef, document_id: str) -> bool:
        return await self._services.index.delete_document(site, document_id)

    async def delete_documents(
        self, site: SiteRef, *, doc_type: str | None, locale: str | None
    ) -> DeleteResult:
        deleted = await self._services.index.delete_documents(
            site, doc_type=doc_type, locale=locale
        )
        log.info("documents_deleted", tenant_id=site.tenant_id, deleted=deleted)
        return DeleteResult(deleted=deleted)

    # --- full reindex ---

    async def bulk_upsert(
        self, site: SiteRef, generation: str, raw_documents: Sequence[dict[str, Any]]
    ) -> BulkResult:
        """Upsert a batch of one reindex generation. A document that fails validation is reported
        in ``rejected`` and does not stop the others."""
        index = self._services.index
        await self._ensure_index(site)
        try:
            await index.mark_generation(site, generation)
        except GenerationClosedError as exc:
            raise GenerationCompletedError(
                f"Generation {generation} is complete and accepts no more batches."
            ) from exc

        rejected: list[RejectedDocument] = []
        ready: list[_Prepared] = []
        seen: set[str] = set()
        for position, raw in enumerate(raw_documents):
            prefix = f"/documents/{position}"
            raw_id = raw.get("id")
            document_id = raw_id[:200] if isinstance(raw_id, str) else None
            try:
                document = Document.model_validate(raw)
                if document.id in seen:
                    raise DocumentRejected(
                        [
                            {
                                "pointer": f"{prefix}/id",
                                "detail": "Duplicate id in this batch; only the first is written.",
                            }
                        ]
                    )
                ready.append(prepare(document, site, prefix=prefix))
                seen.add(document.id)  # only a document that will be written claims its id
            except ValidationError as exc:
                problem = ValidationProblem(
                    [
                        {
                            "pointer": _pointer(error["loc"], prefix),
                            "detail": str(error["msg"]).removeprefix("Value error, "),
                        }
                        for error in exc.errors()
                    ]
                )
                rejected.append(
                    RejectedDocument(
                        index=position, id=document_id, problem=Problem.from_error(problem)
                    )
                )
            except DocumentRejected as exc:
                rejected.append(
                    RejectedDocument(
                        index=position, id=document_id, problem=Problem.from_error(exc)
                    )
                )

        if ready:
            all_chunks = await self._chunks(ready)
            semaphore = asyncio.Semaphore(WRITE_CONCURRENCY)

            async def write(prepared: _Prepared, chunks: list[Chunk]) -> None:
                async with semaphore:
                    await index.upsert_document(
                        site, prepared.document.id, chunks, generation=generation
                    )

            await _all_or_cancel(write(p, c) for p, c in zip(ready, all_chunks, strict=True))
        log.info(
            "bulk_processed",
            tenant_id=site.tenant_id,
            generation=generation,
            accepted=len(ready),
            rejected=len(rejected),
        )
        return BulkResult(generation=generation, accepted=len(ready), rejected=rejected)

    async def complete_reindex(self, site: SiteRef, generation: str) -> ReindexResult:
        try:
            deleted = await self._services.index.purge_stale(site, generation)
        except GenerationUnknownError as exc:
            raise NotFoundError(
                f"No batch was received for generation {generation}; nothing was deleted."
            ) from exc
        log.info(
            "reindex_completed", tenant_id=site.tenant_id, generation=generation, deleted=deleted
        )
        return ReindexResult(generation=generation, deleted=deleted)

    # --- internals ---

    async def _ensure_index(self, site: SiteRef) -> None:
        embedder = self._services.embedder
        await self._services.index.ensure_index(
            site, IndexSpec(embedder.dimensions, embedder.model_version)
        )

    async def _chunks(self, prepared: Sequence[_Prepared]) -> list[list[Chunk]]:
        """Embed every chunk of every document in one call, then slice per document."""
        embedder = self._services.embedder
        texts = [embedding_text(p.title, text) for p in prepared for text in p.texts]
        try:
            vectors = await embedder.embed(texts, kind="document")
        except Exception as exc:
            log.error("embedding_failed", error_type=type(exc).__name__)
            raise UnavailableError("The embedding service failed; retry the request.") from exc
        result: list[list[Chunk]] = []
        offset = 0
        for item in prepared:
            document = item.document
            chunks = [
                Chunk(
                    document_id=document.id,
                    ordinal=ordinal,
                    text=text,
                    vector=vectors[offset + ordinal],
                    embedding_model_version=embedder.model_version,
                    url=document.url,
                    title=item.title,
                    locale=document.locale,
                    type=document.type,
                    updated_at=document.updated_at,
                    taxonomy=document.taxonomy or {},
                    metadata=document.metadata or {},
                )
                for ordinal, text in enumerate(item.texts)
            ]
            offset += len(item.texts)
            result.append(chunks)
        return result


async def _all_or_cancel(coroutines: Any) -> None:
    """Run the coroutines concurrently; on the first failure cancel the rest and re-raise."""
    tasks: list[asyncio.Task[None]] = [asyncio.ensure_future(c) for c in coroutines]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


__all__ = ["DocumentRejected", "IngestionService", "prepare"]
