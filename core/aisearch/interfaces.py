"""Typed abstract interfaces of the core (the plan's "pluggable interfaces").

The app only ever talks to these. Implementations are selected by name from
configuration in :mod:`aisearch.registry`, so adding one never touches the app.

Conventions every implementation follows:

* Methods are ``async``. CPU-bound work (embedding, reranking) must not block the
  event loop: run it in a thread or process, or call a model server.
* A class is built from settings with ``from_settings(settings)`` (a classmethod)
  and releases resources in ``aclose()``.
* Tenancy is explicit: every index call receives a :class:`~aisearch.models.SiteRef`
  and must address only ``site.index_alias``. Never cross sites.
* Never log API keys, document bodies or query text at INFO (queries are personal
  data risks, see ``docs/governance.md`` section 6). Log ids and counts.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from aisearch.models import (
    AnswerEvent,
    AnswerInput,
    Chunk,
    DegradedReason,
    DependencyStatus,
    Document,
    GenerationState,
    Passage,
    RetrievalQuery,
    SiteRef,
    UpsertResult,
)

if TYPE_CHECKING:
    from aisearch.config import Settings


class Component(ABC):  # noqa: B024 - a mixin of optional hooks; subclasses add the abstract methods
    """Lifecycle shared by every pluggable component."""

    @classmethod
    def from_settings(cls, settings: Settings) -> Component:
        """Build an instance from configuration. Override when ``cls()`` is not enough."""
        return cls()

    async def aclose(self) -> None:  # noqa: B027 - optional hook, not abstract on purpose
        """Release connections and threads. Called once at shutdown."""


# --- IndexBackend ---


class GenerationUnknownError(Exception):
    """``purge_stale`` was asked to complete a generation that never received a batch."""


class GenerationClosedError(Exception):
    """A batch arrived for a generation that is already complete."""


@dataclass(frozen=True, slots=True)
class IndexSpec:
    """What an index needs to know about the vectors it will hold."""

    dimensions: int
    embedding_model_version: str


class IndexBackend(Component):
    """Where chunks and vectors live (ADR-0002). First implementation: Elasticsearch.

    One index per site, always reached through ``site.index_alias``; one index
    document per chunk, each tagged with its embedding model version. BM25 and
    kNN are separate queries: fusion (RRF) and reranking happen in the core, so
    a backend only returns ranked candidates. A backend must pass the same eval
    set as the others before it is supported.

    **Replace semantics.** ``upsert_document`` replaces *all* chunks of the
    document atomically enough that a concurrent search never sees a mix of old
    and new chunks for long, and never leaves orphan chunks of the old version
    (a shorter new page must not keep old tail chunks).

    **Generations (full reindex).** Each ``documents:bulk`` batch carries a
    ``generation``. The ingestion service calls ``mark_generation`` before
    writing a batch, then ``upsert_document(..., generation=g)`` per document,
    which stamps the chunks with ``g`` and a write time. ``purge_stale`` ends the
    reindex: it deletes every document of the site that is *not refreshed*, where
    refreshed means stamped with ``g``, **or** written (by any path, including a
    plain ``PUT``) at or after ``GenerationState.started_at``. That second clause
    keeps a live edit saved during a long reindex from being deleted at the end
    (``docs/api/openapi.yaml``, ``completeReindex``). State must survive restarts
    and be shared by all API nodes, so keep it in the backend, not in memory.
    """

    name: str

    @abstractmethod
    async def ensure_index(self, site: SiteRef, spec: IndexSpec) -> None:
        """Create the site's index behind ``site.index_alias`` with the right mapping,
        if it does not exist. Idempotent. Raise if an existing index holds vectors of
        another dimension or model version (a model change is a new index and an alias
        switch, never a mix in one index)."""

    @abstractmethod
    async def upsert_document(
        self,
        site: SiteRef,
        document_id: str,
        chunks: Sequence[Chunk],
        *,
        generation: str | None = None,
    ) -> UpsertResult:
        """Replace every chunk of ``document_id`` with ``chunks`` (at least one).

        ``created`` is True when the document did not exist before (the API answers
        201 instead of 200). Chunks are stamped with ``generation`` (if given) and the
        write time."""

    @abstractmethod
    async def delete_document(self, site: SiteRef, document_id: str) -> bool:
        """Delete all chunks of one document. Return whether it existed. Idempotent."""

    @abstractmethod
    async def delete_documents(
        self,
        site: SiteRef,
        *,
        doc_type: str | None = None,
        locale: str | None = None,
    ) -> int:
        """Delete every document of the site matching the filters (both must match when
        both are given; none means the whole site). Return the number of *documents*
        removed, not chunks. Matching nothing is not an error."""

    @abstractmethod
    async def mark_generation(self, site: SiteRef, generation: str) -> GenerationState:
        """Record that a batch of ``generation`` is being received. Idempotent: the first
        call stores ``started_at``, later calls return the stored state.

        Raise :class:`GenerationClosedError` if the generation is already complete."""

    @abstractmethod
    async def purge_stale(self, site: SiteRef, generation: str) -> int:
        """Complete ``generation``: delete documents that were not refreshed (see the class
        docstring), store the result, and return the number of documents deleted.

        Idempotent: completing again returns the stored result and deletes nothing.
        Raise :class:`GenerationUnknownError` (and delete nothing) if ``mark_generation``
        was never called for it, so a failed export cannot empty the index."""

    @abstractmethod
    async def bm25_search(self, site: SiteRef, query: RetrievalQuery) -> list[Passage]:
        """Keyword search, best first, at most ``query.limit`` chunks, filtered by
        ``query.locale``, ``types`` and ``taxonomy``. ``Passage.source == "bm25"``."""

    @abstractmethod
    async def knn_search(
        self, site: SiteRef, vector: Sequence[float], query: RetrievalQuery
    ) -> list[Passage]:
        """Nearest-neighbour search for ``vector`` with the same filters, best first.
        ``Passage.source == "knn"``. Apply the filters inside the kNN search, not after it."""

    @abstractmethod
    async def health(self) -> DependencyStatus:
        """Cheap reachability check for ``/v1/health`` and ``/ready``. Never raise: report
        ``status="down"``. Include ``latency_ms`` when up."""


# --- SourceConnector ---


class SourceConnector(Component):
    """Where content comes from, already mapped to the canonical schema (plan: Pluggable
    interfaces). Implementations: the sitemap crawler (Phase 1); Solr and Elasticsearch
    source connectors later.

    A connector only *reads* a source and yields :class:`~aisearch.models.Document`; the
    caller (crawler job, CLI) sends them to ``POST /v1/documents:bulk`` with a generation
    and completes it. It never writes to the index directly and never emits anything but
    ``access="public"`` content (the core cannot check; the connector enforces it).
    """

    name: str

    @abstractmethod
    def iter_documents(
        self, site: SiteRef, *, since: datetime | None = None
    ) -> AsyncIterator[Document]:
        """Yield documents of the source. ``since`` asks for those changed after that time
        when the source can tell; ignoring it and yielding everything is correct, only
        slower. Skip a page whose cleaned body is empty. Must not raise for one bad page:
        log its id and carry on."""

    @abstractmethod
    async def health(self) -> DependencyStatus:
        """Whether the source is reachable. Never raise."""


# --- Embedder ---


class Embedder(Component):
    """Turns text into vectors (ADR-0002: a self-hosted multilingual model, bge-m3 by default).

    ``model_version`` identifies the exact model and settings; it is stored on every chunk
    and an index holds one version only. ``dimensions`` is fixed per model. Implementations
    must return vectors in the order of the inputs, of exactly ``dimensions`` floats, and
    L2-normalised if the index uses cosine similarity. No text may leave Tink hosting
    (no third-party embedding API).
    """

    name: str
    model_version: str
    dimensions: int

    async def warmup(self) -> None:
        """Load what is expensive (a model) now, off the event loop, so the first request does
        not pay for it. Raise if it cannot be loaded: the app then refuses to start."""

    @abstractmethod
    async def embed(
        self,
        texts: Sequence[str],
        *,
        kind: Literal["document", "query"] = "document",
    ) -> list[list[float]]:
        """Embed a batch. ``kind`` lets models that prefix queries and passages differently
        (the e5 family) do so; models that do not care ignore it."""


# --- Reranker ---


class Reranker(Component):
    """Reorders candidate passages for a query (a cross-encoder, ADR-0002). Optional:
    ``RERANKER=none`` runs without one, and it ships only if it earns its latency on the
    eval set."""

    name: str
    model_version: str

    @abstractmethod
    async def rerank(self, query: str, passages: Sequence[Passage], *, top_k: int) -> list[Passage]:
        """Return at most ``top_k`` passages, best first, with ``source="reranked"`` and a
        score comparable within this result only."""


# --- LLMProvider ---


class LLMError(Exception):
    """A provider failure. The core turns it into a degraded answer (plain results), not an
    HTTP error: ``reason`` becomes the ``reason`` of the ``done`` event."""

    reason: DegradedReason = "llm_unavailable"


class LLMUnavailableError(LLMError):
    reason = "llm_unavailable"


class LLMTimeoutError(LLMError):
    reason = "llm_timeout"


class LLMBudgetExceededError(LLMError):
    reason = "budget_exceeded"


class LLMOutputRejectedError(LLMError):
    """The model refused, was cut off, or produced output that does not follow the protocol."""

    reason = "output_rejected"


class LLMProvider(Component):
    """The only way the core talks to an LLM (ADR-0004). The LLM does two jobs: organise the
    retrieved results (group and order them) and summarise their content with citations. It
    never answers from its own knowledge.

    The provider receives only the query and the retrieved passages (already redacted of
    personal information by the core) and yields events in the order of the SSE stream:
    zero or more ``AnswerGroupEvent``, interleaved ``AnswerSummaryDeltaEvent`` and
    ``AnswerCitationEvent`` (or one ``AnswerDeclinedEvent`` when the passages do not support an
    answer), and ``AnswerUsageEvent`` (internal, for token and cost accounting) at the end, also
    when it then raises. The core emits ``results`` and ``done`` itself, and validates
    everything that comes back: indexed content and model output are both untrusted, so it
    drops citations and group ids that are not in the retrieved set.

    Raise :class:`LLMError` (a subclass) on failure, before or during the stream.
    """

    name: str  # e.g. "stub", "claude"
    model: str  # model identifier reported in logs and health
    prompt_version: str | None = None  # logged with every answer, None when there is no prompt
    # Deadlines the core applies to one answer. None: the global LLM_FIRST_TOKEN_TIMEOUT_SECONDS
    # and LLM_TOTAL_TIMEOUT_SECONDS. A provider with a slower start-up declares its own.
    first_token_timeout_seconds: float | None = None
    total_timeout_seconds: float | None = None
    # False when usage is not billed per token (a flat plan): tokens are still recorded, cost is 0.
    bills_per_token: bool = True
    # True for a provider that runs on a personal login: refused anywhere but APP_ENV=local, at
    # startup and when it is built (aisearch.config.require_local_provider).
    local_only: bool = False

    def deadlines(self, settings: Settings) -> tuple[float, float]:
        """``(first_token, total)`` seconds the core waits: the provider's own, else the global."""
        first = self.first_token_timeout_seconds
        total = self.total_timeout_seconds
        return (
            settings.llm_first_token_timeout_seconds if first is None else first,
            settings.llm_total_timeout_seconds if total is None else total,
        )

    def available(self) -> bool:
        """Whether a call can possibly work, decided without I/O (for example: credentials
        are configured). ``False`` makes the core answer in degraded mode without calling."""
        return True

    @abstractmethod
    def stream_answer(self, request: AnswerInput) -> AsyncIterator[AnswerEvent]:
        """Organise and summarise. Implement as an async generator."""

    @abstractmethod
    async def health(self) -> DependencyStatus:
        """Reachability for ``/v1/health`` (``down`` makes the service ``degraded``, not
        ``down``). Never raise, and do not spend tokens: prefer a metadata call."""


# --- RateLimiter ---


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    """``limit`` hits per ``window_seconds``. ``name`` labels the rule in errors and metrics
    (bounded set, never an id)."""

    name: str
    limit: int
    window_seconds: int


@dataclass(frozen=True, slots=True)
class RateLimitCheck:
    """One counter to charge: ``key`` identifies who (a tenant id or a visitor hash)."""

    key: str
    rule: RateLimitRule


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int = 0  # when denied: seconds until the earliest retry can succeed
    rule: str | None = None  # when denied: name of the rule that was exceeded
    remaining: int | None = None  # when allowed: tightest remaining allowance


class RateLimiter(Component):
    """Counts requests per key. The in-repo implementation is in-memory (one process); the
    production one (Redis, hosting.md) must keep counters shared by all API nodes.

    Keys must never contain a raw IP address: visitors are identified by the salted hash
    built in :mod:`aisearch.ratelimit.identity` (``docs/governance.md`` section 4).
    """

    name: str

    @abstractmethod
    async def hit(self, checks: Sequence[RateLimitCheck]) -> RateLimitDecision:
        """Charge one request against *all* checks, atomically: if any rule is already at its
        limit, charge none and return a denial with the longest ``retry_after_seconds``
        among the exceeded rules. Counters expire with their window."""


# --- Model change (optional capability of an IndexBackend) ---


@runtime_checkable
class Reindexable(Protocol):
    """What :mod:`aisearch.reembed` needs from an index backend to move a site to another
    embedding model: a new index beside the live one, a copy with new vectors, an atomic alias
    switch. Not part of :class:`IndexBackend`: a backend that cannot do it simply does not have
    these methods, and the ``index`` CLI commands check ``isinstance(backend, Reindexable)``."""

    async def alias_indexes(self, site: SiteRef) -> list[str]:
        """The concrete indexes the site's alias points at (empty when it does not exist)."""
        ...

    def index_for_model(self, site: SiteRef, model_version: str) -> str:
        """The name of the site's index for one embedding model version."""
        ...

    async def index_model_version(self, index: str) -> str | None:
        """The model version recorded in an index; ``None`` if the index does not exist."""
        ...

    async def chunk_count(self, index: str) -> int:
        """Chunks in an index; ``refresh`` makes writes of the last second count."""
        ...

    async def create_model_index(self, site: SiteRef, spec: IndexSpec) -> str:
        """Create the site's index for ``spec`` *without* the alias, unless it exists with the
        same model (a repeat is allowed). Returns its name."""
        ...

    def scan_chunks(
        self, index: str, *, batch_size: int = 100
    ) -> AsyncIterator[list[tuple[str, dict[str, Any]]]]:
        """Every chunk of an index as ``(chunk id, stored source)``, in batches."""
        ...

    async def write_chunks(
        self,
        index: str,
        rows: Sequence[tuple[str, dict[str, Any]]],
        vectors: Sequence[Sequence[float]],
        model_version: str,
    ) -> None:
        """Write scanned chunks into ``index`` with new vectors; same ids, so a repeat replaces."""
        ...

    async def delete_chunks(self, index: str, chunk_ids: Sequence[str]) -> None:
        """Delete chunks of ``index`` by id (one already gone is not an error)."""
        ...

    async def switch_alias(
        self, site: SiteRef, index: str, *, previous: Sequence[str] | None = None
    ) -> list[str]:
        """Point the alias at ``index`` and away from every other index, atomically. ``previous``
        is the indexes the caller just read behind the alias (skips a second lookup). Returns the
        indexes the alias pointed at before."""
        ...

    async def aclose(self) -> None:
        """Release connections (the caller that opened the backend closes it)."""
        ...


@runtime_checkable
class Inspectable(Protocol):
    """What ``tenant check`` (:mod:`aisearch.tenants.integrity`) reads from an index backend.
    Another optional capability of an :class:`IndexBackend`."""

    async def alias_indexes(self, site: SiteRef) -> list[str]:
        """The concrete indexes the site's alias points at (empty when it does not exist)."""
        ...

    async def index_model_version(self, index: str) -> str | None:
        """The model version recorded in an index; ``None`` if the index does not exist."""
        ...

    def scan_chunks(
        self, index: str, *, batch_size: int = 100, fields: Sequence[str] | None = None
    ) -> AsyncIterator[list[tuple[str, dict[str, Any]]]]:
        """Every chunk of an index as ``(chunk id, stored source)``, in batches; ``fields``
        limits the source to those."""
        ...

    async def ping(self) -> None:
        """Raise :class:`~aisearch.errors.UnavailableError` unless the service answers,
        whatever the state of its indexes."""
        ...

    async def index_exists(self, name: str) -> bool:
        """Whether an index (or an alias) of this name exists."""
        ...

    def is_chunk_index(self, site: SiteRef, name: str, model_version: str | None = None) -> bool:
        """Whether ``name`` is the site's chunk index of ``model_version`` (any model if None)."""
        ...

    async def unowned_indexes(self, prefix: str, sites: Sequence[SiteRef]) -> list[str]:
        """The ``<prefix>-*`` indexes whose name is none of the given sites'."""
        ...

    async def aclose(self) -> None:
        """Release connections (the caller that opened the backend closes it)."""
        ...
