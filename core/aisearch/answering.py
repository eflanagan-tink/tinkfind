"""Answer orchestration for ``POST /v1/answer``: retrieve, then stream ``results``, the LLM events
and ``done``, with degraded mode (``docs/governance.md`` section 5).

Two steps, because HTTP errors and stream errors differ (openapi.yaml):

* :func:`prepare_answer` runs retrieval and every check that can be settled before the first byte
  (answers switched off, LLM not configured, budget, redaction). A retrieval failure is an ordinary
  problem response (503): there is nothing to send yet and no LLM-only answer, ever.
* :func:`stream_answer_events` yields the SSE events: ``results`` first, then the provider's
  ``group``, ``summary.delta`` and ``citation`` events, then ``done``.

**Degraded mode.** Any LLM failure (unconfigured, error, first token over 5 s, total over 20 s,
refusal or output rejected, budget) ends in plain results and a ``done`` with ``degraded: true``
and the matching ``reason``, never an HTTP error and never an ``error`` event. The ``results`` event
already says ``degraded: true`` when the core knew before calling. If a failure comes after
``summary.delta`` events were sent, ``done`` degraded tells the client to drop the partial
summary. Only a bug (a non-LLM exception) after the stream started becomes an ``error`` event,
which replaces ``done``.

**Validation.** Provider output is untrusted: a ``group`` keeps only ids of returned hits, a
``citation`` must name a returned hit and takes its url and title from that hit (not from the
provider), and a summary with no valid citation at all is rejected (``output_rejected``).

The query reaches the LLM only after PII redaction; retrieval gets the original text, which
never leaves Tink hosting. Nothing here logs the query.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

from pydantic import BaseModel

from aisearch.api.schemas import AnswerRequest, Problem
from aisearch.auth import Principal
from aisearch.errors import PROBLEM_URN_PREFIX, AppError, UnavailableError
from aisearch.interfaces import LLMError, LLMTimeoutError
from aisearch.logconfig import get_logger
from aisearch.models import (
    AnswerCitationEvent,
    AnswerDeclinedEvent,
    AnswerDoneEvent,
    AnswerGroupEvent,
    AnswerInput,
    AnswerResultsEvent,
    AnswerSummaryDeltaEvent,
    AnswerUsageEvent,
    DegradedReason,
    Hit,
    Passage,
    RetrievalQuery,
    SiteRef,
)
from aisearch.redaction import redact_query
from aisearch.services import Services

log = get_logger(__name__)

# Another work item implements retrieval with this signature (hybrid search, fusion, rerank).
Retrieve = Callable[[Services, SiteRef, RetrievalQuery], Awaitable[list[Passage]]]
SseEvent = tuple[str, BaseModel]  # (event name, payload)

NO_ANSWER_TEXT = {
    "fr": "Les pages du site ne contiennent pas de réponse à cette question. "
    "Consultez les résultats.",
    "en": "The pages of this site do not contain an answer to this question. See the results.",
}
SNIPPET_CHARS = 300


def site_of(principal: Principal) -> SiteRef:
    return SiteRef(
        tenant_id=principal.tenant_id,
        slug=principal.slug,
        index_alias=principal.index_alias,
        locales=principal.locales,
    )


def passages_to_hits(passages: list[Passage], limit: int) -> list[Hit]:
    """One hit per document, in retrieval order, the first (best) passage supplying the snippet.
    Scores are rescaled to 0..1 by the best one: raw BM25, cosine and fused scores are not on
    the contract's scale."""
    best = max((p.score for p in passages), default=0.0)
    hits: list[Hit] = []
    seen: set[str] = set()
    for passage in passages:
        if passage.document_id in seen:
            continue
        seen.add(passage.document_id)
        snippet = re.sub(r"\s+", " ", passage.text).strip()
        if len(snippet) > SNIPPET_CHARS:
            snippet = snippet[:SNIPPET_CHARS].rsplit(" ", 1)[0].rstrip(",;:") + "…"
        score = min(1.0, max(0.0, passage.score / best)) if best > 0 else 0.0
        hits.append(
            Hit(
                id=passage.document_id,
                url=passage.url,
                title=passage.title,
                snippet=snippet,
                score=round(score, 4),
                type=passage.type,
                locale=passage.locale,
            )
        )
        if len(hits) == limit:
            break
    return hits


@dataclass
class PreparedAnswer:
    """Everything the stream needs, settled before the first byte."""

    services: Services
    site: SiteRef
    locale: str
    hits: list[Hit]
    passages: list[Passage]  # only passages of documents in ``hits``
    llm_query: str | None  # redacted
    degraded_reason: DegradedReason | None  # known before calling the LLM
    request_id: str | None = None


async def prepare_answer(
    services: Services,
    principal: Principal,
    body: AnswerRequest,
    retrieve: Retrieve,
    *,
    request_id: str | None = None,
) -> PreparedAnswer:
    site = site_of(principal)
    filters = body.filters
    query = RetrievalQuery(
        text=body.query,
        locale=body.locale,
        limit=body.limit,
        types=tuple(filters.type or ()) if filters else (),
        taxonomy=dict(filters.taxonomy or {}) if filters else {},
    )
    try:
        retrieved = await retrieve(services, site, query)
    except AppError:
        raise
    except Exception as exc:  # the index is down or the query failed: nothing to degrade to
        log.error("answer_retrieval_failed", error_type=type(exc).__name__)
        raise UnavailableError("Search is temporarily unavailable.") from exc

    hits = passages_to_hits(retrieved, body.limit)
    services.metrics.record_query("answer", body.locale, len(hits))
    hit_ids = {hit.id for hit in hits}
    passages = [p for p in retrieved if p.document_id in hit_ids]

    settings = services.settings
    llm_query: str | None = None
    reason: DegradedReason | None = None
    if passages:  # no passages, no LLM call: it never answers without sources
        if not settings.answers_enabled:
            reason = "answers_disabled"
        elif not services.llm.available():
            reason = "llm_unavailable"
        elif services.llm_budget.exhausted(site.tenant_id):
            reason = "budget_exceeded"
        else:
            try:
                llm_query = redact_query(body.query)
            except Exception:  # fail closed: no raw text to the LLM, no query text in logs
                log.error("answer_redaction_failed")
                reason = "redaction_error"
    return PreparedAnswer(
        services=services,
        site=site,
        locale=body.locale,
        hits=hits,
        passages=passages,
        llm_query=llm_query,
        degraded_reason=reason,
        request_id=request_id,
    )


@dataclass
class _Run:
    """What happened during one stream, for the log line and the metrics."""

    reason: DegradedReason | None = None
    outcome: str = "disconnected"  # until done or error was sent
    declined: bool = False
    groups: int = 0
    citations: int = 0
    summary_events: int = 0
    first_token_seconds: float | None = None
    usage: AnswerUsageEvent = field(default_factory=AnswerUsageEvent)


async def stream_answer_events(prepared: PreparedAnswer) -> AsyncIterator[SseEvent]:
    """The events of one answer, in order. Never raises for an LLM failure."""
    run = _Run(reason=prepared.degraded_reason)
    started = time.perf_counter()
    try:
        yield (
            "results",
            AnswerResultsEvent(degraded=prepared.degraded_reason is not None, hits=prepared.hits),
        )
        if prepared.degraded_reason is None and prepared.llm_query is not None:
            try:
                async for event in _llm_events(prepared, run):
                    yield event
            except LLMError as exc:
                run.reason = exc.reason
            except Exception as exc:  # a bug, not an LLM failure: the stream has started
                log.error("answer_failed", error_type=type(exc).__name__, exc_info=exc)
                run.outcome = "error"
                yield "error", _error_problem(prepared.request_id)
                return
        run.outcome = "done"
        yield "done", AnswerDoneEvent(degraded=run.reason is not None, reason=run.reason)
    finally:
        _record(prepared, run, started)


async def _llm_events(prepared: PreparedAnswer, run: _Run) -> AsyncIterator[SseEvent]:
    """Pump the provider's events through validation under the first-token and total deadlines."""
    services = prepared.services
    settings = services.settings
    assert prepared.llm_query is not None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.llm_total_timeout_seconds
    hits = {hit.id: hit for hit in prepared.hits}
    request = AnswerInput(
        query=prepared.llm_query,
        locale=prepared.locale,
        passages=tuple(prepared.passages),
        model=settings.llm_site_models.get(prepared.site.slug),
    )
    iterator = services.llm.stream_answer(request).__aiter__()
    call_started = loop.time()
    grouped: set[str] = set()
    try:
        while True:
            remaining = deadline - loop.time()
            timeout = remaining
            if run.first_token_seconds is None:
                timeout = min(timeout, settings.llm_first_token_timeout_seconds)
            if timeout <= 0:
                raise LLMTimeoutError("The LLM took too long.")
            try:
                async with asyncio.timeout(timeout):
                    event = await anext(iterator)
            except StopAsyncIteration:
                break
            except TimeoutError as exc:
                raise LLMTimeoutError("The LLM took too long.") from exc

            if isinstance(event, AnswerUsageEvent):
                run.usage = event
                continue
            if run.first_token_seconds is None:
                run.first_token_seconds = loop.time() - call_started

            if isinstance(event, AnswerGroupEvent):
                ids = [i for i in dict.fromkeys(event.hit_ids) if i in hits and i not in grouped]
                if ids:
                    grouped.update(ids)
                    run.groups += 1
                    yield (
                        "group",
                        AnswerGroupEvent(position=run.groups, title=event.title, hit_ids=ids),
                    )
            elif isinstance(event, AnswerSummaryDeltaEvent):
                if event.text:
                    run.summary_events += 1
                    yield "summary.delta", event
            elif isinstance(event, AnswerCitationEvent):
                hit = hits.get(event.id)
                if hit is not None:  # anything else is not in the results: dropped
                    run.citations += 1
                    yield (
                        "citation",
                        AnswerCitationEvent(
                            marker=event.marker, id=hit.id, url=hit.url, title=hit.title
                        ),
                    )
            elif isinstance(event, AnswerDeclinedEvent):
                run.declined = True
                text = NO_ANSWER_TEXT.get(prepared.locale, NO_ANSWER_TEXT["en"])
                run.summary_events += 1
                yield "summary.delta", AnswerSummaryDeltaEvent(text=text)
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            await aclose()

    if run.summary_events and not run.declined and run.citations == 0:
        # A summary nobody can verify is never shown (governance section 5).
        run.reason = "output_rejected"


def _error_problem(request_id: str | None) -> Problem:
    return Problem(
        type=f"{PROBLEM_URN_PREFIX}internal-error",
        title="Internal error",
        status=500,
        detail="The answer could not be completed.",
        request_id=request_id,
    )


def cost_usd(services: Services, usage: AnswerUsageEvent) -> float:
    s = services.settings
    uncached = max(0, usage.tokens_in - usage.cache_read_tokens - usage.cache_write_tokens)
    return (
        uncached * s.llm_input_usd_per_mtok
        + usage.tokens_out * s.llm_output_usd_per_mtok
        + usage.cache_read_tokens * s.llm_cache_read_usd_per_mtok
        + usage.cache_write_tokens * s.llm_cache_write_usd_per_mtok
    ) / 1_000_000


def _record(prepared: PreparedAnswer, run: _Run, started: float) -> None:
    """Tokens, cost, the budget and the log line, once per stream (also when the client left)."""
    services = prepared.services
    usage = run.usage
    cost = cost_usd(services, usage)
    services.llm_budget.add(prepared.site.tenant_id, usage.tokens_in + usage.tokens_out)
    # Bounded label: the degraded reasons, plus "error" (a bug) and "disconnected" (client left).
    label = run.reason if run.outcome == "done" else run.outcome
    services.metrics.record_answer(
        tenant=prepared.site.slug,
        degraded_reason=label,
        tokens_in=usage.tokens_in,
        tokens_out=usage.tokens_out,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        cost_usd=cost,
        first_token_seconds=run.first_token_seconds,
    )
    llm = services.llm
    log.info(
        "answer",
        tenant_id=prepared.site.tenant_id,
        provider=llm.name,
        model=services.settings.llm_site_models.get(prepared.site.slug, llm.model),
        prompt_version=llm.prompt_version,
        locale=prepared.locale,
        hits=len(prepared.hits),
        outcome=run.outcome,
        degraded_reason=run.reason,
        declined=run.declined,
        groups=run.groups,
        citations=run.citations,
        tokens_in=usage.tokens_in,
        tokens_out=usage.tokens_out,
        cache_read_tokens=usage.cache_read_tokens,
        cost_usd=round(cost, 6),
        first_token_ms=(
            None if run.first_token_seconds is None else round(run.first_token_seconds * 1000)
        ),
        duration_ms=round((time.perf_counter() - started) * 1000),
    )


__all__ = [
    "NO_ANSWER_TEXT",
    "PreparedAnswer",
    "Retrieve",
    "SseEvent",
    "passages_to_hits",
    "prepare_answer",
    "site_of",
    "stream_answer_events",
]
