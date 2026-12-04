# AI Search: LLM governance table

Status: DRAFT for Phase 0 review. Date: 2026-12-03. Source: `AI Search — Phased Delivery Plan.md` (Phase 0 deliverable "LLM governance answers", Cross-cutting concerns, Decisions).

This table is an exit criterion of Phase 0 ("governance table filled in"). It is not final until every `TBD` is resolved and the approvers below have signed.

## How to read this document

| Marker | Meaning |
| --- | --- |
| **Standard** | Taken from a Tink standard (skill) or from the delivery plan. Not up for debate in this document. |
| **Proposal** | A value or design proposed by DevOps with the reasoning given. To be confirmed or changed by the tech lead and the `admin` role. Calibrate on VIA Rail traffic and the eval set before PROD. |
| **TBD** | A business or legal decision. No value is proposed, or only the decision's inputs are listed. |
| **Assumption** | Not confirmed from Tink's standards. Verify before relying on it. |

Scope of the LLM: two jobs only, organising the search results and summarising the top results with citations. It never answers from its own knowledge (plan, Overview). Everything below governs those two jobs, and the retrieval path around them.

## 1. Governance table

| # | Area | Rule or value | Status | Owner |
| --- | --- | --- | --- | --- |
| 1 | Approvers | `admin` role. Interim: one admin, the project owner (decided 2026-12-03). The standard of at least two named people is not met until a second admin is named; a third is recommended after that. See section 2. | Standard (two people), accepted temporary deviation (one admin); Proposal (third) | Project owner (interim), then tech lead names the others |
| 2 | Approvals | Every change to a prompt or to a production setting is signed: who, date, prompt or config version. Recorded with the change. An admin never approves their own change, except under the interim one-admin deviation in section 2 (the project owner approves until a second admin is named). | Standard; accepted temporary deviation | `admin` role |
| 3 | Cost SLO per request | Token budget per answer and a cost-per-answer target, see section 3. Dollar target: `TBD`. | Proposal (token caps); TBD (dollar value) | Tech lead and product owner |
| 4 | Rate limits per tenant | Search 300 req/min, answer 60 req/min, plus a daily token budget per tenant. See section 4. | Proposal | `admin` role |
| 5 | Rate limits per visitor | Search 30 req/min, answer 6 req/min, 100 answers/day, keyed on the end-user IP forwarded in `X-End-User-IP`. See section 4. | Proposal | `admin` role |
| 6 | Fallback behaviour | Plain ranked results (degraded mode) when the LLM is down, slow or over budget; staged degradation for the other dependencies. See section 5. | Standard (degraded mode); Proposal (triggers and thresholds) | Core service owner |
| 7 | PII redaction, prompts | Redact the visitor's query before it enters a prompt, a cache key, or any log. Fail closed. See section 6. | Standard (rule); Proposal (mechanism) | Core service owner |
| 8 | PII redaction, logs | No PII in logs, metric labels or trace attributes. Log IDs, hashes and counts. Redact at the logger. | Standard | Core service owner |
| 9 | Data residency | Production target: all components on Tink hosting in the Quebec datacenters (KO, IDS), no third-party embedding API. Interim exception (decided 2026-12-03): the LLM is Claude through the Anthropic API, processed outside Canada, acceptable for local development and QA on public content with queries redacted for PII before sending. Production use for a client needs the privacy sign-off (open decision). See section 7. | Standard (plan: data stays on our hosting); accepted interim exception (dev and QA); TBD (production sign-off, privacy officer, PIA) | Project owner, Tech lead, Privacy Officer |
| 10 | Query-log retention | Redacted query text 90 days; aggregates without visitor identifiers 13 months. See section 8. | Proposal; TBD (confirmation by the Privacy Officer and VIA Rail) | Privacy Officer, `admin` role |
| 11 | Prompt versioning | Prompts are files in Git, versioned, shipped inside the build artifact, and logged per request. See section 9. | Standard (plan: prompts versioned, admin sign-off); Proposal (mechanics) | Core service owner |
| 12 | Cost alert | Alert at 2x normal burn over 1 hour. See section 10. | Standard (threshold); Proposal (definition of "normal") | Core service owner, on-call |

## 2. Approvers and signed approvals

Source: plan, Decisions ("Ownership and approvals") and Cross-cutting "Quality".

**Role.** The `admin` role owns the service and makes and approves changes to prompts and production settings. The standard is at least two people.

**Interim: one admin.** Decided by the project owner, 2026-12-03. There is one admin for now, the project owner. The rule "an admin never approves their own change" cannot apply with one admin, so it is recorded here as an **accepted, temporary deviation that ends when a second admin is named**. Until then the project owner approves every change, including the ones they author, and each approval is still signed and recorded as below, with the author and approver fields showing the same person. The record is what keeps the deviation visible and auditable. When a second admin is named, the rule applies again from that date and the pipeline check below is switched on.

**Admin account and bootstrap.** Decided by the project owner, 2026-12-03. Local development seeds an account `admin` / `admin`. Every other environment (QA, PP, PROD) must refuse to start while the admin password is the default or unset; the password is set at bootstrap from a secret (Vault, hosting.md section 9). The local default must never reach a hosted environment, and the start-up refusal is tested.

**What needs an approval** (proposal for the scope of "production settings"):

- any prompt file (organise, summarise, system prompt, refusal text);
- the LLM endpoint, model identifier and model version;
- the embedding and reranker model versions (these also trigger a reindex);
- rate limits, token caps, timeouts and fallback thresholds (sections 3 to 5);
- the answers-behind-a-flag setting per site;
- redaction rules and retention values (sections 6 and 8).

**Signed approval record** (proposal for the format; the content is the plan's requirement):

```yaml
approval:
  subject: prompt answer-summarise@1.3.0     # or: config <repo>@<git sha>
  change_ref: <ticket key and PR link>
  author: <admin or developer who made the change>
  approver: <admin; never the author once a second admin exists (interim: the project owner)>
  date: <ISO 8601, UTC>
  version: <prompt version or git sha of the approved config>
  eval_run: <link to the eval suite run on this exact version>
  decision: approved | rejected
  notes: <free text, no PII>
```

**Mechanics (proposal):**

- The approval is a pull-request approval by an `admin`, plus a signed Git tag (`git tag -s`, per Tink's signed release tags) on the approved commit, made by the approver. The tag name carries the version. The record above is committed with the change so it travels with it.
- The pipeline checks that the approver is an `admin`, that the tag signature verifies and, once a second admin is named, that the approver is not the commit author. While there is one admin the self-approval check is off by configuration, and the deviation is stated in the record. A missing record fails the build. A named-env gate silently passes a build with no statuses, so the check must fail when the record is absent, not skip.
- Pipeline-repo config changes keep their own rule (a designated maintainer approves, added as reviewer at creation). That is in addition to the `admin` approval, not instead of it.
- Once a second admin exists, an admin who authored a change cannot approve it even when no other admin is available. Emergency exception: redeploying the previous, already-approved version (rollback) needs no new approval. A forward change waits for another admin. This is why a third named admin is recommended.
- Approver changes (who holds `admin`) are themselves recorded and approved by the tech lead (interim: the project owner).

## 3. Cost SLO per request

Cost is tokens times a unit rate. With the interim provider (Claude Opus 5.5, ADR-0004) the rate is the published price: $4 per million input tokens and $20 per million output tokens. With a self-hosted in-house LLM the rate would be the amortised hosting cost per token, unknown until that LLM is accessible. So the SLO has a fixed part (tokens, which we can set now) and a derived part (dollars).

| Item | Value | Status |
| --- | --- | --- |
| Max input tokens per answer (prompt, instructions, retrieved chunks) | 6,000 (8 chunks of about 256 tokens, the planning chunk size in hosting.md section 4.4, is about 2,000 tokens, which leaves room for instructions and longer chunks; revisit when chunk size and the LLM context window are known) | Proposal |
| Max output tokens per answer | 4,096 (`max_tokens`), with the visible summary limited to about 150 words by the prompt, not by the cap. With Claude, thinking tokens are billed and counted as output and cannot be disabled on Opus 5.5 (effort `low` limits them), so a cap of 500 would be exhausted by thinking alone and truncate or reject answers. The cap is a hard ceiling; the prompt, the effort setting and the measured tokens per answer on the eval set decide the real output. | Proposal, to be confirmed by the owner (was 500) |
| Chunks sent to the LLM | Top 8 after rerank | Proposal |
| Hard enforcement | The core truncates or refuses at the cap. It never trusts the LLM to stop. | Proposal |
| Cost per answer (target and ceiling) | Target `TBD` in the Phase 0 targets ("cost per answer, numbers set by the team"). `targets.md` proposes a ceiling of 2x the median measured in the LLM ADR. Worst case at the caps with Opus 5.5: 6,000 x $4 / 1M + 4,096 x $20 / 1M = $0.024 + $0.082 = about $0.106 per answer (with the earlier 500-token cap it was about $0.034). The typical answer is far lower, because the prompt keeps the summary short and effort is `low`, and is measured, not assumed. | TBD (target); Standard (price list) |
| Cost per search-only request | Tracked separately (CPU and GPU time for embedding and rerank, no LLM tokens) | Proposal |
| Measurement | `cost_per_request = tokens_in x rate_in + tokens_out x rate_out`, computed from the token counters. Rates are config (approved, section 2): $4 and $20 per million tokens for Opus 5.5 today, replaced by the in-house rate if that provider is used. | Proposal |
| Levers | Cache frequent queries (key includes locale, index generation and prompt version, short TTL, invalidated on every write to the site), right-size the model, tighten caps. | Proposal |

The cost per answer is measured on the eval set at each gate (hosting.md) and is part of the exit criteria of Phase 1.

## 4. Rate limits

All limits return `429` as an RFC 9457 Problem Details body with `Retry-After`. Counters live in a shared store so both API nodes agree (hosting.md, Redis; assumption). Every number below is a starting value to calibrate on VIA Rail's real traffic during Phase 1.

| Scope | Endpoint | Limit | Status |
| --- | --- | --- | --- |
| Per tenant (site API key) | `POST /v1/search` | 300 requests/min | Proposal |
| Per tenant | `POST /v1/answer` | 60 requests/min | Proposal |
| Per tenant | LLM tokens | Daily budget `TBD` per site, derived from the cost target and the project's running-cost line | TBD |
| Per tenant | Ingestion (`documents:bulk`) | Separate limit on batch size and rate so a full reindex cannot starve queries: 10 batches/min, 500 documents per batch (the openapi.yaml batch limit; a body over 16 MiB is refused with 413) | Proposal |
| Per visitor | `POST /v1/search` | 30 requests/min | Proposal |
| Per visitor | `POST /v1/answer` | 6 requests/min and 100/day | Proposal |
| Per visitor, plugin-less sites (public key) | both | Same as above, plus the key is valid only for the site's domains (plan: Tenancy) | Standard (domain limit); Proposal (numbers) |

Visitor identity:

- The visitor is the end-user IP forwarded by the plugin proxy in the dedicated `X-End-User-IP` header (ADR-0003, openapi.yaml; the plan: "end-user IP forwarded for per-visitor rate limits"). The core honours the header only on a request authenticated with a valid tenant secret key. On a public-key request it ignores the header and uses the socket address.
- Hop counting happens on the proxy side, not in the core. The plugin proxy works out the real client on the CMS side from the platform's trusted `X-Forwarded-For` handling (NetScaler and Varnish append to it, so the client is not simply the leftmost or rightmost entry), using a configured hop count per client stack (platform-standards), and sets `X-End-User-IP`. It never relays an `X-End-User-IP` sent by the browser. The hop count is verified at PP per client stack.
- The IP is personal information. The limiter stores a salted hash with a daily-rotating salt, never the raw IP, and the key expires with the window. The hash is not written to logs or metric labels.
- Over-limit visitors get the degraded path where possible: a visitor over the answer limit still gets plain search results (the search limit is separate), with the reason in the response.

## 5. Fallback behaviour

Plan principles: keyword-search fallback when the LLM is unavailable; degraded mode returns plain ranked results when the LLM is down, slow or over budget. The LLM never answers without retrieved sources.

| Failure | Behaviour | Response signal | Status |
| --- | --- | --- | --- |
| LLM down (connection error, 5xx, breaker open) | Return ranked results from hybrid retrieval and rerank, no summary and no grouping | `degraded: true` on the `results` and `done` events, `reason: llm_unavailable` on `done` (openapi.yaml); `degraded_reason` is the metric label | Standard (behaviour); Proposal (signal names) |
| LLM slow | Time to first token over 5 s, or total over 20 s: stop waiting and send the ranked results. Timeouts documented per call, below the user-facing deadline, and above the p95 targets in `targets.md` (proposals: 3 s first token, 12 s complete), otherwise more than 5 percent of answers would degrade by design. The local-only `claude-code` provider (owner's Claude Code CLI, `APP_ENV=local`) has its own looser timeouts, 15 s first token and 45 s total (`LLM_CLAUDE_CODE_*_TIMEOUT_SECONDS`), because the CLI start-up adds about a second; measured 1.2 to 1.9 s to first token, 1.9 to 3.2 s complete. | `llm_timeout` | Proposal (values; revisit after the LLM ADR measures latency) |
| Over budget (tenant or visitor token cap, daily budget) | Ranked results only | `budget_exceeded` | Standard (behaviour); Proposal (reason) |
| Circuit breaker | Opens after 5 failures in 30 s, half-open probe every 15 s, one breaker metric per dependency. Retries only on idempotent calls, with backoff and jitter, bounded. | `llm_unavailable` | Proposal |
| LLM output fails validation (no citations, citation to a URL not in the site's index, malformed markdown) | Discard the generated text, return ranked results. Never show unvalidated model output. | `output_rejected` | Proposal (follows plan: links only to indexed URLs, LLM05) |
| Reranker down | Use the fused (RRF) order without rerank | `rerank_unavailable` | Proposal |
| Embedding service down | Query-time: BM25 only. Indexing: jobs queue and retry, no partial documents. | `vector_unavailable` | Proposal |
| Elasticsearch down | `503` Problem Details, widget shows a plain message. No LLM-only answer, ever. | none | Standard (grounded only) |
| Answers disabled for a site | Same as LLM down, by flag (plan risk table: answers behind a flag) | `answers_disabled` | Standard |
| Redaction step fails | Drop query text from logs (hash only) and serve ranked results, no LLM call | `redaction_error` | Proposal |

Signal names. In `/v1/answer` the signal is the `degraded` flag (on `results` and `done`) plus the `reason` field of the `done` event, as in `openapi.yaml`; the `reason` values `llm_unavailable`, `llm_timeout`, `budget_exceeded`, `output_rejected`, `answers_disabled` and `redaction_error` are in its enum. `rerank_unavailable` and `vector_unavailable` affect `/v1/search` too, which has no degraded field in the v0 contract, so they are metric and log values only for now (whether `/v1/search` should expose them: open point). `degraded_reason` is the metric label carrying the same values (hosting.md section 8.3).

Degraded responses are counted (section 10 and hosting.md observability) and a sustained degraded rate is an alert, so that a silent permanent fallback is noticed.

## 6. PII redaction

Principle: no PII in prompts or logs (plan, Privacy). Visitors type free text into a search box, so queries can contain names, email addresses, phone numbers, booking or card numbers. Indexed content is public by design and is not redacted, but it is logged by document ID only.

| Surface | Rule | Status |
| --- | --- | --- |
| Query before the LLM | Redact the visitor's query before building the prompt and before it is sent to any provider; with Claude this is the control for data leaving Canada (section 7). The prompt uses a placeholder (for example `[EMAIL]`). Retrieval may use the redacted form so the placeholder never matches content. | Proposal |
| Detector | Pattern-based first (email, phone, payment card with Luhn check, postal code, government ID formats), plus client-specific patterns (VIA Rail booking or reservation number format: `TBD`, from VIA Rail). Whether to add a name-entity model: `TBD`, decided by what the eval set shows. | Proposal; TBD (client formats, NER) |
| Fail mode | Fail closed (section 5, `redaction_error`). | Proposal |
| Application logs | Structured logs carry `timestamp`, `level`, `message`, `request_id`, `service_name`. They carry tenant ID, document IDs, token counts, `prompt_version`, `locale`, durations. They do not carry query text, prompts or completions. | Standard (no PII in logs; log IDs) |
| Query log | A separate store (section 8) holds the redacted query text only, with tenant, locale, result count, timestamp, and no visitor identifier and no raw IP. | Proposal |
| Prompt and completion capture | Off in INT, QA, PP, PROD by default. A time-boxed debug capture is allowed only on synthetic eval traffic, in INT or QA, approved as a production setting (section 2) and never in PROD. | Proposal |
| Metric labels, trace attributes | No query text, no IDs of visitors, no request IDs in metric labels (RED metrics stay bounded). No prompt text in span attributes. | Standard |
| Error trackers, dashboards, alert payloads | Opaque IDs only. | Standard |
| Eval set | Current method: queries written from the content of a local VIA Rail instance, no personal data, approved by the project owner. If search logs become available later, they are reviewed for personal information before use and the set is committed only after review (Law 25). | Standard |
| Redact where | At the logger and at the prompt builder, not downstream in Loki. | Standard |

## 7. Data residency (Law 25 and PIPEDA)

Plan: data stays on our hosting (Law 25 / PIPEDA). Tink is typically the processor and the client the controller (tink-engineering privacy defaults). Article numbers and deadlines are not quoted here: the wiki's Law 25 page is a scaffold and they are unverified.

| Item | Position | Status |
| --- | --- | --- |
| Where the service runs | Tink-hosted Rocky Linux VMs in KO (Boucherville) and IDS (Ile-des-Soeurs), both in Quebec. INT and QA in KO, PP and PROD in IDS (hosting.md). | Standard (datacenter split) |
| Embeddings and reranker | Self-hosted open models on those VMs (in development, local stand-ins, ADR-0002). No text leaves Tink hosting for embedding. | Standard (plan) |
| Interim LLM: Claude through the Anthropic API | Decided by the project owner, 2026-12-03. Search queries and page excerpts are sent to Anthropic's API and processed outside Canada. Acceptable for local development and QA on public content. Queries are redacted for PII before sending (section 6). Production use for a client needs the privacy sign-off first; it is an open decision. | Accepted interim exception (dev and QA); TBD (production sign-off) |
| In-house LLM | Not accessible yet. Hosting location is unknown until it is. If it is not in KO or IDS, personal information (even redacted queries) flowing to it is a transfer outside Quebec and needs a transfer assessment first. Block production go-live until the ADR states the location. | TBD |
| Other external LLM or SaaS APIs | None beyond the interim exception above. Any further provider behind the provider interface (plan risk table) must meet the residency rule or have its own sign-off. | Standard |
| Backups and snapshots | Stay within Tink's Quebec datacenters, copied to the opposite datacenter only (hosting.md). | Proposal |
| PIA | A privacy impact assessment before deploying a system that processes personal information. Query text can contain it, so the PIA is required before Phase 1 goes beyond synthetic traffic. | Standard (rule); TBD (owner, template) |
| Privacy Officer, PIA template, sub-processor list, cross-border register | Not documented in Tink's standards. Report as gaps. | TBD |
| Notice to visitors | The widget labels generated summaries as AI-generated and says what is logged. A human-review route for Quebec end users where an AI feature is shown: scaffold says it applies; confirm with legal. | Assumption; TBD |
| Breach | Query-log or tenant-key exposure follows the incident-standards Law 25 breach path in parallel with the operational fix; the client (controller) is brought in at once. | Standard |
| VIA Rail agreement | The plan's Phase 0 item (agreement to use their content and search logs). For development a local instance of the site provided by the project owner replaces it (decided 2026-12-03). The agreement stays needed for logs, and for any production use. Its retention and residency terms override this document where stricter. | Standard (plan); interim replacement |
| ISO 27001 | Does not satisfy Law 25. This table is not an ISO artefact on its own. | Standard |

## 8. Query-log retention

Two different things get called "logs" and have different retention. Mixing them is the main trap.

| Store | Content | Retention | Status |
| --- | --- | --- | --- |
| Operational application logs (Loki) | Request IDs, tenant ID, status, durations, token counts, `prompt_version`. No query text. | At least 12 months (ISO 27001 operational-log minimum; logging without a retention policy is an A.8.15 finding). Loki's actual retention is not documented: confirm it with the platform team. | Standard (minimum); Assumption (current Loki retention) |
| Query log (separate store, redacted text) | Redacted query text, tenant, locale, result count, timestamp. No visitor identifier. | 90 days. | Proposal; TBD (Privacy Officer, VIA Rail agreement) |
| Aggregates | Top queries, no-result queries, answer feedback, cost per site (Phase 4 dashboard). No visitor identifier. | 13 months (covers year-over-year comparison). | Proposal |
| Raw VIA Rail log export (eval collection; only if logs become available, none for now) | Search terms and locale only, held in an access-restricted location on Tink hosting, never committed. | Destroyed once the eval set is signed off, date recorded (`eval/README.md`). Any longer period needs the Privacy Officer and the VIA Rail agreement: `TBD`. | Proposal; TBD |
| Eval-set copies | Only after PII review, committed to the repo, kept as long as the set is used. | Life of the set | Standard (review) |
| Cache entries | Keyed on a hash of the redacted query. | Short TTL (30 s to 2 min for search, longer for answers is a decision) | Standard (search TTL); Proposal |

Also:

- The 90 days is a proposal. It balances debugging, the weekly drift check and the eval set refresh against data minimisation. Shorter is safer for privacy.
- The query log is a separate store specifically so that the 12-month operational minimum is not read as a 12-month query-text retention.
- Deletion on tenant offboarding and on a controller's request (TBD: the procedure and who executes it).
- Retention is enforced by the store (ILM or Loki retention), with evidence of the setting kept as ISO 27001 evidence (A.8.15).

## 9. Prompt versioning

Plan: prompts versioned; every change signed off by an `admin` other than its author; eval suite in CI before every deploy.

| Rule | Detail | Status |
| --- | --- | --- |
| Prompts are code | Each prompt is a file in the core's Git repo with an id and a SemVer version in its header (for example `answer-organise@1.3.0`). No prompt is edited at runtime or in a database. | Proposal |
| Ships in the artifact | Prompt files are inside the build artifact, so the same artifact (and the same prompts) is promoted INT, QA, PP, PROD (build once). Per-environment prompt differences are not allowed. | Standard (build once) |
| Traceable per request | Every request log and trace records `prompt_version` and the model identifier, so any answer can be tied to the exact prompt and model. | Proposal |
| Change path | Topic branch per ticket, PR, eval suite run on the PR (prompt changes also run the prompt-injection cases), `admin` approval other than the author, signed tag (section 2). | Standard (approval); Proposal (the rest) |
| Gate | Eval results must meet the Phase 0 targets and not regress versus the version in PROD, per language (FR and EN separately). Thresholds: `TBD` (Phase 0 targets). | Proposal; TBD |
| Model changes | A model change (LLM, embedder, reranker) is treated like a prompt change and gets the same approval. An embedder change means re-embedding into a new index and switching the alias. | Standard (plan) |
| Rollback | Redeploy the previous version from Artifactory. It restores the previous prompt version with it. | Standard |
| Drift | Weekly drift check in production: the eval set against PROD, compared with the approved baseline, result recorded. A drop beyond the threshold pages the owner through the documented on-call path. | Standard (weekly check); TBD (threshold) |
| Untrusted input | Indexed content and visitor queries are untrusted (OWASP LLM01) and the output is untrusted (LLM05). Prompts keep instructions and retrieved text separate, and output is validated (section 5). | Standard |

## 10. Cost alert

Plan: alert at 2x normal burn over 1 hour.

| Item | Definition | Status |
| --- | --- | --- |
| Signal | Tokens consumed (input plus output) per hour, and the derived cost, globally and per tenant. | Proposal |
| Normal burn | Median of the same hour-of-week over the previous 4 weeks. Before four weeks of data exist, a configured static baseline per tenant, approved as a production setting. | Proposal |
| Trigger | Trailing 1-hour burn is at least 2 times normal burn, with a minimum absolute floor (to be set from real traffic) so a quiet hour does not alert on a handful of requests. | Standard (2x, 1 h); Proposal (baseline, floor) |
| Alert source | Grafana alert rule on the Prometheus-compatible store. Tenant is a bounded label for token and cost metrics only (hosting.md, observability). | Assumption (where alert rules live: the inventory is not documented) |
| Routing | Through the documented on-call path (incident-standards). Never Grafana OnCall. No query text or PII in the alert payload: tenant ID and numbers only. | Standard |
| Automatic action | None proposed beyond the per-tenant caps and daily budget in sections 3 and 4. Whether to auto-switch a tenant to degraded mode at a higher multiple (for example 4x): `TBD`. | TBD |
| Review | The first alerts are reviewed by the `admin` role to retune baseline and floor. Changes to them follow section 2. | Proposal |

## 11. Open points

1. Name a second `admin` (and a recommended third). Until then the one-admin deviation stands (section 2). Owner: tech lead and project owner.
2. Cost per answer target: the team's Phase 0 targets, measured on Claude now. The in-house rate per token needs that LLM's hardware and throughput.
3. In-house LLM hosting location, auth, context window, streaming support: ADR-0004 TBD table. Production residency (section 7) needs this answer, or the privacy sign-off for Claude.
4. Privacy Officer, PIA owner and template, sub-processor list, cross-border register: not documented at Tink. Needed before real traffic.
5. Query-log retention (90 days) and the separate store: confirm with the Privacy Officer and in the VIA Rail agreement.
6. VIA Rail identifier formats (booking or reservation numbers) for the redaction patterns.
7. Whether the widget needs an AI disclosure and a human-review route for Quebec end users: legal confirmation.
8. Where alert rules live, and Loki and Prometheus retention: ask the platform team (not documented in the observability standards).
9. Approved-AI-provider policy: not documented in Tink's standards. This draft records Claude through the Anthropic API as an interim, dev and QA only exception (decided 2026-12-03). Production use of an external provider needs the privacy sign-off.
10. No separate "Tink AI standards" document was found among the skills available to the author. The AI-specific rules used are the plan's own commitments, the AI security gate design, and the general security, privacy and observability standards. If a dedicated AI standard exists elsewhere, reconcile this table with it.
