# ADR-0002: Search index, embedding model and reranker

Date: 2026-12-03
Status: Proposed

## Context

The core needs hybrid retrieval (keyword plus vector) over FR and EN content, one isolated index per site, and no content leaving Tink hosting (Law 25 / PIPEDA; see the plan's Privacy row).

Licensing constraint: in Elasticsearch, RRF and linear retrievers need an Enterprise licence, and we run self-hosted on the Basic licence. See the plan's Sources: the Elastic forum thread on retrievers and the u11d article on RRF on free Elasticsearch. ELSER and inference endpoints are not used either; we want our own models.

## Decision

**Index.** We will use self-hosted **Elasticsearch on the Basic licence** as the default index.

| Aspect | Choice |
| --- | --- |
| Retrieval | BM25 and `dense_vector` kNN in one engine, queried as two separate requests |
| Fusion and rerank | RRF fusion and reranking run in the core, not in Elasticsearch |
| Not used | ELSER, inference endpoints, retrievers (RRF, linear) |
| Tenancy | One index per site, always addressed through an alias |
| Document model | One document per chunk, each tagged with its embedding model version, plus `locale` for filtering |
| Model change | Re-embed the site into a new index, then switch the alias; keep the old index until verified, then delete it (hosting.md proposes a window of 14 days so the alias can switch back) |
| Abstraction | All access goes through the `IndexBackend` interface, so OpenSearch (or Solr 9+, pgvector) is a swap, not a rewrite |

**Embedding model.** A self-hosted open multilingual model.

| | Default | Comparison candidate |
| --- | --- | --- |
| Model | bge-m3 | multilingual-e5-large |
| Dense dims | 1024 | 1024 |
| Input | 8k tokens | shorter input; chunking must fit |
| Languages | strong FR/EN | strong FR/EN |

The final pick is confirmed by **recall@5 per language on the Phase 0 eval set** (50+ FR/EN queries); the target is set by the team in Phase 0. If e5-large wins, this ADR is amended before Phase 1 starts.

**Reranker.** A self-hosted cross-encoder (for example bge-reranker-v2-m3), also gated on the eval set: it ships only if the gain in recall@5 or ranking quality justifies its latency (p95 budget set in Phase 0).

**Interim stand-ins (development).** Decided by the project owner, 2026-12-03; updated 2026-12-04. Development runs behind the same interfaces: **bge-m3 on CPU locally** (the owner approved CPU-only PyTorch, `transformers` and the BAAI/bge-m3 download on 2026-12-04; `EMBEDDER=bge-m3`, dense vectors, 1,024 dimensions), and a **reranker that is still the lexical stand-in**, because the bge-reranker-v2-m3 download is not approved. The hashing embedder stays selectable for tests and quick runs without the model:

| Interface | Interim implementation (local development) | Target |
| --- | --- | --- |
| Embedder | bge-m3 on CPU locally (`bge-m3-dense-v1`); the deterministic feature-hashing of word and character n-grams into 1,024 dimensions remains for tests | bge-m3 on hosted environments, weights from Artifactory |
| Reranker | No-op, or the lexical stand-in (reranker still a stand-in) | bge-reranker-v2-m3, once the owner approves the download |

The dimension is the same, so the index mapping does not change at the swap, but the vectors are not comparable: switching an existing site is a re-embed into a new index and an alias switch (the model-change process above), now two CLI commands (`index reembed`, `index switch-alias`; the backend's `ensure_index` only verifies the model and refuses a mismatch, it never builds the second index itself). On this development machine (6 CPUs, no GPU) a query embeds in about 0.1 s (p50 81 to 96 ms, p95 160 to 256 ms) but a chunk takes about a second (roughly 0.6 to 1.2 chunks/s), which is the stronger argument for a GPU for ingestion and re-embedding (hosting.md sections 4.4 and 12.1). Eval results with the lexical reranker are not representative of the final pipeline, and the bge-m3 versus multilingual-e5-large comparison on the eval set is still to run (multilingual-e5-large is not approved for download).

**Data residency.** Index, embedding and rerank models all run on Tink hosting (or, in development, locally). No content or queries go to third-party embedding or rerank APIs. The LLM is a separate matter, see ADR-0004.

## Consequences

- Easier: no licence cost; one engine for both retrieval modes; per-site isolation and clean deletes; model upgrades are reversible via alias switch; data stays in-house.
- Harder: we own the fusion and rerank code, model hosting (CPU/GPU capacity, sized in the Phase 0 hosting plan) and re-embedding jobs. Two queries per search add some latency.
- Storage: a model change temporarily doubles a site's index.
- Risk: mixing vectors from two models in one index. The version tag and alias process prevent it; a CI check should assert one model version per index.
- Revisit if Elasticsearch licensing changes, or if a client mandates OpenSearch or Solr (IndexBackend swap; the same eval set must pass).

## Alternatives Considered

| Option | Why not (as default) |
| --- | --- |
| Elasticsearch Enterprise (native RRF) | Licence cost; fusion in the core is simple and portable |
| ELSER / ES inference endpoints | Licence tier; we want our own FR/EN-capable model |
| OpenSearch | Kept as a swap behind `IndexBackend`; not the default |
| pgvector / Solr 9+ | Possible later backends; same eval gate applies |
| Hosted embedding APIs | Data would leave Tink hosting (Law 25) |
| One shared index with a tenant field | Weaker isolation and delete guarantees; the plan requires one index per site |
