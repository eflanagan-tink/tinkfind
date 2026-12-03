# ADR-0004: In-house LLM integration (decision framework)

Date: 2026-12-03
Status: Proposed

## Context

The plan fixes the LLM's role but not how the in-house LLM is exposed: **its endpoint, auth, context window, streaming support, hosting location and FR/EN quality are not known yet** (plan: Decisions). This ADR sets the framework and the questions to answer. It is not complete until the TBD fields below are filled in and the acceptance criteria are measured. Nothing here is a fact about the LLM.

**Fixed role (not up for decision):** the LLM does two jobs only: (1) organise the search results (group and order them) and (2) summarise the content of the top results, with citations. It never answers from its own knowledge. Indexed content and LLM output are both treated as untrusted (OWASP LLM01 and LLM05).

## Decision

1. The core talks to the LLM only through an **`LLMProvider` interface**: organise-and-summarise (query, chunks, locale) returning a stream of events, `health`, and token and cost accounting. No provider-specific code outside the adapter.
2. The first adapter targets the in-house LLM once the facts below are known. A second adapter for a **fallback model** must be possible by configuration, with no core changes.
3. The core enforces the role: prompts are versioned, supply only retrieved chunks, and require citations by chunk id; the core drops any citation or link not in the site's index. Prompt and production-setting changes follow the `admin` approval rule in the plan.
4. **Degraded mode:** when the LLM is down, slow or over budget, `/v1/answer` returns plain ranked results (as `/v1/search` does) and flags this in the stream (the `degraded` flag and `reason` on the `results` and `done` events, see `docs/api/openapi.yaml`). Answers stay behind a feature flag until the acceptance criteria pass.
5. No personal information goes into prompts or logs. Data residency follows the hosting answer below.

### Facts to find out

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
- Harder: Phase 1 `/v1/answer` is blocked on this ADR's facts; the streaming design changes if the LLM cannot stream.
- Risk: the in-house LLM may be too weak in FR or too slow. Mitigation: fallback adapter, feature flag, degraded mode.
- This ADR is ready for approval only once every TBD is replaced by a fact or an explicit decision, with the eval results attached.

## Alternatives Considered

| Option | Status |
| --- | --- |
| In-house LLM only, no fallback | Rejected: single point of failure; degraded mode is the minimum |
| Third-party hosted LLM as fallback | Only if governance and Law 25 review allow; data would leave Tink hosting. TBD with the governance answers |
| Self-hosted open model as fallback | Candidate; evaluate on the same eval set |
| No LLM (search only) | The fallback state, not the goal |
