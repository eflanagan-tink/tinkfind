"""Write path: documents and reindex. Secret site key only.

Authentication, scope and rate limits come from the principal dependencies; the handlers are
thin and delegate to :class:`aisearch.ingestion.IngestionService`.
"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Path, Query, Response

from aisearch.api.deps import BulkPrincipal, SecretPrincipal, ServicesDep
from aisearch.api.schemas import (
    BulkRequest,
    BulkResult,
    DeleteResult,
    DocumentReceipt,
    Problem,
    ReindexResult,
)
from aisearch.errors import ValidationProblem
from aisearch.ingestion import IngestionService
from aisearch.models import Document, DocumentType, Locale

router = APIRouter(tags=["Documents"])

# Document ids carry a ":" that clients should send as %3A; both forms reach us decoded.
DocumentIdPath = Annotated[
    str,
    Path(pattern=r"^[A-Za-z0-9._~-]{1,128}:[a-z]{2}$", max_length=131, examples=["123:fr"]),
]
GenerationPath = Annotated[str, Path(pattern=r"^[A-Za-z0-9._-]{1,64}$")]

_errors = {code: {"model": Problem} for code in (400, 401, 403, 413, 422, 429, 503)}

# The routes whose body may be as large as ``max_body_bytes`` (BodyLimitMiddleware): the ones that
# carry documents. Every other route takes ``max_small_body_bytes`` at most. A test checks that
# these are real routes.
LARGE_BODY_ROUTES = (("PUT", "/v1/documents/{id}"), ("POST", "/v1/documents:bulk"))


@router.put(
    "/documents/{id}",
    operation_id="upsertDocument",
    response_model=DocumentReceipt,
    responses={
        201: {"model": DocumentReceipt, "description": "The document was created."},
        **_errors,
    },
    summary="Add or update one document",
)
async def upsert_document(
    id: DocumentIdPath,
    document: Document,
    principal: SecretPrincipal,
    services: ServicesDep,
    response: Response,
) -> DocumentReceipt:
    if document.id != id:
        raise ValidationProblem(
            [{"pointer": "/id", "detail": "Must equal the id in the path."}],
        )
    result = await IngestionService(services).upsert_document(principal.site, document)
    if result.created:
        response.status_code = 201
        response.headers["Location"] = f"/v1/documents/{quote(document.id, safe='')}"
    return DocumentReceipt(id=document.id, chunks=result.chunks)


@router.delete(
    "/documents/{id}",
    operation_id="deleteDocument",
    status_code=204,
    responses=_errors,
    summary="Remove one document",
)
async def delete_document(
    id: DocumentIdPath, principal: SecretPrincipal, services: ServicesDep
) -> None:
    await IngestionService(services).delete_document(principal.site, id)


@router.delete(
    "/documents",
    operation_id="deleteDocuments",
    response_model=DeleteResult,
    responses=_errors,
    summary="Remove all of the site's documents, optionally by type or locale",
)
async def delete_documents(
    principal: SecretPrincipal,
    services: ServicesDep,
    type: Annotated[DocumentType | None, Query()] = None,
    locale: Annotated[Locale | None, Query()] = None,
) -> DeleteResult:
    return await IngestionService(services).delete_documents(
        principal.site, doc_type=type, locale=locale
    )


@router.post(
    "/documents:bulk",
    operation_id="bulkUpsertDocuments",
    response_model=BulkResult,
    responses={409: {"model": Problem}, **_errors},
    summary="Batch upsert for a full reindex",
    tags=["Reindex"],
)
async def bulk_upsert_documents(
    body: BulkRequest, principal: BulkPrincipal, services: ServicesDep
) -> BulkResult:
    return await IngestionService(services).bulk_upsert(
        principal.site, body.generation, body.documents
    )


@router.post(
    "/reindex/{generation}:complete",
    operation_id="completeReindex",
    response_model=ReindexResult,
    responses={404: {"model": Problem}, **_errors},
    summary="End a full reindex",
    tags=["Reindex"],
)
async def complete_reindex(
    generation: GenerationPath, principal: SecretPrincipal, services: ServicesDep
) -> ReindexResult:
    return await IngestionService(services).complete_reindex(principal.site, generation)
