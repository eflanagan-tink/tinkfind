# AI Search: Phase 0 documents

Index of the Phase 0 deliverables of `AI Search — Phased Delivery Plan.md` (the source of truth; where a document disagrees with the plan, the plan wins). Nothing here is approved: the plan's Phase 0 exit needs the tech lead's approval of the ADRs, a reviewed OpenAPI draft, a filled governance table, a committed eval set and agreed targets.

Status: **Proposed** (an ADR awaiting approval), **Draft** (written, open points remain), **Template** (format and process only, no real data yet).

## Deliverables mapped to the Phase 0 checklist

| Plan checklist item | Document | Status |
| --- | --- | --- |
| VIA Rail agreement to use content and search logs; logs reviewed for PII (Law 25) | No document. The log review process is in [eval/README.md](../eval/README.md); the agreement is an open decision (VIA Rail, below) | Not started |
| ADR: core service language and framework | [ADR-0001](adr/0001-core-service-language-and-framework.md): Python and FastAPI | Proposed |
| ADR: Elasticsearch as default index, one index per site, embedding model | [ADR-0002](adr/0002-search-index-and-embedding-model.md): Basic licence, fusion and rerank in the core, bge-m3 by default | Proposed |
| ADR: widget traffic through a plugin proxy | [ADR-0003](adr/0003-widget-traffic-through-plugin-proxy.md): unbuffered streaming, `X-End-User-IP` | Proposed |
| ADR: how the in-house LLM is exposed | [ADR-0004](adr/0004-in-house-llm-integration.md): decision framework; every fact about the LLM is `TBD` | Proposed (not approvable until the TBDs are filled) |
| OpenAPI v0 draft of the contract | [api/openapi.yaml](api/openapi.yaml) | Draft |
| Canonical document schema | [api/document-schema.md](api/document-schema.md) | Draft |
| LLM governance answers | [governance.md](governance.md) | Draft |
| Eval set v0: 50+ real FR and EN queries | [eval/README.md](../eval/README.md), [queries.jsonl](../eval/queries.jsonl), [queries.schema.json](../eval/queries.schema.json): 4 example rows, no real queries yet | Template |
| Targets per language | [targets.md](targets.md): targets `TBD (team)`, QA proposals alongside | Draft |
| Hosting plan | [hosting.md](hosting.md) | Draft |

## Proposals that the documents align on

These numbers appear in more than one document. Each is a proposal, not a decision.

| Item | Value | Where |
| --- | --- | --- |
| Per-tenant limits | search 300 req/min, answer 60 req/min | governance section 4, hosting section 4.1 |
| Per-visitor limits | search 30 req/min, answer 6 req/min, 100 answers/day | governance section 4 |
| Bulk upsert | 500 documents per batch, 16 MiB body, `body` up to 200,000 characters; 10 batches/min per tenant | openapi.yaml, document-schema.md, governance section 4 |
| Embeddings | bge-m3 default, 1,024 dimensions, confirmed on the eval set | ADR-0002, hosting section 4 |
| Answer latency (p95) | 3 s first token, 12 s complete; LLM wait timeouts above these (5 s, 20 s) | targets.md, governance section 5 |
| Retention | query log 90 days, aggregates 13 months, raw VIA Rail log export destroyed at sign-off | governance section 8, eval/README.md |
| End-user IP | `X-End-User-IP`, set by the plugin proxy, honoured only with a secret key | ADR-0003, openapi.yaml, governance section 4, hosting section 6.3 |

## Open decisions

Collected from the open points and `TBD`s of all documents, deduplicated. The source is in brackets.

### Tech lead

1. Name the `admin` role holders: two required, a third recommended (plan; governance 2, 11).
2. Approve ADR-0001 to ADR-0004. ADR-0004 first needs the LLM facts (see Team).
3. Confirm the core's supporting stores: Redis and a tenant and API-key store (MariaDB or a secured Elasticsearch system index) are not in the plan (hosting 4.2, 11).
4. Decide where embedding and rerank models run: in-process or as a separate inference service, and whether the reranker ships (ADR-0001, ADR-0002, hosting 4.4).
5. Pick a Python version (hosting 3, 11).
6. Review the OpenAPI proposals: no confirmation on `DELETE /v1/documents`, synchronous `PUT`, batch and size limits, the set of degraded `reason` values, whether `/v1/search` should expose rerank or vector degradation (openapi.yaml, governance 5).
7. Review the document schema points: taxonomy as labels or ids, whether `metadata` is returned in hits, regional locales, `url` limited to registered domains (document-schema).
8. Whether the service needs a DR stack in KO (hosting 2, 7, 11).
9. Whether to auto-switch a tenant to degraded mode at a higher burn multiple, for example 4x (governance 10).
10. Where latency and cost targets are asserted, QA or PP (plan Phase 1 exit versus hosting 7.2).

### Platform

1. GPU: does KO or IDS have a vSphere host with a GPU, and can the NVIDIA driver and CUDA packages be mirrored through Artifactory and Katello (hosting 4.4, 11).
2. Tracing: no backend is deployed, so the plan's "traces across plugin, core and LLM" needs a platform decision or rewording (hosting 8.4).
3. NetScaler: internal VIP for the plugin proxy hop, public CS only for the demo, no buffering or compression on event streams (ADR-0003, hosting 6.1).
4. Real client IP: the hop count per client stack on the plugin proxy side, and how the core sees the client address for public-key calls through NetScaler and Apache (ADR-0003, hosting 11).
5. Loki and Prometheus retention, where alert rules live, and an Alloy pipeline for FastAPI (governance 8, 10; hosting 8.3, 8.5).
6. Elasticsearch snapshot repository (NFS or object storage), off-host copy tooling and retention (hosting 10).
7. Key rotation cadence and secret delivery mechanism (hosting 9).
8. Host naming tokens, custom VM sizes beyond the presets, service user, and whether the pipeline library has a Python build and deploy shape (hosting 3, 7.1, 11).

### VIA Rail

1. Agreement to use their content and search logs, including retention and residency terms (plan; governance 7).
2. Log window (at least 90 days proposed) and export format (eval/README).
3. Booking and reservation number formats for the redaction patterns (governance 6, 11).
4. Confirmation of the final eval set (eval/README).
5. Who gives the PROD go for a shared core: the product owner, each affected client (hosting 7, 11).
6. Confirm query-log retention in the agreement (governance 8).

### Privacy and legal

1. Name the Privacy Officer, the PIA owner and template, the sub-processor list and the cross-border register; none is documented (governance 7, 11).
2. Confirm query-log retention of 90 days and the separate store; confirm the raw log export is destroyed at sign-off (governance 8; eval/README).
3. Name the privacy lead who signs off the PII review of the eval set (eval/README).
4. Whether the widget needs an AI disclosure and a human-review route for Quebec end users (governance 7, 11).
5. Procedure and executor for deletion on tenant offboarding and on a controller's request (governance 8).
6. Transfer assessment if the in-house LLM is hosted outside KO or IDS, and whether a third-party fallback LLM is allowed at all (ADR-0004, governance 7, 11).
7. Approved-AI-provider policy: none documented (governance 11).
8. Run the PIA before Phase 1 goes beyond synthetic traffic (governance 7).

### Team

1. Set the targets per language: recall@5, citation accuracy, p95 latency, cost per answer; decide whether MRR@10, refusal correctness and the two answer-latency splits gate or are report-only (targets.md).
2. Fix the latency measurement point and load profile (targets.md).
3. Find out the in-house LLM facts: endpoint and API shape, auth, context window, streaming, hosting location and operator, throughput, latency, FR and EN quality, cost model, structured output, version policy, retention (ADR-0004, hosting 5).
4. Dollar cost per answer and rate per token; daily token budget per tenant (governance 3, 4).
5. Confirm the embedding model on the eval set; amend ADR-0002 if multilingual-e5-large wins (ADR-0002).
6. Refusal rows: how many are synthetic (eval/README).
7. Whether a name-entity model joins the PII detector (governance 6).
8. Alert baseline and floor, drift-check threshold (governance 9, 10).
9. Handoff clients who self-host: packaged QA build, not a pipeline promotion (hosting 7.2).
10. Reconcile with a dedicated Tink AI standard if one exists; none was found (governance 11).
11. Review OpenAPI v0 with one Drupal and one WordPress developer (plan, next steps).
