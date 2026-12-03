"""Write path: documents and reindex. Secret site key only.

FOUNDATION STAGE: authentication, rate limiting and request validation are live; every handler
then answers 501. The ingestion work item replaces the ``raise`` with a call into an ingestion
service (keep the handlers thin) and returns the declared response model.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, Query

from aisearch.api.deps import BulkPrincipal, SecretPrincipal
from aisearch.api.schemas import (
    BulkRequest,
    BulkResult,
    DeleteResult,
    DocumentReceipt,
    Problem,
    ReindexResult,
)
from aisearch.errors import NotImplementedYetError
from aisearch.models import Document, DocumentType, Locale

router = APIRouter(tags=["Documents"])

# Document ids carry a ":" that clients should send as %3A; both forms reach us decoded.
DocumentIdPath = Annotated[
    str,
    Path(pattern=r"^[A-Za-z0-9._~-]{1,128}:[a-z]{2}$", max_length=131, examples=["123:fr"]),
]
GenerationPath = Annotated[str, Path(pattern=r"^[A-Za-z0-9._-]{1,64}$")]

_errors = {code: {"model": Problem} for code in (400, 401, 403, 413, 422, 429, 503)}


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
    id: DocumentIdPath, document: Document, principal: SecretPrincipal
) -> DocumentReceipt:
    raise NotImplementedYetError("upsertDocument")


@router.delete(
    "/documents/{id}",
    operation_id="deleteDocument",
    status_code=204,
    responses=_errors,
    summary="Remove one document",
)
async def delete_document(id: DocumentIdPath, principal: SecretPrincipal) -> None:
    raise NotImplementedYetError("deleteDocument")


@router.delete(
    "/documents",
    operation_id="deleteDocuments",
    response_model=DeleteResult,
    responses=_errors,
    summary="Remove all of the site's documents, optionally by type or locale",
)
async def delete_documents(
    principal: SecretPrincipal,
    type: Annotated[DocumentType | None, Query()] = None,
    locale: Annotated[Locale | None, Query()] = None,
) -> DeleteResult:
    raise NotImplementedYetError("deleteDocuments")


@router.post(
    "/documents:bulk",
    operation_id="bulkUpsertDocuments",
    response_model=BulkResult,
    responses={409: {"model": Problem}, **_errors},
    summary="Batch upsert for a full reindex",
    tags=["Reindex"],
)
async def bulk_upsert_documents(body: BulkRequest, principal: BulkPrincipal) -> BulkResult:
    raise NotImplementedYetError("bulkUpsertDocuments")


@router.post(
    "/reindex/{generation}:complete",
    operation_id="completeReindex",
    response_model=ReindexResult,
    responses={404: {"model": Problem}, **_errors},
    summary="End a full reindex",
    tags=["Reindex"],
)
async def complete_reindex(generation: GenerationPath, principal: SecretPrincipal) -> ReindexResult:
    raise NotImplementedYetError("completeReindex")
