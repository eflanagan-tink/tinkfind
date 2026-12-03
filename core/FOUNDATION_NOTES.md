# Foundation notes

Handover for the four follow-up work items (ingestion and Elasticsearch, LLM and `/v1/answer`, crawler, widget).
How to run and extend is in [README.md](README.md). This file records the interface signatures and where the
foundation departs from or adds to the Phase 0 documents.

## Interface signatures (`aisearch/interfaces.py`, models in `aisearch/models.py`)

All methods are `async` unless noted. Every class extends `Component` (`from_settings(settings)`, `aclose()`).

```python
class IndexBackend:      # INDEX_BACKEND
    ensure_index(site: SiteRef, spec: IndexSpec) -> None
    upsert_document(site, document_id: str, chunks: Sequence[Chunk], *, generation: str | None = None) -> UpsertResult
    delete_document(site, document_id: str) -> bool                      # existed?
    delete_documents(site, *, doc_type: str | None = None, locale: str | None = None) -> int   # documents
    mark_generation(site, generation: str) -> GenerationState            # raises GenerationClosedError
    purge_stale(site, generation: str) -> int                            # raises GenerationUnknownError
    bm25_search(site, query: RetrievalQuery) -> list[Passage]
    knn_search(site, vector: Sequence[float], query: RetrievalQuery) -> list[Passage]
    health() -> DependencyStatus

class SourceConnector:   # SOURCE_CONNECTOR
    iter_documents(site, *, since: datetime | None = None) -> AsyncIterator[Document]   # sync def returning an async iterator
    iter_document_ids(site) -> AsyncIterator[str]                        # default derived from iter_documents
    health() -> DependencyStatus

class Embedder:          # EMBEDDER; attrs name, model_version, dimensions
    embed(texts: Sequence[str], *, kind: Literal["document", "query"] = "document") -> list[list[float]]

class Reranker:          # RERANKER; "none" => registry returns None
    rerank(query: str, passages: Sequence[Passage], *, top_k: int) -> list[Passage]

class LLMProvider:       # LLM_PROVIDER; attrs name, model
    stream_answer(request: AnswerInput) -> AsyncIterator[AnswerEvent]    # async generator
    health() -> DependencyStatus
    # failures: LLMUnavailableError | LLMTimeoutError | LLMBudgetExceededError (reason = degraded reason)

class RateLimiter:       # RATE_LIMITER
    hit(checks: Sequence[RateLimitCheck]) -> RateLimitDecision           # all-or-nothing
```

Data exchanged: `SiteRef(tenant_id, slug, index_alias, locales)`, `Chunk` (one index document: document fields
denormalised, `vector`, `embedding_model_version`, `id = "<document_id>#<ordinal>"`), `Passage` (retrieved chunk,
`source` is `bm25`, `knn`, `fused` or `reranked`), `RetrievalQuery`, `UpsertResult(created, chunks)`,
`GenerationState`, `AnswerInput(query, locale, passages)`. Answer events are the SSE payload models
(`AnswerGroupEvent`, `AnswerSummaryDeltaEvent`, `AnswerCitationEvent`, plus `AnswerResultsEvent` and
`AnswerDoneEvent` which the core emits) and the internal `AnswerUsageEvent`.

## Generation semantics the backend must implement

A document is refreshed in generation G if it is stamped G, **or** was written by any path (including a plain `PUT`)
at or after `GenerationState.started_at`, the time the first batch of G was received. `purge_stale` deletes the
rest, stores the result, and repeating it returns the stored count. No `mark_generation` before: error and delete
nothing (the API answers 404). After completion `mark_generation` raises (409). State lives in the backend so all
API nodes agree.

## Deviations from, and additions to, the documents

1. **Admin account is configuration, not a seeded row.** `admin` / `admin` exists only when `APP_ENV=local`
   (defaults); elsewhere `ADMIN_USERNAME` and `ADMIN_PASSWORD` must be set and the password must not be `admin`, or
   `create_app` raises `ConfigError` and uvicorn exits. No admin table, so rotating is changing the variable.
   Comparison is constant-time. There is no throttle on failed admin attempts yet.
2. **Elasticsearch 9.3.0 with security on** (compose, port 127.0.0.1:9200, ELASTIC_PASSWORD from `.env`): same
   credential path as the real environments, and no unauthenticated local index. TLS off on the HTTP layer.
3. **Problem types beyond the closed list in openapi.yaml**: `not-implemented` (501, foundation stage),
   `method-not-allowed` (405) and `conflict` (409, admin API). openapi.yaml's slug list should gain them.
4. **Referer fallback** for the public key when a request has no `Origin` (the spec names `Origin` only; the brief
   named both). A present `Origin` is never overridden by `Referer`.
5. **CORS** added for the plugin-less widget (the spec is silent): preflight on `/v1/search` and `/v1/answer`, and
   `Access-Control-Allow-Origin` echoed only on requests carrying `X-Search-Key`. Proxy traffic gets none (ADR-0003).
6. **`/health`, `/ready`, `/metrics`** added outside `/v1` (hosting.md section 8, Tink service contract). `/metrics`
   is unauthenticated: keep it off the public virtual server.
7. **`documents:bulk` documents are raw objects** in the request model so one bad document is reported in `rejected`
   instead of failing the batch, as the contract says. The generated OpenAPI shows `object` items; the committed
   yaml stays the source of truth. `tests/test_contract.py` checks the eight operations match.
8. **Both credentials sent:** the bearer token is judged and `X-Search-Key` ignored.
9. **Visitor counters are per site and visitor**, IPv6 grouped by /64, keys hashed with a daily-rotating salt
   (`RATE_LIMIT_SALT`, random per process if unset).
10. **Answer limit:** governance.md says a visitor over the answer limit "still gets plain search results", while
    openapi.yaml says 429 on `/v1/answer`. The foundation follows the OpenAPI (429). Revisit in the answer work item.
11. **Body limit** is enforced from `Content-Length` only.
12. **Python:** `requires-python >=3.12`, but only 3.14 is installed here, so 3.12 and 3.13 are untested.
13. **Not built:** Alembic migrations (tables come from `create_all`, local only, or `cli init-db`), a shared-store
    rate limiter, tracing, the embedder, reranker and Claude provider modules named in the registry (the sitemap connector
    and the `crawl` command now exist, see README "Crawler").
14. **Commit trailer and subject:** the attribution reminder in this session names Claude Sonnet 5.5, so commits end
    with that trailer, not the Opus 5.5 line in the brief. No ticket exists, so subjects have no `T<ticket>:` prefix.
