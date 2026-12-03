# AI Search — Phased Delivery Plan

Nov 18, 2026 · @Emil

## Overview

We build AI search once, as a standalone multi-tenant service, then ship thin plugins per client stack — Drupal first, WordPress second, others on demand. All AI logic (indexing, retrieval, and organising and summarising results with our in-house LLM) lives in the core; plugins push content, display the search UI, and proxy the widget's queries to the core.

**Role of the LLM:** two jobs only: organise the search results (group and order them) and summarise the content of the top results, with citations. It never answers from its own knowledge.

**Delivery model:** delivered within client projects, not sold as a standalone product. Each project covers its site's onboarding, adapter work and running cost; the core stays shared across projects.

**Pilot:** VIA Rail (viarail.ca, Drupal 11, FR/EN) for Phases 1 and 2.

**Principles**

- **API first:** the versioned REST contract (OpenAPI) is the product; plugins are clients of it.
- **Thin adapters:** a plugin maps CMS content to one canonical document schema, and nothing more.
- **Works without a plugin:** a sitemap crawler lets us index and demo any site on day one.
- **Safe by default:** public content only, cited answers, keyword-search fallback when the LLM is unavailable, and API keys never reach the browser.
- **Bilingual from day one:** FR/EN stored per document and used as a search filter.

**In scope:** core service, embeddable search widget, shared PHP client, Drupal module, WordPress plugin.

**Out of scope for now:** private or role-based content, e-commerce catalog search, voice search.

**Roadmap at a glance**

&#91;embedded content: roadmap · 5 phases, 4 exit gates\]

Phases are sequenced by gates, not dates; durations get set once the team is confirmed.

## Target architecture

One core service owns indexing, retrieval and answers; every CMS talks to it through the same versioned API and embeds the same widget.

&#91;embedded content: target architecture · plugins, API, core, index, LLM\]

Plugins and the crawler push content; the widget sends queries through the plugin's proxy routes, which add the API key server-side. Everything AI-related stays behind the API.

**API contract (v1)**

| Endpoint | Purpose | Caller |
| --- | --- | --- |
| `PUT /v1/documents/{id}` | Add or update one document | Plugin (on save) |
| `DELETE /v1/documents/{id}` | Remove one document | Plugin (on delete/unpublish) |
| `DELETE /v1/documents` | Remove all of the site's documents, optionally by `type` or `locale` | Plugin (clear index) |
| `POST /v1/documents:bulk` | Batch upsert for full reindex; each batch carries a `generation` marker | Plugin CLI, crawler |
| `POST /v1/reindex/{generation}:complete` | End a full reindex: delete documents not refreshed in this generation | Plugin CLI, crawler |
| `POST /v1/search` | Ranked results (hybrid keyword + vector) | Plugin proxy (for the widget) |
| `POST /v1/answer` | Organised results and a summary of their content with cited sources, streamed (SSE); the widget reads the stream with `fetch`, because `EventSource` can't send a POST | Plugin proxy (for the widget) |
| `GET /v1/health` | Liveness and dependency status | Monitoring |

**Canonical document schema:** `id`, `url`, `title`, `body` (cleaned text), `locale`, `type`, `taxonomy`, `access`, `updated_at`, `metadata`. The `id` is `{entity_id}:{locale}`, so each translation is its own document. Every plugin's main job is mapping its content model to this shape.

**Building blocks**

- **Core service:** ingestion pipeline (clean → chunk → embed with our own model → index), hybrid retrieval + rerank, result organisation and summaries behind an LLM provider interface.
- **Search index:** Elasticsearch by default (self-hosted, Basic licence): BM25 and dense\_vector kNN in one engine, one index per site behind an alias, one document per chunk, each chunk tagged with its embedding model version. Changing models means re-embedding a site into a new index and switching the alias. BM25 and kNN are queried separately; fusion (RRF) and reranking run in the core, not in Elasticsearch.
- **Tenancy:** each site has its own index; one secret API key per site, held server-side by the plugin and never sent to the browser. Plugin-less sites use a search-only public key limited to the site's domains.
- **`<ai-search>` web component:** framework-agnostic UI that plugins embed instead of rebuilding. It calls the plugin's proxy routes, never the core directly (except plugin-less sites). Answers are shown as sanitized, restricted markdown, with links only to indexed URLs.
- **Shared PHP client:** generated from the OpenAPI spec, reused by Drupal, WordPress, Craft and Magento adapters. Includes streaming the answer through to the proxy routes.
- **Sitemap crawler:** indexes any site without a plugin, for demos and as a fallback.

**Pluggable interfaces (designed in Phase 1)**

| Interface | Role | First implementation | Later (on demand) |
| --- | --- | --- | --- |
| `IndexBackend` | Where our chunks and vectors live: `upsert`, `delete`, `search`, `health` | Elasticsearch | OpenSearch, Solr 9+, pgvector |
| `SourceConnector` | Where content comes from, mapped to the canonical schema | CMS plugin push, sitemap crawler | Existing Solr index, existing Elasticsearch/OpenSearch index |

Every backend and connector must pass the same eval set before it is supported, so answer quality does not depend on the client's stack.

## Phase 0 — Foundations and governance

Goal: lock the decisions that are expensive to change later, before any code is written.

**Deliverables**

- [ ] VIA Rail agreement to use their content and search query logs for the eval set; logs reviewed for personal information before use (Law 25). Update 2026-12-03 (project owner): a local instance of the VIA Rail site, provided by the owner, replaces the agreement for development; the eval set is built from that instance's content, with queries written from the content and approved by the owner. The agreement, the search-log collection and the PII log review stay as a later step if logs become available.
- [ ] ADR: core service language and framework (e.g. Python/FastAPI vs Node/Fastify)
- [ ] ADR: Elasticsearch as default index (self-hosted, Basic licence: fusion and rerank in the core, no ELSER or inference endpoints), one index per site behind an alias, and choice of embedding model
- [ ] ADR: widget traffic through a plugin proxy: proxy routes, streamed answers passed through without buffering (PHP-FPM, Apache, Varnish), end-user IP forwarded for per-visitor rate limits
- [ ] ADR: how the in-house LLM is exposed (endpoint, auth, context window, streaming support, hosting location) and whether it does the two jobs (organising and summarising results) well enough in FR and EN, measured on the eval set
- [ ] OpenAPI v0 draft of the contract and the canonical document schema
- [ ] LLM governance answers per Tink AI standards: approvers, cost SLO per request, rate limits per tenant and per visitor, fallback behaviour, PII redaction, data residency (Law 25); approvals follow the `admin` role rules under Decisions
- [ ] Eval set v0: 50+ queries with expected documents, FR and EN, written from the content of the local VIA Rail instance and approved by the project owner (search logs added later if they become available)
- [ ] Targets per language: recall@5, answer citation accuracy, p95 latency, cost per answer (numbers set by the team)
- [ ] Hosting plan: Rocky Linux VM, CI/CD in Jenkins, INT → QA → PP → PROD path

**Exit criteria:** VIA Rail agreement in place, ADRs approved by the tech lead, OpenAPI draft reviewed, governance table filled in, eval set committed to the repo, targets agreed.

## Phase 1 — Standalone core MVP

Goal: a working AI search on VIA Rail's content in QA, with no CMS plugin, indexed by the crawler.

**Deliverables**

- [ ] Ingestion pipeline: HTML cleaning, chunking, embeddings, upsert and delete by document id (all chunks of a page replaced on update), behind the IndexBackend and SourceConnector interfaces; full reindex by generation (documents not refreshed are deleted) and `DELETE /v1/documents`
- [ ] Hybrid retrieval on Elasticsearch: BM25 and kNN queried separately, fused (RRF) and reranked in the core, on the site's own index, filtered by `locale`
- [ ] `/v1/answer`: the in-house LLM organises the results and summarises their content, grounded in the indexed pages only, streamed, with cited source URLs
- [ ] Degraded mode: plain ranked results when the LLM is down, slow or over budget
- [ ] Tenants and API keys, rate limiting per site and per visitor; search-only public key for the plugin-less demo site
- [ ] Sitemap crawler feeding `/v1/documents:bulk`
- [ ] `<ai-search>` web component (results list + answer panel, FR/EN, accessible to WCAG 2.2 AA), answers rendered as sanitized, restricted markdown with citation links only to URLs in the site's index, answer stream read with `fetch`
- [ ] Observability: logs, latency, tokens and cost per request in Grafana
- [ ] Eval harness running the Phase 0 query set in CI

**Exit criteria:** demo site live in QA; eval set meets the Phase 0 targets; p95 latency and cost per answer within the Phase 0 targets; security review covers prompt injection and unsafe output in the widget.

## Phase 2 — Drupal module

Goal: a Drupal site keeps the index in sync automatically and shows the AI search, with no custom code per client.

**Deliverables**

- [ ] Shared PHP client generated from the OpenAPI spec (Composer package)
- [ ] Search API backend plugin (indexItems, deleteItems, deleteAllIndexItems, search) calling the core through the PHP client; `deleteAllIndexItems` maps to `DELETE /v1/documents`, and full reindex uses a generation; Search API handles tracking, queue and reindex, and runs alongside an existing Solr index
- [ ] Field mapping through the Search API index configuration: which content types and fields feed `title`, `body`, `taxonomy`; each translation is sent as its own document (`{entity_id}:{locale}`)
- [ ] Only published, anonymous-accessible content is sent; unpublish triggers a delete; enforced with Search API's "Entity status" and "Content access" processors
- [ ] Full reindex through Search API's existing Drush commands and UI
- [ ] Settings form: endpoint, API key (stored outside config export), enabled languages
- [ ] Block that renders the `<ai-search>` widget
- [ ] Proxy routes for search and answer that add the API key server-side and stream answers without buffering; routes bypass page cache and Varnish
- [ ] Integration tests against a stub of the core API; coding standards and SonarQube clean

**Exit criteria:** module installed on VIA Rail (Drupal 11) in PP; reindex and live sync verified; no unpublished content found in the index; unpublishing a page deletes it from the core (tested, not assumed); answers stream through the proxy without buffering.

## Phase 3 — API v1 freeze and WordPress plugin

Goal: freeze the contract learned from Drupal, then prove the "thin adapter" model on a second stack.

**Deliverables**

- [ ] API v1 frozen: changes after this are additive only; breaking changes go to v2
- [ ] Changelog and SemVer for the core, the PHP client and each plugin
- [ ] WordPress plugin: `save_post` / `delete_post` / status-change hooks via Action Scheduler
- [ ] Post type and custom field mapping (including ACF); each translation (WPML/Polylang) is its own document
- [ ] WP-CLI command for full reindex
- [ ] Settings page, Gutenberg block and shortcode for the widget
- [ ] REST proxy routes, same contract as the Drupal ones

**Exit criteria:** plugin live on a pilot WordPress site; the plugin needed no core changes (if it did, the contract is not yet stable).

## Phase 4 — More CMS adapters and client readiness

Goal: add stacks only when a client needs them, and make delivery repeatable and supportable across client projects.

**Candidate adapters (by client demand)**

| Stack | Sync mechanism | Reuses PHP client |
| --- | --- | --- |
| Craft CMS | Element save/delete events + queue jobs | Yes |
| Magento / Adobe Commerce | Indexer + cron | Yes |
| Headless (Next.js) | Webhooks from the CMS + widget in React; widget queries go through a Next.js route handler proxy | No (JS client) |
| Site with an existing Solr index | Solr source connector (cursorMark paging, poll on a changed date) | n/a |
| Site with an existing Elasticsearch/OpenSearch index | Elasticsearch source connector (search\_after / point in time) | n/a |
| Any other site | Sitemap crawler on a schedule | n/a |

Source connectors need the full text stored in the source index and status/access fields present; deletions are caught by a periodic full comparison. Extra IndexBackend implementations (OpenSearch, Solr 9+) are added only when a client requires them.

**Exit criteria (per adapter):** passes the shared eval set and the unpublished-content index audit.

**Client readiness**

- [ ] Plugin template / checklist so a new adapter is a known-size job
- [ ] Per-client onboarding: tenant creation, eval set for their content, relevance tuning
- [ ] Per-project estimate template: onboarding, adapter work and running cost per site
- [ ] Admin dashboard: top queries, no-result queries, answer feedback, cost per site
- [ ] Support runbook and incident severity rules for the service
- [ ] Optional: role-based (non-public) content with server-side access filtering

## Cross-cutting concerns

These apply in every phase and are checked at each exit gate.

| Area | What we commit to |
| --- | --- |
| Security | Indexed content treated as untrusted (OWASP LLM01 prompt injection); answers grounded in cited sources only; API keys per site, rotated, kept server-side; widget traffic goes through the plugin proxy; LLM output treated as untrusted (OWASP LLM05): sanitized markdown, links only to indexed URLs |
| Access | Public content only until Phase 4; any access filtering done server-side, never in the widget |
| Privacy | No PII in prompts or logs; data stays on our hosting (Law 25 / PIPEDA); retention policy for query logs |
| Cost | Token and request limits per site and per visitor; alert at 2× normal burn over 1 hour |
| Caching | Proxy routes for search and answers bypass Varnish and page cache and stream without buffering |
| Observability | Latency, error rate, tokens, cost per request and no-result rate in Grafana; traces across plugin → core → LLM |
| Quality | Eval suite in CI before every deploy; weekly drift check in production; prompts versioned; every change signed off by an `admin` other than its author |
| Testing | Contract tests between plugins and the OpenAPI spec; integration tests on the core; WCAG 2.2 AA on the widget |

## Risks, open questions and next steps

**Risks**

| Risk | Impact | Mitigation |
| --- | --- | --- |
| In-house LLM quality or latency not good enough for answers | Poor answers, slow UI | Ship search results first; answers behind a flag; provider interface allows a fallback model |
| Unpublished or private content leaks into results | Client trust, legal exposure | Plugins send public content only; delete on unpublish; stale documents purged by reindex generations; one index per site; index audit in each exit gate |
| Contract changes after Drupal break later plugins | Rework per stack | Freeze v1 in Phase 3; contract tests in CI |
| LLM cost grows with traffic | Budget overrun | Per-site limits, caching of frequent queries, right-sized models |
| Proxy buffers streamed answers | Answers appear all at once, slow UI | Disable buffering in PHP-FPM, Apache and Varnish for proxy routes; tested in Phase 2 exit |
| Elasticsearch hybrid features (RRF, linear retrievers) need an Enterprise licence | Blocked or costly hybrid search | Fuse and rerank in the core on the Basic licence; IndexBackend interface keeps OpenSearch as a swap option |

**Decisions**

- **Pilot:** VIA Rail for Phases 1 and 2. The site runs Drupal 11 (checked on its response headers), so the Phase 2 module targets it directly.
- **In-house LLM:** its capabilities (context window, streaming, FR quality, hosting location) are not known yet; the Phase 0 LLM ADR finds them out. Its role is fixed: organise results and summarise their content.
- **Delivery:** per client project, not a standalone product.
- **Ownership and approvals:** an `admin` role owns the service and makes and approves changes to prompts and production settings. Every approval is signed (who, date, prompt or config version) and recorded with the change; an admin never approves their own change, so at least two people hold the role. Interim rule (project owner, 2026-12-03): there is one admin for now, the project owner, so the "never approve your own change" rule cannot apply. This is an accepted, temporary deviation that ends when a second admin is named; until then the project owner approves.

**Next steps**

- [ ] Write 50+ FR and EN eval queries from the local VIA Rail instance's content, for the project owner to approve
- [ ] Name at least two people for the `admin` role
- [ ] Write the four Phase 0 ADRs
- [ ] Draft OpenAPI v0 and review it with one Drupal and one WordPress developer

## Sources

- [Elastic forum: RRF and linear retrievers require an Enterprise licence](https://discuss.elastic.co/t/use-of-retrievers-in-the-search-api/379145)
- [RRF on free Elasticsearch: licensing and workarounds](https://dev.to/u11d/reciprocal-rank-fusion-on-free-elasticsearch-licensing-workarounds-and-the-opensearch-alternative-56jk)
- [Drupal AI Search module (Search API backend for vector databases)](https://www.drupal.org/project/ai_search)
