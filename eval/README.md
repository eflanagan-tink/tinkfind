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
| `queries.draft.jsonl` | Draft rows written from the local instance's content (Drupal database dry-run), **pending project owner review**: marked `labelled_by` "claude (draft, pending owner review)" and `signed_off_by` "pending: project owner". Not read by the harness unless passed with `--queries`; replaces nothing until the owner approves and the rows move to `queries.jsonl`. |

Validate before committing, for example `check-jsonschema --schemafile eval/queries.schema.json eval/queries.jsonl` (JSONL lines are validated one by one; use any validator that supports 2020-12). The harness does the same check with its own validator (`python -m aisearch.evals validate`, which `run` also performs first), so CI needs no extra library.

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

## Running the harness (Phase 1)

The harness is `core/aisearch/evals/` (kept in the service package so it shares the pinned virtualenv, ruff and pytest; it imports nothing from the service and talks to a core over HTTP only). It runs this file against a running core and reports the metrics above per language.

```bash
cd core                                   # setup: core/README.md
export AISEARCH_SITE_KEY=aisk_...         # the site's secret key; read from the environment, never an argument
.venv/bin/python -m aisearch.evals validate                       # schema check only
.venv/bin/python -m aisearch.evals run \
    --core-url http://127.0.0.1:8000 --site-key-env AISEARCH_SITE_KEY \
    --queries ../eval/queries.jsonl --answers --repeats 3 \
    --out report.json --junit junit.xml --gate
```

`run` options (`run --help` lists all): `--include-examples` also runs `example: true` rows (a plumbing check; not allowed with `--gate`), `--answers` also calls `/v1/answer`, `--repeats N` runs the whole set N times (README: 3 or more when the LLM runs), `--targets` (default `docs/targets.json`), `--gate`, `--junit`, `--end-user-ip`, `--timeout`. With no real row in the file (today: only the four examples) `run` exits 2 with "no row to evaluate". It prints one table per language (value, spread over repeats, n, target, status) and writes the full JSON report (per-row detail without the query text, the source split, health of the core, errors).

Exit codes: `0` done (and with `--gate`, every measured metric met its target), `1` the gate failed, `2` bad input (schema error with line numbers, missing key variable, nothing to evaluate, plain `http://` to a non-local host, unusable targets file).

### What each number is

| Metric | How the harness computes it |
| --- | --- |
| recall@5, MRR@10, graded recall | `POST /v1/search` with the row's locale and `limit` 10, over `answer` rows. Relevant means grade 2 or 3. A document matches an expected `doc` by id or by URL (case of scheme and host, fragment and trailing slash ignored). A failed search counts as a miss. |
| Citation accuracy | Over every distinct document cited in non-degraded answers to `answer` rows: it must be in that answer's `results` (a) and be an expected document with grade 1 or more for the row. The second condition is an **automatic stand-in** for (b) "supports the claim": the LLM judge and the human audit of the README are not implemented. A cited document outside the `results` is counted separately as the hard rule `citations_outside_retrieved` and fails the gate whatever the percentage. |
| Refusal correctness | Over `refuse` rows where the LLM ran or the query had no hits: correct when the answer is declined (not degraded, no citation, which covers the model's "no answer" sentence and zero hits) or degraded after the LLM ran (timeout, rejected output). A not-degraded answer with a citation is wrong. The core turns uncited text into `output_rejected`, so unsupported text cannot reach the first case. Rows degraded because the LLM never ran (`llm_unavailable`, `answers_disabled`, `budget_exceeded`, `redaction_error`) are left out, because they say nothing about the model. |
| Over-refusal rate | Share of `answer` rows (LLM ran) that were declined. Reported, no target. |
| p95 latency | Nearest-rank 95th percentile, measured at the harness's HTTP client, rows run one after the other. Search: every successful search. Answer first token: request sent to the first `group` or `summary.delta` event. Answer complete: request sent to the end of the stream. Answer latencies cover non-degraded answers where the LLM produced output. With repeats, p95 is computed per repeat and the mean is reported. |
| Cost per answer | The core does not send usage in the stream. The harness reads the change of `aisearch_llm_cost_usd_total` on `/metrics` around each answer, for `answer` rows where the LLM was called, and reports the mean and p95. This is exact only when nothing else uses the core during the run, and needs `/metrics` reachable from the harness (it is kept off public virtual servers). It is not an estimate from tokens. |

With repeats, every metric is computed per repeat and the report holds the mean (judged against targets), min and max.

**Not measured.** A metric the run could not measure is `measured: false` with a reason and no value: answers not requested, no row of that kind in the locale, every answer degraded because the LLM did not run (for example no `ANTHROPIC_API_KEY`), `/metrics` unreadable, or a core that reported no cost. The gate never fails on these and lists them. Run answers against a core with `LLM_PROVIDER=claude` and credentials to measure them: the `stub` provider always cites the top hit and never refuses, so its refusal and citation numbers describe the stub.

**Rate limits.** `/v1/search` and `/v1/answer` limit each visitor (governance section 4: 6 answers a minute, 100 a day). With the secret key the harness sends `X-End-User-IP`, by default one of 254 addresses in `198.51.100.0/24` (documentation range, rotating per row) so the per-visitor limits do not throttle a run; the per-site limits still apply. A 429 is retried after `Retry-After` (up to 3 times, at most 65 s each). Pass `--end-user-ip` to pin one address.

**Not implemented yet:** fault-injection runs (LLM down, slow, over budget), the weekly production drift run, the LLM judge for citation support, loading the index snapshot (index the snapshot first, for example with the crawler), and the hard rule on PII values (the PII review of the file stays a human step).

### Targets and the gate

`docs/targets.json` holds the per-language targets, copied from the "Suggested starting point" column of `docs/targets.md` and marked `"status": "proposal"`: they are not agreed and the gate is only as binding as they are. A target is `{"min": x}` or `{"max": x}`; `null` means none is set (cost per answer, until the LLM ADR gives a median). `--gate` exits 1 when a **measured** per-language mean misses its target, or a hard rule is broken (a citation outside the retrieved set; a request error, since the run is then incomplete). Overall numbers are informational and never gated. The summary and the JSON (`targets` section) list failed, not measured and no-target checks.

## CI: Jenkins stage outline

No Jenkinsfile is committed here; this is what the stage does. It runs after the deploy to QA (never against production), from a workspace with `core/.venv` set up as in `core/README.md`:

1. Bind the site's secret key from the Jenkins credentials store to `AISEARCH_SITE_KEY` (the pipeline holds the Vault path, never the value), and `QA_CORE_URL` to the QA core.
2. Make sure the QA index holds the pinned snapshot named in `index_snapshot` (a crawl of the local instance, `core/README.md` Crawler section). The harness does not load it.
3. `cd core && .venv/bin/python -m aisearch.evals validate --queries ../eval/queries.jsonl` (also done by `run`; fails the stage with the offending lines).
4. The exact command:

   ```bash
   cd core && .venv/bin/python -m aisearch.evals run \
       --core-url "$QA_CORE_URL" --site-key-env AISEARCH_SITE_KEY \
       --queries ../eval/queries.jsonl --answers --repeats 3 \
       --out ../eval-report/report.json --junit ../eval-report/junit.xml --gate
   ```

5. Always (also on failure): `junit` on `eval-report/junit.xml` for the test tab, `archiveArtifacts` on `eval-report/report.json` together with the prompt and config versions of the deployed core. Exit 0 passes, 1 fails the build on a missed target or hard rule, 2 fails it on bad input.
6. Any change to the eval set follows the same review as a prompt change and is signed off by an `admin` other than the author.

The QA core must run `LLM_PROVIDER=claude` with credentials for the answer metrics to be measured, and must be idle during the run (cost is read from its counters). Until real rows exist the stage has nothing to run (exit 2).

## Open points

- Name the privacy lead who signs off the PII review (only needed once logs are used).
- Confirm the log window and the export format with VIA Rail (only if logs become available).
- Decide whether refusal rows are partly synthetic and how many.
- Targets are `TBD (team)`; see `docs/targets.md`. `docs/targets.json` holds the proposals the gate uses until the team agrees numbers.
