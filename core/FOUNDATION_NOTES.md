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

class SourceConnector:   # built by the crawl command (no registry switch)
    iter_documents(site, *, since: datetime | None = None) -> AsyncIterator[Document]   # sync def returning an async iterator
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
3. **Problem types beyond the closed list in openapi.yaml**: `method-not-allowed` (405) and `conflict` (409, admin API). (`not-implemented`, 501, existed in the
   foundation stage and has been removed with the last stub endpoint.) openapi.yaml's slug list should gain them.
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
    and the `crawl` command now exist, see README "Crawler"; the registry has since dropped the rows of
    modules that do not exist).
14. **Commit trailer and subject:** the attribution reminder in this session names Claude Sonnet 5.5, so commits end
    with that trailer, not the Opus 5.5 line in the brief. No ticket exists, so subjects have no `T<ticket>:` prefix.

## Ingestion and search work item (Phase 1)

Built: `HashingEmbedder`, cleaning, chunking, `IngestionService`, the complete `ElasticsearchIndexBackend`, `retrieve`,
the `lexical` reranker, `/v1/search` and the write endpoints. Departures from, and readings of, the documents:

1. **Cursor errors are 422** on `/cursor` (malformed, expired after 10 minutes, or issued for another query, locale or
   filters). openapi.yaml names no status for them. The cursor is stateless and unsigned (offset, query fingerprint,
   issue time); pages recompute the ranking at full depth so scores stay stable between pages.
2. **Empty after cleaning** (body or title) is a 422 on `PUT` and a `rejected` entry in a batch. The contract says an
   adapter does not send such a page and that it is deleted if it was there; the core only refuses it and does not
   delete (the adapter owns the delete).
3. **Duplicate ids in a batch**: the first valid occurrence is written, later ones are rejected.
4. **Title** is prefixed to the embedded text only; the stored chunk text (and so the snippet) does not carry it. BM25
   searches the title field with a boost of 2.
5. **Generation state** lives in `<alias>-generations` (one index per site, not the chunk index) and chunks carry a
   `written_at` set by the API node's clock; clock skew between nodes shifts the "refreshed" boundary by that much.
6. **Body limit while reading**: `BodyLimitMiddleware` now also counts bytes for requests without `Content-Length`
   (the earlier foundation note 11 is superseded).
7. **kNN returns the nearest chunks whatever their similarity**, so a query with no match still returns hits (BM25 has
   none). No similarity floor is set: it has to be calibrated on the eval set with the real embedder.
8. **With a reranker**, `retrieve` returns at most the top 100 fused passages, all reranked.
9. New settings `ELASTICSEARCH_TIMEOUT_SECONDS` (30) and `ELASTICSEARCH_REPLICAS` (0); `Principal.site` property;
   `IndexMismatchError` (503) for an index built with another embedding model.
10. Existing tests that used `501` on the search and write endpoints as "got past authentication" now accept any status
    other than 401, 403 and 429 (`/v1/answer` was 501 at that stage).
