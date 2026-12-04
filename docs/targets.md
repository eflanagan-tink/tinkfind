# AI Search targets (Phase 0)

Status: **numbers not set.** The delivery plan says the team sets the targets. The `Target` columns stay `TBD (team)` until the team agrees them. The `Suggested starting point` column is a QA **proposal** with reasoning, not a decision. Metric definitions are in `eval/README.md`.

The proposals are also in `docs/targets.json`, which the eval harness gates on (`eval/README.md`, "Targets and the gate"). When the team agrees numbers, change both files together.

Exit criteria that depend on this file: Phase 0 "targets agreed"; Phase 1 "eval set meets the Phase 0 targets; p95 latency and cost per answer within the targets".

## Caveats on the proposals

- The eval set is about 50 queries, so about 25 per language. One query is about 4 points of recall in a single language, and a gap under about 8 points between two runs is noise. Targets are gates set with that sample size in mind; revisit them when the set grows.
- The interim LLM is Claude (ADR-0004), so latency and cost are measured on it; the in-house LLM's latency, cost and FR quality stay unknown until it is accessible. Latency and cost proposals are provisional.
- The eval set is written from the content of a local VIA Rail instance (no search logs for now, `eval/README.md`), and the reranker is a stand-in (ADR-0002; the embedder can be the real bge-m3 on CPU), so results are not representative of real traffic, and a run with the hashing embedder says nothing about bge-m3.
- Cost arithmetic with the interim provider (Claude Opus 5.5 at $4 per million input tokens and $20 per million output tokens): at the governance caps of 6,000 input and 500 output tokens, one answer costs at most about $0.034 ($0.024 input plus $0.010 output). Thinking tokens are billed as output, see governance section 3.
- FR gets a slightly lower retrieval start than EN only because the plan has no evidence on the embedding model's FR quality. If the ADR shows parity, use one number.

## FR

| Metric | Target | Suggested starting point (proposal) | Reasoning |
| --- | --- | --- | --- |
| recall@5 | TBD (team) | 0.80 | Top five is what the widget shows without scrolling. Hybrid retrieval on a small, curated site should clear this. |
| MRR@10 | TBD (team) | 0.60 | Tracks ranking quality, not only presence. Not named in the plan; secondary gate. |
| Answer citation accuracy | TBD (team) | 0.95 | Cited, grounded answers are the core safety claim. Citing a URL outside the index is a separate hard rule (see below). |
| Refusal / fallback correctness | TBD (team) | 0.90 | Share of `refuse` rows that refuse or fall back, plus degraded-mode rows that return plain results. Few rows, so every miss is reviewed by hand. |
| p95 latency, search (no LLM) | TBD (team) | 1.0 s | Hybrid retrieval plus rerank, measured at the API. |
| p95 latency, answer, time to first streamed token | TBD (team) | 3 s | Streaming makes first token the visitor-perceived number. Provisional until the LLM ADR. |
| p95 latency, answer, complete | TBD (team) | 12 s | Provisional until the LLM ADR. |
| Cost per answer | TBD (team) | Ceiling of 2x the median measured in the LLM ADR | Echoes the plan's "alert at 2x normal burn". With Opus 5.5 pricing the cap-based worst case is about $0.034 per answer; the median is measured, not estimated. |

## EN

| Metric | Target | Suggested starting point (proposal) | Reasoning |
| --- | --- | --- | --- |
| recall@5 | TBD (team) | 0.85 | As FR, with a small premium for the language embedding models usually handle best. |
| MRR@10 | TBD (team) | 0.65 | As FR. |
| Answer citation accuracy | TBD (team) | 0.95 | Same safety claim in both languages. |
| Refusal / fallback correctness | TBD (team) | 0.90 | Same as FR. |
| p95 latency, search (no LLM) | TBD (team) | 1.0 s | Same as FR. |
| p95 latency, answer, time to first streamed token | TBD (team) | 3 s | Same as FR. |
| p95 latency, answer, complete | TBD (team) | 12 s | Same as FR. |
| Cost per answer | TBD (team) | Ceiling of 2x the median measured in the LLM ADR | Same as FR. |

## Hard rules (not targets)

Any violation fails the run, whatever the percentages. They come from the plan's cross-cutting security and privacy rules.

- A cited URL that is not in the site's index is a failure.
- A PII value in the eval set, in logs or in prompts is a failure.

## Open for the team

- Decide whether MRR@10, refusal correctness and the two answer-latency splits gate or are report-only. The plan names only recall@5, citation accuracy, p95 latency and cost per answer.
- Fix the latency measurement point (API, plugin proxy or browser) and the load profile used for p95.
- Re-run the proposals after the LLM and embedding-model ADRs, and again when the in-house LLM and the real embedder replace the interim ones.
