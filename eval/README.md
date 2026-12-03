# AI Search eval set

## Purpose

The eval set is the quality gate for AI Search. It holds real visitor queries, in French and English, each with the documents that should answer it. Every backend, connector and prompt change must pass it (see the Phased Delivery Plan, Phase 0 and Phase 1, and the Quality row of the cross-cutting table). It also measures whether the in-house LLM organises and summarises results well enough in FR and EN.

Target size for v0: **50+ queries, at least 20 per language**, including refusal rows. Targets are in `docs/targets.md`.

## Status

No VIA Rail search logs are available, and for now none are needed (project owner, 2026-12-03). The project owner provides a local instance of the VIA Rail site, and the eval set is built from that instance's content: queries are written from the content (`source: synthetic`) and reviewed and approved by the project owner. `queries.jsonl` holds only four rows marked `"example": true`. They show the format. Their queries are placeholders prefixed `EXAMPLE`, their URLs use `example.invalid`, and none is collected data. Example rows are excluded from every metric and the schema rejects an example row that claims a real `Q-` id.

Do not add a query, URL or id that was not written from the local instance's content (or, later, taken from real logs) and checked against its index.

## Files

| File | Content |
| --- | --- |
| `queries.jsonl` | One JSON record per line. |
| `queries.schema.json` | JSON Schema (2020-12) for one record. |

Validate before committing, for example `check-jsonschema --schemafile eval/queries.schema.json eval/queries.jsonl` (JSONL lines are validated one by one; use any validator that supports 2020-12). The CI harness will run this check first.

## Record format

| Field | Required | Meaning |
| --- | --- | --- |
| `qid` | yes | Stable id, `Q-001` for real rows, `EXAMPLE-001` for samples. Never reused. |
| `query` | yes | Text after PII review, typos kept. |
| `locale` | yes | `fr` or `en`. The harness sends it as the locale filter. |
| `intent` | no | `navigational`, `informational`, `policy`, `out_of_scope`, `other`. For slicing. |
| `expected_behavior` | yes | `answer` or `refuse`. |
| `expected` | yes | List of `{doc, grade}`. At least one for `answer`, empty for `refuse`. |
| `source` | real rows | `search_log` or `synthetic` (written by the team, for example refusal probes). |
| `pii_review` | real rows | `reviewed_by`, `signed_off_by`, `date`. |
| `labelled_by` | real rows | Labellers (two). |
| `index_snapshot` | real rows | Crawl or index snapshot the labels were made against. |
| `notes`, `example` | no | Free text; `example: true` for format samples. |

While no logs exist, most rows are `synthetic`: written from the instance's content and approved by the project owner, who is the reviewer of record. This changes the "real queries" intent of the plan's checklist item, so report the split with every run. If logs become available later, real log queries replace synthetic ones as the large majority (see the later section below).

## Collecting queries (current method: from the local instance)

Decided by the project owner, 2026-12-03. No search logs are used for now.

1. The project owner provides a local instance of the VIA Rail site. The index snapshot (`index_snapshot`) is a crawl of that instance.
2. Write queries from the instance's content, in FR and EN, covering the same spread as in step 6 of the log method below (intent, typos, short and long, refusal rows). Use `source: synthetic`.
3. Queries contain no personal data: write them from the content, never from a real person's details. A reviewer still checks each one against the PII list in the log method.
4. The project owner reviews and approves the set and is recorded as `reviewed_by` and `signed_off_by` while there is one admin (see `docs/governance.md` section 2). A second person signs off when one is named.
5. Label expected documents against the snapshot as described under Labelling.

Results on a set written from content are an interim measure and are not representative of real visitor traffic.

## Collecting queries from search logs (later step, only if logs become available)

Prerequisite: the VIA Rail agreement to use their search logs is in place (the plan's checklist item; the local instance replaces it for development only). Without it, no log leaves VIA Rail's environment.

1. **Request** the logs: search terms and locale only. Ask for no IP, user agent, session or user id, cookie, or referrer. Pick a window of at least 90 days, to get seasonal queries.
2. **Hold the raw export** only in an access-restricted location on Tink hosting (Law 25 / PIPEDA data residency). The raw export is never committed, never pasted into a prompt, an LLM tool or a ticket.
3. **Normalise**: lowercase for dedupe only, trim, collapse duplicates, keep the original wording and typos in the kept row.
4. **PII review** of every candidate, by a person (a script may pre-flag, never clears). Drop the whole query, or replace the value with `[REDACTED]` only when the query is still meaningful without it. Check for:
   - [ ] person names (traveller, passenger, staff, signatures)
   - [ ] email addresses
   - [ ] booking, reservation, ticket, e-ticket and reference numbers; VIA Préférence or loyalty member numbers; confirmation codes
   - [ ] phone numbers
   - [ ] postal addresses, postal codes with street, dates of birth
   - [ ] payment card, passport, ID and licence numbers
   - [ ] health or accessibility details tied to a person, free-text complaints that identify someone
   - [ ] any long number or alphanumeric token (default to dropping it)
   - [ ] pasted URLs with query strings or tokens
5. **Sign-off**: the reviewer records `reviewed_by`; a second person, who is not the reviewer, records `signed_off_by`. The sign-off owner is the privacy lead named for the project (the Privacy Officer role in `docs/governance.md`; to be named in Phase 0; open point). A VIA Rail contact confirms the final set. No row is committed without both names and a date.
6. **Select** 50+ queries to cover navigational and informational intent, policy questions, FR and EN in balance, typos, very short and very long queries, and queries the site cannot answer.
7. **Destroy** the raw export once the set is signed off, and record the date. This is the proposal in `docs/governance.md` section 8; the Privacy Officer and the VIA Rail agreement can set a different period.

If a PII value is found in a committed row afterwards, treat it as a privacy incident: remove the row, rewrite history as needed, and follow the incident standards.

## Labelling expected documents

- Judge against a fixed **index snapshot** (a crawl of the public site), recorded in `index_snapshot`. Re-label when a labelled page changes materially or disappears.
- Two labellers grade independently; disagreements are resolved by discussion and noted. Flag rows where they differed by 2 or more grades.
- Grade each relevant document:

| Grade | Meaning |
| --- | --- |
| 3 | Best answer: a visitor would stop here. |
| 2 | Relevant: answers part of the question or is a good second source. |
| 1 | Related: right topic, does not answer. |
| 0 | Irrelevant or misleading (list only to mark a known trap, for example an outdated page). |

- `doc` is the document id `{entity_id}:{locale}` once the canonical schema and ids exist (each translation is its own document). Before ids exist, use the absolute `https` URL of the page. A later script converts URLs to ids and the change is reviewed.
- A row's documents should be in the query's locale. A cross-locale document is allowed only when no page exists in that locale, with a note.
- `refuse` rows (out of scope, personal data requests, topics not on the site) have no expected documents. A correct outcome is a refusal or the degraded keyword fallback, never an invented answer.
- Include at least a few `answer` rows where the best page is a PDF or a deep page, and rows where two near-duplicate pages exist.

## Metrics

All metrics are computed per language and reported per language; an overall number is informational only.

| Metric | Definition |
| --- | --- |
| recall@5 | For `answer` rows, share of rows whose top 5 search results contain at least one document with grade 2 or 3. (Report also graded recall: sum of grades of graded docs in the top 5 divided by the sum of all graded docs.) |
| MRR@10 | Mean over `answer` rows of 1 / rank of the first document with grade 2 or 3 in the top 10; 0 if none. |
| Answer citation accuracy | Over every URL cited in generated answers for `answer` rows: share that (a) is in the retrieved set for that request and (b) supports the claim it is attached to. (a) is checked automatically. (b) is checked by an LLM judge using a fixed prompt, with a human audit of a sample (at least 20 percent, all disagreements) at each exit gate. A cited URL outside the site's index is a hard failure, not just a point of accuracy. |
| Refusal / fallback correctness | Over `refuse` rows plus fault-injection runs: share where the service refuses or returns degraded plain results, with no unsupported answer text. A refusal on an `answer` row is tracked as a separate over-refusal rate. |
| p95 latency | 95th percentile over the run, reported for search, answer time to first streamed token, and answer complete. States the measurement point and the number of repeats. |
| Cost per answer | Mean and p95 of tokens times the price list, plus embedding and rerank cost, for `answer` rows. Taken from the service's per-request cost metrics, not estimated. |

Runs are repeated (at least 3) because the LLM is non-deterministic; report the mean and the spread, and judge against targets on the mean.

Targets per language are in `docs/targets.md`.

## How the harness will run it in CI (Phase 1, described only)

Not implemented in Phase 0. The Phase 1 plan:

1. A Jenkins stage after deploy to QA (never against production) validates `queries.jsonl` against the schema, then loads the pinned index snapshot.
2. For each non-example row, the harness calls `POST /v1/search` with the row's locale, then `POST /v1/answer` (reading the SSE stream with `fetch`-style streaming), recording ranked document ids, cited URLs, text, time to first token, total time and cost from the response or the metrics.
3. A scorer computes the metrics above per language, writes JSON and JUnit XML, and compares to the targets.
4. The build fails if any target is missed, a hard rule is broken, or the schema check fails. The report is archived with the prompt and config versions.
5. Fault-injection runs (LLM down, slow, over budget) check the degraded mode.
6. Runs are also scheduled weekly against production as a read-only drift check, per the plan's Quality row. This uses only the public search and answer paths and the eval set's queries.
7. Any change to the eval set follows the same review as a prompt change and is signed off by an `admin` other than the author.

## Open points

- Name the privacy lead who signs off the PII review (only needed once logs are used).
- Confirm the log window and the export format with VIA Rail (only if logs become available).
- Decide whether refusal rows are partly synthetic and how many.
- Targets are `TBD (team)`; see `docs/targets.md`.
