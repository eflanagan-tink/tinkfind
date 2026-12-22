# AI Search: Phase 0 documents

Index of the Phase 0 deliverables of `AI Search — Phased Delivery Plan.md` (the source of truth; where a document disagrees with the plan, the plan wins). The project owner (who wrote the plan) reviews and approves all work. Nothing here is approved yet: ADR statuses stay `Proposed` until the owner approves them, and where the owner has decided something the ADR's Decision section says "Decided by the project owner, 2026-12-03". The plan's Phase 0 exit needs the approval of the ADRs, a reviewed OpenAPI draft, a filled governance table, a committed eval set and agreed targets.

Status: **Proposed** (an ADR awaiting approval), **Draft** (written, open points remain), **Template** (format and process only, no real data yet).

## Deliverables mapped to the Phase 0 checklist

| Plan checklist item | Document | Status |
| --- | --- | --- |
| VIA Rail agreement to use content and search logs; logs reviewed for PII (Law 25) | Replaced for development by a local instance of the VIA Rail site provided by the project owner (decided 2026-12-03); no logs for now. The agreement and the log review process ([eval/README.md](../eval/README.md)) stay as a later step if logs become available | Interim replacement in place; agreement not started |
| ADR: core service language and framework | [ADR-0001](adr/0001-core-service-language-and-framework.md): Python and FastAPI | Proposed |
| ADR: Elasticsearch as default index, one index per site, embedding model | [ADR-0002](adr/0002-search-index-and-embedding-model.md): Basic licence, fusion and rerank in the core, bge-m3 by default; interim stand-in embedder and reranker for development | Proposed |
| ADR: widget traffic through a plugin proxy | [ADR-0003](adr/0003-widget-traffic-through-plugin-proxy.md): unbuffered streaming, `X-End-User-IP` | Proposed |
| ADR: how the LLM is exposed | [ADR-0004](adr/0004-in-house-llm-integration.md): exchangeable provider interface; Claude (Anthropic API) is the interim provider, the in-house LLM a second implementation; every fact about the in-house LLM is `TBD` | Proposed (the in-house part is not approvable until the TBDs are filled) |
| OpenAPI v0 draft of the contract | [api/openapi.yaml](api/openapi.yaml) | Draft |
| Canonical document schema | [api/document-schema.md](api/document-schema.md) | Draft |
| LLM governance answers | [governance.md](governance.md) | Draft |
| Eval set v0: 50+ real FR and EN queries | [eval/README.md](../eval/README.md), [queries.jsonl](../eval/queries.jsonl), [queries.schema.json](../eval/queries.schema.json): 4 example rows; the set will be written from the local instance's content and approved by the owner | Template |
| Targets per language | [targets.md](targets.md): targets `TBD (team)`, QA proposals alongside | Draft |
| Hosting plan | [hosting.md](hosting.md) | Draft |

## Proposals that the documents align on

These numbers appear in more than one document. Each is a proposal, not a decision.

| Item | Value | Where |
| --- | --- | --- |
| Per-tenant limits | search 300 req/min, answer 60 req/min | governance section 4, hosting section 4.1 |
| Per-visitor limits | search 30 req/min, answer 6 req/min, 100 answers/day | governance section 4 |
| Bulk upsert | 500 documents per batch, 16 MiB body, `body` up to 200,000 characters; 10 batches/min per tenant | openapi.yaml, document-schema.md, governance section 4 |
| Embeddings | bge-m3, 1,024 dimensions, on CPU locally (`EMBEDDER=bge-m3`); still to be confirmed on the eval set against multilingual-e5-large; the hashing stand-in remains selectable | ADR-0002, hosting sections 4 and 12 |
| LLM cost | Opus 5.5 at $4 per million input and $20 per million output tokens; about $0.034 per answer at the token caps | governance section 3, targets.md, ADR-0004 |
| Answer latency (p95) | 3 s first token, 12 s complete; LLM wait timeouts above these (5 s, 20 s) | targets.md, governance section 5 |
| Retention | query log 90 days, aggregates 13 months, raw VIA Rail log export (only if logs become available) destroyed at sign-off | governance section 8, eval/README.md |
| End-user IP | `X-End-User-IP`, set by the plugin proxy, honoured only with a secret key | ADR-0003, openapi.yaml, governance section 4, hosting section 6.3 |

## Decided

Decisions of the project owner, 2026-12-03. The ADR statuses stay `Proposed` until the owner approves them.

| Date | Decision | Where |
| --- | --- | --- |
| 2026-12-03 | VIA Rail: the owner provides a local instance of the site. The eval set is built from its content, with queries written from the content and approved by the owner. No search logs for now; the agreement, log collection and PII log review stay as a later step if logs become available. | eval/README.md, plan Phase 0, governance 6 and 7 |
| 2026-12-03 | Admins: one admin for now, the project owner. Local seed `admin` / `admin`; QA, PP and PROD refuse to start while the admin password is the default or unset. The "never approve your own change" rule is an accepted, temporary deviation that ends when a second admin is named; until then the owner approves. | governance 1 and 2, plan Decisions |
| 2026-12-03 | LLM: exchangeable provider interface. Interim provider is Claude through the Anthropic API (`anthropic` SDK, default `claude-opus-5-5`, configurable per site, streaming, `output_config.effort` `low`). The in-house LLM is a second implementation once accessible; switching is configuration. Dev and QA on public content may send redacted queries and excerpts outside Canada. | ADR-0004, governance 7 |
| 2026-12-03 | Cost assumption: Opus 5.5 at $4 per million input and $20 per million output tokens. | governance 3, targets.md |
| 2026-12-03 | Embeddings (interim): no model download yet. Development uses a feature-hashing stand-in embedder (1,024 dimensions) and a no-op or lexical stand-in reranker. bge-m3 and bge-reranker-v2-m3 stay the targets, adopted when the owner approves the download. Stand-in results are not representative. | ADR-0002, hosting 12 |
| 2026-12-04 | Embeddings: the owner approved CPU-only PyTorch (PyTorch's index), the Hugging Face model BAAI/bge-m3 and `transformers` for local development. `EMBEDDER=bge-m3` runs the real embedder on CPU; the reranker stays the lexical stand-in (bge-reranker-v2-m3 is not approved). Switching an existing site is `index reembed` then `index switch-alias`. | ADR-0002, hosting 12, core/README.md |
| 2026-12-03 | Local development stack: only Elasticsearch in Docker (tenant store superseded: see 2026-12-08), the core in a Python virtualenv, tenants and API keys in SQLite (MariaDB when hosted), in-memory rate limits (Redis when hosted). | hosting 12 |
| 2026-12-03 | Refusal rows: synthetic, written from the local instance's content (follows from the VIA Rail decision). | eval/README.md |
| 2026-12-08 | Local tenant and API-key store moves from SQLite to MariaDB in Docker, to match hosted; SQLite stays for tests and as a fallback. | hosting 12, core/README.md |
| 2026-12-22 | Tenant integrity check (`tenant check`), implementation choices: read-only, it repairs nothing; warnings do not fail the command; the scan of every indexed chunk is opt-in (`--chunks`). | core/README.md |

## Open decisions

Collected from the open points and `TBD`s of all documents, deduplicated, after the decisions above. The source is in brackets.

### Project owner and tech lead

1. Name a second `admin` role holder, and a third as recommended. This ends the one-admin deviation (governance 2, 11).
2. Approve ADR-0001 to ADR-0004. ADR-0004's in-house section first needs the in-house LLM facts (see Team).
3. Approve the model download for bge-reranker-v2-m3, so the lexical reranker stand-in can be replaced. bge-m3 is approved for local development (2026-12-04); hosted use needs the weights as an Artifactory artifact (ADR-0002, hosting 4.4).
4. Privacy sign-off for production use of Claude (queries and excerpts processed outside Canada) for a client, or choose the in-house LLM or answers off for production (ADR-0004, governance 7).
5. Confirm the core's supporting stores for hosted environments: Redis and MariaDB (or a secured Elasticsearch system index). Local development is decided (hosting 4.2, 11, 12).
6. Decide where embedding and rerank models run once downloads are approved: in-process or a separate inference service, and whether the reranker ships (ADR-0001, ADR-0002, hosting 4.4).
7. Pick a Python version (hosting 3, 11).
8. Review the OpenAPI proposals: no confirmation on `DELETE /v1/documents`, synchronous `PUT`, batch and size limits, the set of degraded `reason` values, whether `/v1/search` should expose rerank or vector degradation (openapi.yaml, governance 5).
9. Whether the service needs a DR stack in KO (hosting 2, 7, 11).
10. Whether to auto-switch a tenant to degraded mode at a higher burn multiple, for example 4x (governance 10).
11. Where latency and cost targets are asserted, QA or PP (plan Phase 1 exit versus hosting 7.2).
12. Whether the 500-token output cap holds with Claude, since thinking tokens count as output and cannot be disabled on Opus 5.5 (governance 3).

### Platform

1. GPU: does KO or IDS have a vSphere host with a GPU, and can the NVIDIA driver and CUDA packages be mirrored through Artifactory and Katello (hosting 4.4, 11).
2. Tracing: no backend is deployed, so the plan's "traces across plugin, core and LLM" needs a platform decision or rewording (hosting 8.4).
3. NetScaler: internal VIP for the plugin proxy hop, public CS only for the demo, no buffering or compression on event streams (ADR-0003, hosting 6.1).
4. Real client IP: the hop count per client stack on the plugin proxy side, and how the core sees the client address for public-key calls through NetScaler and Apache (ADR-0003, hosting 11).
5. Loki and Prometheus retention, where alert rules live, and an Alloy pipeline for FastAPI (governance 8, 10; hosting 8.3, 8.5).
6. Elasticsearch snapshot repository (NFS or object storage), off-host copy tooling and retention (hosting 10).
7. Key rotation cadence and secret delivery mechanism, including the Anthropic API key and the bootstrap admin password (hosting 9).
8. Outbound HTTPS and egress allow-list from the API and worker VMs to Anthropic's API (hosting 5).
9. Host naming tokens, custom VM sizes beyond the presets, service user, and whether the pipeline library has a Python build and deploy shape (hosting 3, 7.1, 11).

### VIA Rail

1. Agreement to use their content, and their search logs if logs are wanted later, including retention and residency terms (plan; governance 7). Not needed for development.
2. Only if logs become available: log window (at least 90 days proposed) and export format (eval/README).
3. Booking and reservation number formats for the redaction patterns (governance 6, 11).
4. Who gives the PROD go for a shared core: the product owner, each affected client (hosting 7, 11).
5. Confirm query-log retention in the agreement (governance 8).

### Privacy and legal

1. Name the Privacy Officer, the PIA owner and template, the sub-processor list (Anthropic would be one) and the cross-border register; none is documented (governance 7, 11).
2. Confirm query-log retention of 90 days and the separate store; if logs are ever exported, confirm the raw export is destroyed at sign-off (governance 8; eval/README).
3. Whether the widget needs an AI disclosure and a human-review route for Quebec end users (governance 7, 11).
4. Procedure and executor for deletion on tenant offboarding and on a controller's request (governance 8).
5. Transfer assessment if the in-house LLM is hosted outside KO or IDS, and whether a third-party LLM may be used in production at all (ADR-0004, governance 7, 11).
6. Approved-AI-provider policy: none documented (governance 11).
7. Run the PIA before Phase 1 goes beyond synthetic traffic (governance 7).
8. Name the privacy lead who signs off a PII review, if search logs are used later (eval/README).

### Team

1. Set the targets per language: recall@5, citation accuracy, p95 latency, cost per answer; decide whether MRR@10, refusal correctness and the two answer-latency splits gate or are report-only (targets.md).
2. Fix the latency measurement point and load profile (targets.md).
3. Find out the in-house LLM facts once it is accessible: endpoint and API shape, auth, context window, streaming, hosting location and operator, throughput, latency, FR and EN quality, cost model, structured output, version policy, retention (ADR-0004, hosting 5).
4. Daily token budget per tenant, and the in-house rate per token (governance 3, 4). The Claude rate is known.
5. Confirm the embedding model on the eval set now that bge-m3 runs locally (multilingual-e5-large is not approved yet); amend ADR-0002 if multilingual-e5-large wins (ADR-0002).
6. Whether a name-entity model joins the PII detector (governance 6).
7. Alert baseline and floor, drift-check threshold (governance 9, 10).
8. Handoff clients who self-host: packaged QA build, not a pipeline promotion (hosting 7.2).
9. Reconcile with a dedicated Tink AI standard if one exists; none was found (governance 11).
10. Review OpenAPI v0 with one Drupal and one WordPress developer (plan, next steps).

## Phase 1 status (2026-12-03)

Built on `master`: core service (`core/`), Claude provider behind the LLM interface, sitemap crawler, `<ai-search>` widget (`widget/`), eval harness (`core/aisearch/evals`), Grafana dashboard and alert rules (`ops/`). Reviewed with `/simplify` and `/code-review high --fix`.

Phase 1 exit is **not** met yet:

- No eval run on real content: the eval set needs 50+ FR/EN queries written from the owner's local VIA Rail instance.
- The reranker is still the lexical stand-in (bge-reranker-v2-m3 is not approved), and the eval set has not been run with bge-m3 yet; relevance numbers from the stand-in are not representative, and kNN has no similarity floor yet.
- No paid Claude run yet (`ANTHROPIC_API_KEY` not set); answer quality, latency and cost are unmeasured.
- Widget not checked in a real browser or with a screen reader (WCAG 2.2 AA); dashboard and alert rules not loaded into Grafana/Prometheus (`promtool check rules`).
- Security review of prompt injection and unsafe widget output (Phase 1 exit criterion) not done.

Known defects left open by the code review (each needs a design choice):

- Tokens spent on an answer that times out or whose client disconnects are not counted against the daily budget or the cost metric (`core/aisearch/llm/claude.py`).
- Two overlapping writes of the same document id can leave stale chunks searchable (`core/aisearch/backends/elasticsearch.py`).
- Unhandled 500s reach the browser without CORS headers, so the widget cannot read them (`core/aisearch/api/problems.py`).
- After `index switch-alias`, an API node not restarted with the new `EMBEDDER` keeps writing old-model vectors into the new index, because each process checks the index model once (`core/aisearch/backends/elasticsearch.py`). Until fixed: stop writes and restart every node.
- The bge-m3 `model_version` does not include `EMBEDDER_MODEL` or its revision, so pointing it at other weights would mix vectors in one index (`core/aisearch/embedders/bge_m3.py`).
- bge-m3 search eval on the draft queries (not approved): fr recall@5 0.80, MRR@10 0.67; en recall@5 0.75 (target 0.85), MRR@10 0.67. The 10 English misses are FAQ pages outranked by blog and destination pages.
