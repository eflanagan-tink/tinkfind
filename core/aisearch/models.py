"""Shared data models: the canonical document, search shapes and answer events.

Two kinds live here:

* Pydantic models that are also part of the public contract
  (``docs/api/openapi.yaml``): ``Document``, ``SearchFilters``, ``Hit`` and the
  SSE event payloads. Their validation mirrors the contract.
* Frozen dataclasses that only travel between internal components
  (``Chunk``, ``Passage``, ``RetrievalQuery``, ...). They are what the
  interfaces in ``aisearch.interfaces`` exchange.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, get_args
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
)

from aisearch.tenants.domains import host_allowed, origin_host

if TYPE_CHECKING:
    from aisearch.tenants.models import Tenant

# --- Scalars of the contract ---

Locale = Literal["fr", "en"]
SUPPORTED_LOCALES: tuple[str, ...] = get_args(Locale)  # the one list; everything else derives
DEFAULT_LOCALE: Locale = (
    "en"  # the analyzer and the no-answer text of a locale with none of its own
)
# Said in place of a summary when the model finds no answer in the pages (one text per locale).
NO_ANSWER_TEXT: dict[str, str] = {
    "fr": "Les pages du site ne contiennent pas de réponse à cette question. "
    "Consultez les résultats.",
    "en": "The pages of this site do not contain an answer to this question. See the results.",
}
DocumentId = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9._~-]{1,128}:[a-z]{2}$", max_length=131)
]
DocumentType = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,64}$")]
Generation = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,64}$")]

_VOCABULARY = re.compile(r"^[a-z0-9_-]{1,64}$")
MAX_METADATA_BYTES = 16 * 1024

DegradedReason = Literal[
    "llm_unavailable",
    "llm_timeout",
    "budget_exceeded",
    "output_rejected",
    "answers_disabled",
    "redaction_error",
]


# --- Canonical document (docs/api/document-schema.md) ---


class Document(BaseModel):
    """One translation of one piece of public content: the only shape a plugin sends."""

    model_config = ConfigDict(extra="forbid")

    id: DocumentId
    url: Annotated[str, StringConstraints(max_length=2048)]
    title: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    body: Annotated[str, StringConstraints(min_length=1, max_length=200_000)]
    locale: Locale
    type: DocumentType
    taxonomy: dict[str, list[str]] | None = None
    access: Literal["public"]
    updated_at: datetime
    metadata: dict[str, Any] | None = None

    @field_validator("url")
    @classmethod
    def _absolute_http_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("Must be an absolute http or https URL.")
        return value

    @field_validator("updated_at")
    @classmethod
    def _has_offset(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Must be an RFC 3339 timestamp with a UTC offset (Z or +hh:mm).")
        return value

    @field_validator("taxonomy")
    @classmethod
    def _taxonomy_limits(cls, value: dict[str, list[str]] | None) -> dict[str, list[str]] | None:
        if value is None:
            return value
        if len(value) > 20:
            raise ValueError("At most 20 vocabularies.")
        for vocabulary, terms in value.items():
            if not _VOCABULARY.match(vocabulary):
                raise ValueError(f"Vocabulary name {vocabulary!r} must match [a-z0-9_-]{{1,64}}.")
            if len(terms) > 50 or len(set(terms)) != len(terms):
                raise ValueError(f"{vocabulary}: at most 50 unique terms.")
            if any(not 1 <= len(term) <= 200 for term in terms):
                raise ValueError(f"{vocabulary}: each term must be 1 to 200 characters.")
        return value

    @field_validator("metadata")
    @classmethod
    def _metadata_size(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and len(json.dumps(value).encode()) > MAX_METADATA_BYTES:
            raise ValueError("At most 16 KiB serialized.")
        return value

    @field_validator("locale")
    @classmethod
    def _locale_is_the_id_suffix(cls, value: str, info: ValidationInfo) -> str:
        document_id = info.data.get("id")  # absent when id itself was invalid
        if isinstance(document_id, str) and document_id.rsplit(":", 1)[-1] != value:
            raise ValueError("Must equal the suffix of id.")
        return value


# --- Search ---


class SearchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Annotated[list[DocumentType], Field(min_length=1, max_length=20)] | None = None
    taxonomy: dict[str, list[str]] | None = None

    @field_validator("type")
    @classmethod
    def _unique_types(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("Values must be unique.")
        return value

    @field_validator("taxonomy")
    @classmethod
    def _taxonomy_filter_limits(
        cls, value: dict[str, list[str]] | None
    ) -> dict[str, list[str]] | None:
        if value is None:
            return value
        if not 1 <= len(value) <= 10:
            raise ValueError("Between 1 and 10 vocabularies.")
        for vocabulary, terms in value.items():
            if not _VOCABULARY.match(vocabulary):
                raise ValueError(f"Vocabulary name {vocabulary!r} must match [a-z0-9_-]{{1,64}}.")
            if not 1 <= len(terms) <= 20 or any(not 1 <= len(t) <= 200 for t in terms):
                raise ValueError(f"{vocabulary}: 1 to 20 terms of 1 to 200 characters.")
        return value


class Hit(BaseModel):
    """One search result: one hit per document, the best chunk supplies the snippet."""

    id: DocumentId
    url: str
    title: str
    snippet: str
    score: Annotated[float, Field(ge=0, le=1)]
    type: DocumentType
    locale: Locale


# --- Answer stream events (SSE payloads in openapi.yaml) ---


class AnswerResultsEvent(BaseModel):
    sse_event: ClassVar[str] = "results"
    degraded: bool
    hits: list[Hit]


class AnswerGroupEvent(BaseModel):
    sse_event: ClassVar[str] = "group"
    position: Annotated[int, Field(ge=1)]
    title: str
    hit_ids: list[DocumentId]


class AnswerSummaryDeltaEvent(BaseModel):
    sse_event: ClassVar[str] = "summary.delta"
    text: str


class AnswerCitationEvent(BaseModel):
    sse_event: ClassVar[str] = "citation"
    marker: Annotated[int, Field(ge=1)]
    id: DocumentId
    url: str
    title: str


class AnswerDoneEvent(BaseModel):
    sse_event: ClassVar[str] = "done"
    degraded: bool
    reason: DegradedReason | None = None


class AnswerUsageEvent(BaseModel):
    """Internal only, never sent to clients: token accounting for cost and budgets.

    ``tokens_in`` is every prompt token (uncached, cache reads and cache writes together) and
    ``tokens_out`` every generated token, thinking included. ``cache_read_tokens`` and
    ``cache_write_tokens`` are the parts of ``tokens_in`` billed at the cache rates.
    """

    sse_event: ClassVar[str | None] = None
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class AnswerDeclinedEvent(BaseModel):
    """Internal only: the retrieved passages do not support an answer. The core then sends a
    fixed, localised "no answer" sentence as the summary (no citations, not degraded)."""

    sse_event: ClassVar[str | None] = None


# What an LLMProvider yields. The core adds `results` and `done` itself and drops
# anything that does not validate (citations or links outside the site's index).
AnswerEvent = (
    AnswerGroupEvent
    | AnswerSummaryDeltaEvent
    | AnswerCitationEvent
    | AnswerUsageEvent
    | AnswerDeclinedEvent
)


class DependencyStatus(BaseModel):
    status: Literal["up", "down"]
    latency_ms: Annotated[int, Field(ge=0)] | None = None


# --- Internal data exchanged through the interfaces ---


@dataclass(frozen=True, slots=True)
class SiteRef:
    """The tenant an interface call acts for. ``index_alias`` is the only index name to use."""

    tenant_id: str
    slug: str
    index_alias: str
    locales: tuple[str, ...] = ()
    # Registered domains (exact hosts, ``*.example.com`` for subdomains only). Empty = no
    # restriction on document URLs.
    allowed_domains: tuple[str, ...] = ()

    @classmethod
    def from_tenant(cls, tenant: Tenant, index_prefix: str) -> SiteRef:
        """The site of a stored tenant, addressed by its alias ``{index_prefix}-{slug}``."""
        return cls(
            tenant.id,
            tenant.slug,
            f"{index_prefix}-{tenant.slug}",
            tuple(tenant.locales),
            tuple(tenant.allowed_domains),
        )

    def accepts_locale(self, locale: str) -> bool:
        """Whether the site takes content in ``locale`` (a site without locales takes any)."""
        return not self.locales or locale in self.locales

    def accepts_url(self, url: str | None) -> bool:
        """Whether the site takes content at ``url``: its host is a registered domain (a site
        without domains takes any, and the URL is not even parsed)."""
        return not self.allowed_domains or host_allowed(origin_host(url), self.allowed_domains)


@dataclass(frozen=True, slots=True)
class Chunk:
    """A slice of a document: the unit stored in the index (one index document per chunk).

    Document-level fields are denormalised onto every chunk so that one query can
    filter and display without a join.
    """

    document_id: str
    ordinal: int
    text: str
    vector: list[float]
    embedding_model_version: str
    url: str
    title: str
    locale: str
    type: str
    updated_at: datetime
    taxonomy: dict[str, list[str]] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"{self.document_id}#{self.ordinal}"


PassageSource = Literal["bm25", "knn", "fused", "reranked"]


@dataclass(frozen=True, slots=True)
class Passage:
    """A chunk returned by retrieval, with its score. ``score`` is only comparable within
    one ``source`` (BM25 and cosine scores are not on the same scale)."""

    chunk_id: str
    document_id: str
    ordinal: int
    text: str
    url: str
    title: str
    locale: str
    type: str
    score: float
    source: PassageSource


@dataclass(frozen=True, slots=True)
class RetrievalQuery:
    """What an index backend needs to run one candidate query (BM25 or kNN)."""

    text: str
    locale: str
    limit: int  # number of candidate chunks wanted, not the final page size
    types: tuple[str, ...] = ()
    taxonomy: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class UpsertResult:
    created: bool  # False when it replaced an existing document
    chunks: int


@dataclass(frozen=True, slots=True)
class GenerationState:
    """Progress of one full reindex. Persisted by the backend, shared by all API nodes."""

    generation: str
    started_at: datetime  # when the first batch of this generation was received
    completed: bool = False
    deleted: int | None = None  # documents purged by the completion, once completed


@dataclass(frozen=True, slots=True)
class AnswerInput:
    """What an LLMProvider is given: the (already redacted) query and the retrieved passages.
    ``model`` is the site's model override, ``None`` for the provider's default."""

    query: str
    locale: str
    passages: tuple[Passage, ...]
    model: str | None = None
