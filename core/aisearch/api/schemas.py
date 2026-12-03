"""Request and response bodies of the v1 endpoints (``docs/api/openapi.yaml``).

``docs/api/openapi.yaml`` stays the source of truth. The OpenAPI generated from these models
is an approximation of it (for example error responses are listed as ``application/json``);
``tests/test_contract.py`` checks that the same operations exist.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from aisearch.errors import PROBLEM_URN_PREFIX, AppError
from aisearch.models import (
    DependencyStatus,
    DocumentId,
    Generation,
    Hit,
    Locale,
    SearchFilters,
)

# --- Problem Details (RFC 9457) ---


class ProblemField(BaseModel):
    pointer: str
    detail: str


class Problem(BaseModel):
    """``application/problem+json``. Same shape on every endpoint and in the SSE ``error`` event."""

    model_config = ConfigDict(extra="allow")

    type: str
    title: str
    status: Annotated[int, Field(ge=400, le=599)]
    detail: str | None = None
    instance: str | None = None
    request_id: str | None = None
    errors: list[ProblemField] | None = None

    @classmethod
    def of(
        cls,
        slug: str,
        title: str,
        status: int,
        *,
        detail: str | None = None,
        instance: str | None = None,
        request_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Problem:
        """The one constructor: ``slug`` becomes the type ``urn:tink:ai-search:problem:<slug>``;
        ``extra`` members (``errors``) are carried as they are."""
        return cls(
            type=f"{PROBLEM_URN_PREFIX}{slug}",
            title=title,
            status=status,
            detail=detail or None,
            instance=instance,
            request_id=request_id,
            **(extra or {}),
        )

    @classmethod
    def from_error(
        cls, exc: AppError, *, instance: str | None = None, request_id: str | None = None
    ) -> Problem:
        """The problem that reports ``exc``."""
        return cls.of(
            exc.slug,
            exc.title,
            exc.status,
            detail=exc.detail,
            instance=instance,
            request_id=request_id,
            extra=exc.extra,
        )


# --- Documents ---


class DocumentReceipt(BaseModel):
    id: DocumentId
    chunks: Annotated[int, Field(ge=1)]


class DeleteResult(BaseModel):
    deleted: Annotated[int, Field(ge=0)]


class BulkRequest(BaseModel):
    """A batch of one full reindex. ``documents`` are kept as raw objects on purpose: the
    contract validates each document on its own and reports failures in ``rejected`` instead of
    refusing the whole batch. The ingestion service runs ``Document.model_validate`` per item
    and also rejects duplicate ids within the batch."""

    model_config = ConfigDict(extra="forbid")

    generation: Generation
    documents: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=500)]


class RejectedDocument(BaseModel):
    index: Annotated[int, Field(ge=0)]
    id: str | None = None
    problem: Problem


class BulkResult(BaseModel):
    generation: Generation
    accepted: Annotated[int, Field(ge=0)]
    rejected: list[RejectedDocument]


class ReindexResult(BaseModel):
    generation: Generation
    deleted: Annotated[int, Field(ge=0)]


# --- Search and answer ---


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    locale: Locale
    filters: SearchFilters | None = None
    limit: Annotated[int, Field(ge=1, le=50)] = 10
    cursor: Annotated[str, StringConstraints(max_length=1024)] | None = None


class AnswerRequest(SearchRequest):
    """Same request as search, with two differences (openapi.yaml, ``answer``): ``limit`` is the
    number of hits given to the LLM and is at most 20, and ``cursor`` is not supported."""

    @field_validator("limit")
    @classmethod
    def _answer_limit(cls, value: int) -> int:
        if value > 20:
            raise ValueError("At most 20 for /v1/answer.")
        return value

    @field_validator("cursor")
    @classmethod
    def _no_cursor(cls, value: str | None) -> str | None:
        if value is not None:
            raise ValueError("Not supported by /v1/answer.")
        return value


class SearchResponse(BaseModel):
    hits: list[Hit]
    next_cursor: str | None = None


# --- Health ---


class HealthDependencies(BaseModel):
    index: DependencyStatus
    llm: DependencyStatus


class Health(BaseModel):
    status: Literal["ok", "degraded", "down"]
    version: str
    dependencies: HealthDependencies
