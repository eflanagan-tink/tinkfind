# ADR-0001: Core service language and framework

Date: 2026-12-03
Status: Proposed

## Context

The AI Search core (see `AI Search — Phased Delivery Plan.md`) owns ingestion (clean, chunk, embed, index), hybrid retrieval with RRF fusion and reranking, and LLM-backed answers streamed over SSE (`POST /v1/answer`). It is multi-tenant, exposes a versioned OpenAPI contract, and must run an eval harness in CI.

Requirements that drive the choice:

| Need | Why it matters |
| --- | --- |
| Async I/O and native streaming | Answers stream (SSE) while waiting on Elasticsearch, the reranker and the LLM |
| Embeddings, reranking, chunking, eval libraries | We self-host the models (ADR-0002) and gate quality on an eval set |
| OpenAPI-first | The contract is the product; plugins and the PHP client are generated from it |
| Fit with Tink's stack | `stack-python` already covers FastAPI services and dependency pinning |

## Decision

We will build the core in **Python with FastAPI** (3.12 or later proposed; the exact minor version follows the AppStream module available on Rocky 9, see `docs/hosting.md`) (async, Pydantic models, OpenAPI generated from code and checked against the committed contract).

- Async endpoints; `/v1/answer` streams with `StreamingResponse` (SSE).
- Model inference (embedder, reranker) runs in-process behind interfaces, or as separate model servers if throughput requires it. Decided in Phase 1 from measurements. `docs/hosting.md` sizes a separate inference tier (own unit and host class, GPU in PP and PROD) as a proposal, so a GPU can be provided where the models need it; confirm or change it with the Phase 1 measurements.
- Dependencies pinned and scanned per Tink Python and security standards. Python stays inside its upstream support window.

## Consequences

- Easier: best ecosystem for embeddings, rerank, chunking and eval; native async and SSE; OpenAPI for free.
- Harder: a second language next to the Node widget and headless proxy code; the widget team cannot share code with the core.
- Risk: CPU-bound work (embedding, rerank) blocks the event loop if run carelessly; we will run it in worker threads or processes or separate servers. Concurrency limits are a capacity-planning input for Phase 1.
- Revisit if the models end up served entirely by external servers and the core becomes pure I/O glue.

## Alternatives Considered

| Option | Pros | Why not |
| --- | --- | --- |
| Node / Fastify | Same language as the widget and headless Next.js proxy; good streaming | Weaker ML, chunking and eval libraries; we would call out to Python anyway |
| Django | Mature, batteries included, in Tink's stack | Heavier; not async-first, which is awkward for SSE streaming; ORM and admin are not needed here |
