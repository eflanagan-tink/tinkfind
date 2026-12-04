# ADR-0004: LLM integration (provider interface; Claude interim, in-house LLM later)

Date: 2026-12-03
Status: Proposed

## Context

The plan fixes the LLM's role but not how the in-house LLM is exposed: **its endpoint, auth, context window, streaming support, hosting location and FR/EN quality are not known yet** (plan: Decisions), and the in-house LLM is not accessible yet. This ADR sets the provider interface, the interim provider (Claude) and the questions to answer for the in-house LLM. The in-house part is not complete until the TBD fields below are filled in and the acceptance criteria are measured. Nothing in the TBD table is a fact about the in-house LLM.

**Fixed role (not up for decision):** the LLM does two jobs only: (1) organise the search results (group and order them) and (2) summarise the content of the top results, with citations. It never answers from its own knowledge. Indexed content and LLM output are both treated as untrusted (OWASP LLM01 and LLM05).

## Decision

1. The core talks to the LLM only through an **exchangeable `LLMProvider` interface**: organise-and-summarise (query, chunks, locale) returning a stream of events, `health`, and token and cost accounting. No provider-specific code outside the adapter.
2. **Claude is the interim provider.** Decided by the project owner, 2026-12-03. The first implementation is Claude through the Anthropic API, using the official `anthropic` Python SDK:
   - default model `claude-opus-5-5`, configurable per site;
   - streaming responses, mapped to the interface's event stream;
   - `output_config.effort` set to `low` for latency. Thinking on Opus 5.5 cannot be disabled, so effort is the control. Thinking tokens are billed as output tokens, so the output cap (governance section 3) must account for them.
   - **Local development provider `claude-code`** (owner decision, 2026-12-04): because the owner has no Anthropic Console account or API key, a second adapter of the same interface answers through the locally installed Claude Code CLI (`claude -p`) and the owner's own login. It shares the versioned prompt and the output protocol parser, so the events are identical. It is allowed only when `APP_ENV=local` (startup fails otherwise: a personal plan must not serve a shared service), runs the CLI isolated (no tools, settings, hooks, plugins, MCP servers, `CLAUDE.md` or memory, no saved session, empty working directory, user content on stdin), has its own looser first-token and total timeouts (default 15 s and 45 s instead of 5 s and 20 s; measured 1.2 to 1.9 s and 1.9 to 3.2 s), and records tokens with a cost of 0 (plan usage, not per-token billing). The data-residency paragraph below applies to it unchanged. Details: `core/README.md`, "Local Claude Code provider".
3. **The in-house LLM is a second implementation of the same interface** once it is accessible. Switching provider is configuration, not a core change. A further adapter for a fallback model stays possible the same way. The in-house TBD table below applies to that implementation.
4. The core enforces the role: prompts are versioned, supply only retrieved chunks, and require citations by chunk id; the core drops any citation or link not in the site's index. Prompt and production-setting changes follow the `admin` approval rule in the plan.
5. **Degraded mode:** when the LLM is down, slow or over budget, `/v1/answer` returns plain ranked results (as `/v1/search` does) and flags this in the stream (the `degraded` flag and `reason` on the `results` and `done` events, see `docs/api/openapi.yaml`). Answers stay behind a feature flag until the acceptance criteria pass.
6. No personal information goes into prompts or logs. Queries are redacted for PII before they are sent to any provider (governance section 6).

### Data residency with the interim provider (Law 25 / PIPEDA)

With Claude, search queries and page excerpts are sent to Anthropic's API and processed outside Canada. Decided by the project owner, 2026-12-03. That is acceptable for local development and QA on public content, with queries redacted for PII before sending (governance). Production use for a client needs the privacy sign-off and is an open decision (docs/README.md). Until then the in-house LLM, or answers switched off for that client, is the production path.

### Cost with the interim provider

Claude Opus 5.5: $4 per million input tokens, $20 per million output tokens. At the governance caps (6,000 input, 500 output) an answer costs at most about $0.034.

### Facts to find out (for the in-house provider)

These apply to the in-house LLM implementation. None is a fact yet. For Claude the facts are documented by the vendor and not repeated here.

| Item | Why it matters | Value |
| --- | --- | --- |
| Endpoint and API shape (OpenAI-compatible, custom, other) | Adapter design | TBD |
| Authentication method and secret handling (Vault) | No secrets in config | TBD |
| Context window (tokens) | How many chunks fit; chunk size and top-k | TBD |
| Streaming support (SSE, chunked, none) | If none, answers cannot stream through the proxy (ADR-0003) | TBD |
| Hosting location and operator | Law 25 / PIPEDA: data stays on Tink hosting; PIA | TBD |
| Throughput and concurrency limits | Capacity; per-site and per-visitor limits | TBD |
| Latency (time to first token, tokens per second) | p95 latency target | TBD |
| FR and EN quality (known strengths and weaknesses) | Bilingual from day one | TBD |
| Cost model | Cost-per-answer target; 2x burn alert | TBD |
| Structured output (JSON) support | Parsing result organisation | TBD |
| Model version change policy and operator | Prompt re-validation on change | TBD |
| Retention or logging by the LLM service | Privacy | TBD |

### Acceptance criteria (measured on the Phase 0 eval set, per language)

Targets are set by the team in Phase 0 (`docs/targets.md` holds the proposals: 3 s first token and 12 s complete answer at p95, cost ceiling of 2x the median measured here, citation accuracy 0.95).

| Criterion | FR | EN |
| --- | --- | --- |
| Citation accuracy (cited chunk supports the claim; no uncited claims) | TBD | TBD |
| Groundedness (nothing beyond the supplied chunks) | TBD | TBD |
| Organisation quality (grouping and order vs a reviewer baseline) | TBD | TBD |
| Declines when results do not contain an answer | TBD | TBD |
| p95 latency (first token / complete answer) | TBD | TBD |
| Cost per answer | TBD | TBD |
| Prompt-injection cases in indexed content (in the eval set) | all pass | all pass |

The LLM is accepted for answers only if it meets every target in both languages. If it does not, answers stay off or move to the fallback model; search results ship regardless.

## Consequences

- Easier: the LLM can change or fall back without touching retrieval or the API contract; search ships even if the LLM is not ready.
- Harder: the streaming design changes if a provider cannot stream; production on Claude is blocked on the privacy sign-off, and production on the in-house LLM on this ADR's facts.
- Risk: the in-house LLM may be too weak in FR or too slow. Mitigation: fallback adapter, feature flag, degraded mode.
- The interim-provider decision is made; the ADR stays `Proposed` until the project owner approves it. The in-house section is ready for approval only once every TBD is replaced by a fact or an explicit decision, with the eval results attached.

## Alternatives Considered

| Option | Status |
| --- | --- |
| In-house LLM only, no fallback | Rejected: single point of failure; degraded mode is the minimum |
| Third-party hosted LLM (Claude) as the interim provider | Chosen for development and QA on public content (decided 2026-12-03); production use needs the privacy sign-off |
| Third-party hosted LLM as a later fallback in production | Only if governance and Law 25 review allow; data would leave Tink hosting. Open decision |
| Self-hosted open model as fallback | Candidate; evaluate on the same eval set |
| No LLM (search only) | The fallback state, not the goal |
