# AI Search: hosting plan

Status: DRAFT for Phase 0 review. Date: 2026-12-03. Source: `AI Search — Phased Delivery Plan.md` (Phase 0 "Hosting plan: Rocky Linux VM, CI/CD in Jenkins, INT → QA → PP → PROD path"), read with Tink's platform, delivery, observability, security and data standards.

Companion document: `docs/governance.md` (limits, fallback, retention, approvals). Numbers here that depend on it say so.

## How to read this document

| Marker | Meaning |
| --- | --- |
| **Standard** | Taken from a Tink standard (skill). |
| **Proposal** | DevOps proposal with reasoning. To be confirmed by the tech lead and platform team. |
| **Assumption** | Not confirmed from Tink's standards. Verify before building on it. |
| **TBD** | A decision not yet made, or information not yet available. |

Sizing figures are back-of-envelope planning figures, not measurements. They are to be replaced by benchmarks on the eval corpus in Phase 1 (section 4).

The hosted-environment sections (2 to 11) describe the target. Section 12 describes how the core runs locally in Phase 1, where several components are replaced by lighter stand-ins.

## 1. Summary of decisions asked for

1. Rocky Linux 9 VMs per platform standards, one stack per environment, INT and QA in KO, PP and PROD in IDS.
2. CPU is enough for the API, workers, Elasticsearch and query-time embedding. The reranker in the interactive path, and bulk embedding, are not realistic on CPU for PROD: a GPU is proposed for the inference tier (section 4). Whether Tink has a GPU-capable host is unknown: first open point.
3. LLM hosting and sizing: `TBD` (section 5). The plan has no LLM sizing input yet.
4. Jenkins build-once promotion with the eval suite as a gate at QA, PP and PROD (section 7).
5. Three plan commitments need a platform answer: traces (no tracing backend is deployed), GPU hardware, and the extra stateful components the plan does not list (Redis, a tenant store) (section 11).

## 2. Environments and datacenters

| Environment | Datacenter | Gate owner | Notes |
| --- | --- | --- | --- |
| INT (`int1`) | KO (Boucherville) | Devs | Auto-deploys. Small corpus. |
| QA (`qa1`) | KO | QA | Auto-promotes from INT after the build. Full eval run. |
| PP (`pp1`) | IDS (Ile-des-Soeurs) | The client (UAT) | Latency and cost targets are asserted here (same hardware class as PROD). |
| PROD | IDS | DevOps, with a recorded client GO | Track 1 (`master`) only. |
| UAT, DR | not planned | | DR would sit in KO, opposite PROD. Whether the service needs DR: `TBD` (section 11). |

Standard: the ladder, the datacenter split, numbered env folders (`int1`, `qa1`, `pp1`, `prod`), one track reaches PROD (track 1, `master`; read `tracks:` in `project.yaml`, never assume branch names). Tracks 2 to 4 are not proposed for this service.

PP and PROD in IDS also puts the service in the same datacenter as the client sites it serves in those environments, which keeps the server-to-server hop local.

## 3. Platform conventions (Rocky Linux 9, Puppet, Foreman)

| Topic | Rule applied | Source |
| --- | --- | --- |
| OS | Rocky Linux 9 VMs, registered in Foreman with the standard repo set. No `--enablerepo` in a package resource. | Standard |
| Host names | `{dc}{env}{client}{tier}{n}`. Foreman injects `tink_client`, `tink_project`, `tink_environment` (bare, `int`), `tink_subgroup`. | Standard |
| Naming values for this service | `tink_client` = `tink` (internal product; the delivery plan says it is delivered within client projects but the core is shared), `tink_project` = `aisearch`. Tier tokens `api`, `wrk`, `inf`, `es`, `red`, `db`. Examples: `kointtinkapi01` (INT API), `idsprodtinkes03` (PROD Elasticsearch node 3). | Proposal; the `tink` client token and tier tokens are an Assumption to confirm with the platform team |
| Foreman host collections | `Rocky 9 - <ENV> - WEB - SILO 1` and `SILO 2` for the two PROD API nodes; Elasticsearch, inference, workers and Redis in `OTHER`; MariaDB in `DB`. | Standard (collections); Proposal (mapping) |
| Puppet | Classification from the Foreman ENC (`site.pp` stays empty). Service enablement is Hiera data. Hiera holds Vault paths, never secrets. Pin module versions. Test with `puppet agent --noop` on a representative node. | Standard |
| Hiera promotion | `develop` to `int` to `qa` by PR merge; `pp` and `prod` by their own cherry-pick PR; commit Hiera to every branch a host's Puppet environment reads. Promote Hiera only once the host prerequisites exist (for example the env file). | Standard |
| VM creation | Through the provisioning UI. Re-set the lifecycle environment, the content repos (epel is unchecked by default) and the four Puppet/Hiera fields on every VM. Spread a stack's VMs across datastores. | Standard |
| Runtime | Python from an AppStream module. Which minor version: `TBD`. Tink has no written standard for a Python version. Anchor any EOL claim on the served runtime version. | Standard (AppStream); Assumption (version) |
| Process management | systemd units: `Type=simple`, `Restart=on-failure` (never `always`), secrets through `EnvironmentFile=` (not `Environment=`), drop-ins for overrides, `daemon-reload` after edits. Working dir `/tink/{ENV}/{CLIENT}/{APP}/`, logs under `/var/log/tink/{ENV}/{CLIENT}/{APP}/`. User `apache` is the convention for Node and Java; for Python it is an Assumption. | Standard; Assumption (user) |
| Web tier | Apache in front of the app: the HTTP vhost only redirects, the HTTPS vhost proxies with `ProxyPreserveHost On`, `ProxyRequests Off`, `X-Forwarded-*` headers. `event` MPM. TLS terminates at NetScaler. | Standard |
| Decommission | One VM at a time, guest shutdown, rename, move to the powered-off folder, delete Jenkins folders, clean the Puppet certificate, retire Hiera on all branches, disable (not purge) NetScaler objects. | Standard |

Units for this service (proposal): `aisearch-api` (uvicorn behind Apache, a few workers per node), `aisearch-worker` (ingestion, crawler, reindex), `aisearch-inference` (embedding and rerank server), plus Elasticsearch from a repacked tarball deployed through Tink's packaging job (not a hand-uploaded archive; data standards).

## 4. Components and sizing

### 4.1 Planning assumptions (to validate in Phase 1)

All of these are assumptions, because the plan has no traffic or corpus figures yet.

| Input | Planning value | Why |
| --- | --- | --- |
| Corpus per large site (VIA Rail) | up to 50,000 pages, FR and EN, about 8 chunks per page, so about 400,000 chunks | Order of magnitude for a national transport site |
| Vector size | 1,024 dimensions (bge-m3 dense output; multilingual-e5-large, the ADR-0002 comparison candidate, is also 1,024) | Model property |
| Search load, one large site | 5 req/s peak (the governance per-tenant cap of 300 req/min) | Proposal, aligned with governance.md section 4. If VIA Rail's real peak is higher, raise the cap and this figure together. |
| Answer load, one large site | 1 req/s peak (the governance per-tenant cap of 60 req/min), a stream of about 10 s each, so about 10 concurrent streams | Proposal, aligned with governance.md section 4 (6 answers/min per visitor bounds abuse). Calibrate on real traffic in Phase 1. |
| Tenants in the first year | up to 10 sites | Assumption |

### 4.2 Component table

CPU/RAM/disk are per node. Sizing presets in the provisioning UI are Web 4 CPU / 8 GB / 50 GB and Database 4 CPU / 8 GB / 80 GB (an Elasticsearch node takes the Database preset). Where this plan needs more than a preset, it says so: a custom size on the provisioning UI is an Assumption.

| Component | Node size | INT | QA | PP | PROD | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| API (FastAPI) | 4 vCPU / 8 GB / 50 GB (Web preset) | 1 | 1 | 1 | 2 (silo 1, silo 2) | I/O bound: calls Elasticsearch, inference and the LLM, holds SSE streams open. No model weights loaded in API workers (a proposal: ADR-0001 leaves in-process versus separate model servers to Phase 1 measurements). Fusion (RRF) runs here. |
| Workers (ingest, crawler, reindex) | 4 vCPU / 8 GB / 50 GB | 1 | 1 | 1 | 2 | Clean, chunk, call inference, bulk to Elasticsearch. Throughput is bounded by inference (4.4). |
| Elasticsearch | 4 vCPU / 16 GB / 100 GB SSD | 1 (8 GB RAM is enough) | 1 (8 GB) | 1 | 3 | Above the 8 GB preset in PP and PROD. See 4.3. |
| Embedding and rerank inference | GPU: 8 vCPU / 32 GB / 100 GB + 1 GPU with 16 GB VRAM or more. CPU-only: 16 vCPU / 32 GB / 100 GB. | 1 CPU | 1 CPU | 1 GPU | 2 GPU | See 4.4. PP must be the same class as PROD, because latency is asserted at PP. |
| Redis | 2 vCPU / 4 GB / 20 GB | 1 | 1 | 1 | 1 | Rate-limit counters shared by the two API nodes, job queue, response cache. Rebuildable state. Authenticated, privately bound (data standards). Assumption: the plan does not list Redis. |
| Tenant and API-key store | Database preset 4 / 8 / 80 | 1 | 1 | 1 | 1 | Assumption: MariaDB, the Tink baseline, with its backup chain. Alternative to decide in the core ADR: a secured system index in Elasticsearch. |
| LLM | `TBD` | | | | | Section 5. |

PROD is 11 VMs plus the LLM. INT and QA could co-locate the API and worker units on one VM to save capacity: acceptable for those two environments only, at the cost of less parity.

### 4.3 Elasticsearch

- Version: a current 8.x, read from the served version, not from this document (Tink guidance: move to a current 8.x before evaluating 9.x). Basic licence: security (TLS and authentication) is available and is required from day one. Snapshot lifecycle management is available. Fusion and rerank stay in the core (plan).
- Layout: one index per site behind an alias, one primary shard and one replica in PROD (a site index stays far below the 30 to 50 GB per shard guideline). INT, QA and single-node PP set replicas to 0.
- Memory: heap about half of RAM (8 GB of 16 GB, never above about 30 GB), the rest left to the OS page cache for the vector (HNSW) graphs and BM25 segments.
- Vector footprint, arithmetic: 400,000 chunks times 1,024 dimensions times 4 bytes is about 1.6 GB of raw float32 vectors, about 2 GB with the graph, per large site. Ten such sites are about 20 GB plus text and inverted indexes, so on the order of 50 GB with a replica. 100 GB per node is comfortable. Memory, not disk, is the constraint, and 16 GB RAM per node holds the hot set of the first ten sites. Quantised vector options exist on the Basic licence (int8) and reduce this further: check what the served version offers.
- Topology: three nodes in PROD, all master-eligible and data, so the cluster keeps quorum when one node is down or being patched. Two nodes would need a voting-only tiebreaker. PP is one node (replicas 0) until PP has to prove failover: `TBD`, a cost decision.
- Network: bind to the private network, never a public VIP. TLS between nodes and from clients. Credentials from Vault (section 9).
- Data rules: explicit mappings, no unbounded aggregations, `composite` for high-cardinality, pin the client library to the server major, a major-version rollback is not in place (wipe and reindex), aliases give zero-downtime reindex (a new embedding model means a new index and an alias switch).

### 4.4 Embedding and reranker inference: GPU or CPU

Models: bge-m3 (embeddings, 1,024 dimensions) and bge-reranker-v2-m3 (cross-encoder reranker), the defaults and example in ADR-0002. bge-m3 runs for real in local development since 2026-12-04, on CPU (section 12 has the measurements, which replace the estimates below for that model on that machine); the reranker is still a stand-in because its download is not approved, so its rows below remain arithmetic. Both are confirmed on the Phase 0 eval set, and the reranker ships only if its gain justifies its latency; the sizing here is the worst case where both ship. Both are XLM-RoBERTa-large class models of about 570 million parameters, so each is about 2.3 GB in float32 and about 1.2 GB in float16. Both fit in 16 GB of VRAM with room for batches.

Back-of-envelope arithmetic. A forward pass costs about 2 times the non-embedding parameters (about 0.3 billion) times the tokens. A CPU VM of 16 vCPU delivers perhaps 0.2 to 0.5 TFLOPS in practice; a data-centre inference GPU (T4, L4, A10 class) delivers tens of TFLOPS in float16. These figures are assumptions to check by benchmark.

| Workload | Compute | CPU (16 vCPU) | GPU (L4 or A10 class) |
| --- | --- | --- | --- |
| Query embedding (about 20 tokens) | about 12 GFLOP | tens to low hundreds of ms including overhead: acceptable | a few ms |
| Rerank 50 chunks of about 300 tokens | about 9 TFLOP | tens of seconds: **not acceptable** in an interactive path | well under a second |
| Rerank 20 chunks of about 256 tokens | about 3 TFLOP | about 10 s: still too slow | about 100 to 200 ms |
| Full reindex of 400,000 chunks (about 256 tokens) | about 60 PFLOP | about 1.5 to 3.5 days | about 1 to 2 hours |

Conclusions (proposal):

- Query-time embedding is fine on CPU.
- A reranker in the interactive path, with a p95 latency target, needs a GPU in PP and PROD. On CPU only, the candidate list would have to drop to roughly 5 to 10 short passages, with an int8-quantised or ONNX model, which reduces the retrieval quality the reranker exists for.
- A model change forces a full re-embed of every site. On CPU that is days per large site (arithmetic above), on GPU about an hour or two. This is the stronger argument: it makes the model-upgrade path and the recovery from a lost index practical.
- If no GPU can be provided: ship CPU-only with rerank off or limited to a small candidate set, accept the degraded relevance, and let the eval suite state what that costs (governance.md section 5 already covers "reranker down" as fused order). That option is a business decision, `TBD`.
- INT and QA: CPU-only inference VMs, enough to run the functional and quality parts of the eval. Latency and cost-per-answer targets are asserted at PP (GPU), not at QA.
- PROD: two inference nodes so one can be patched. One node is acceptable at launch if the fallbacks hold (BM25 only, no rerank) and a second follows.
- GPU on Rocky 9: a GPU needs host passthrough or vGPU in vSphere, and the proprietary driver and CUDA packages are not in Tink's standard repo set (appstream, artifactory, baseos, crb, epel, extras, katello-tools, puppet8). They would have to be mirrored through Artifactory and Katello so the hosts stay Puppet-managed. Whether either datacenter has GPU hardware: unknown, `TBD`.
- Serving: the inference unit is a separate service (own systemd unit, own host class), called by the API and workers over the private network with authentication and per-call timeouts. A purpose-built embedding server or a small FastAPI service around the models are both candidates: decide in the core ADR.
- Weights: model files are versioned artifacts in Artifactory with a recorded SHA-256, deployed from there. Hosts never download models from the public internet at runtime. The model version is recorded per chunk (plan) and in the logs.

## 5. LLM hosting: `TBD` (in-house provider)

Interim (Decided by the project owner, 2026-12-03.): the LLM is Claude through the Anthropic API (ADR-0004), an external service, so there is no LLM host to size and nothing to place in KO or IDS. The core needs outbound HTTPS from the API and worker VMs to Anthropic's API, through whatever egress proxy and allow-list the platform team requires (open point for the platform team), and the API key from Vault (section 9.1). Queries and excerpts leave Quebec: acceptable for local development and QA on public content, production use needs the privacy sign-off (governance section 7).

The plan's in-house LLM is "not known yet" and not accessible yet (Decisions). Nothing here may be sized for it until the LLM ADR answers the following. The ADR owner should supply them, DevOps will then size and place the host.

| Question | Why hosting needs it |
| --- | --- |
| Endpoint, protocol, auth method | Network rules, Vault path, health check |
| Hosting location (KO, IDS or elsewhere) | Residency (governance.md section 7). Outside Quebec means a transfer assessment before use. |
| Context window | Sets the token cap per answer (governance.md section 3) |
| Streaming support (SSE or equivalent) | The answer endpoint streams; a non-streaming LLM breaks the contract |
| Throughput and concurrency (tokens per second, parallel streams) | Capacity and rate-limit numbers |
| Which environments get a model | See below |
| Who operates it and under what SLA | On-call and dependency-failure paths |

Sizing input for later: required output throughput is roughly the answer rate times output tokens. The planning figure of 1 answer/s (the per-tenant cap in governance.md) at 500 output tokens is 500 tokens/s at peak for one large site, and ten tenants at their caps would be several times that, a heavy load for one GPU. That is the reason for the caching, the caps and the per-site limits in governance.md, and it is the first number to challenge in the ADR.

Environments (proposal): one shared non-production LLM endpoint for INT and QA, with a separate tenant for eval traffic, and a production-class endpoint for PP and PROD. PP exercises the same model and settings as PROD so the cost and latency gates mean something. If PP and PROD share one LLM endpoint, a PP eval run can starve live answers: schedule heavy evals off-peak or rate-limit them. `TBD`.

## 6. Network: NetScaler, Varnish, proxy routes

### 6.1 NetScaler

Standard naming (environment bare, no instance number; `ko`/`ids` picks the datacenter; short client token as used by the network labels):

- CS vserver `ko-<env>-<client>-<system>_cs_<proto>`; LB vserver `ko-<env>-<client>-<tier>_<proto>`; service group `ko-<env>-<client>-<tier>_svcgrp-<proto>`; CS policy `ko-<env>-<client>-<tier>-<proto>-rule`. `ids-` replaces `ko-` for PP and PROD.
- Change order: server, service group, LB vserver (SSL, with its own certkey), CS policy, CS vservers. Then `apply acls` and `save config`. Verify names against the real `add ...` block, never a diagram. Certkey names encode expiry, so bind the live name.
- Cache-fronted sites take plain HTTP on the TLS port; this service is not cache-fronted, so the NetScaler re-encrypts or not per the house profile for non-cache stacks (to confirm with the network team). An HTTP monitor needs an explicit `Host:` header and should hit `/ready`.
- Client-IP insertion goes on the service group.

Proposed entry points (proposal):

| Path | Who calls | Exposure |
| --- | --- | --- |
| Plugin proxy to core (search, answer, documents) | The client site's web servers (PHP) with the secret site key | **Internal VIP** only, outside the public CS. Platform standard: never put an ungated back LB on a public VIP; the server-to-server hop uses an internal VIP. |
| Plugin-less demo and crawler sites (search-only public key) | Browser | A public CS vserver for the demo hostname, restricted to the search-only routes, with the domain check on the key and per-visitor limits. Only needed from Phase 1 for the demo. PP vservers are auth-gated by convention. |
| Monitoring | Alloy, PRTG, Grafana | `/health`, `/ready`, `/metrics` on the internal network only |

Streaming: the NetScaler must not buffer or compress `text/event-stream` responses on the answer route. Verify with a streamed-answer test at PP: first token must arrive well before the last (this is the Phase 2 exit check, so it is wired into the PP gate in section 7). Whether the house LB profile compresses event streams: Assumption, to check with the network team.

Silo deploys (zero-downtime): the two PROD API nodes are tagged `prod-web-1` and `prod-web-2` in `project.yaml`; each silo disables then enables its NetScaler member, and the re-enable must be the part that succeeds. Migrations (index mappings, tenant schema) run once.

### 6.2 Apache in front of the API

Standard vhost pair. For the answer route add, in the HTTPS vhost: no response buffering and no compression on `text/event-stream` (for example a `ProxyPass` with `flushpackets=on`, no `mod_deflate` for that type; confirm the exact directives against the installed Apache). The app also sends an explicit no-buffering and no-cache response header set. Required modules: `ssl`, `proxy`, `proxy_http`, `rewrite`, `headers`, `alias`.

### 6.3 Varnish bypass for the plugin proxy routes

The core is not placed behind Varnish: its responses are not cacheable and it is not a cache-fronted site. The bypass applies to the client sites that host the plugin proxy routes (plan Phase 2: "routes bypass page cache and Varnish"; Cross-cutting: "Caching").

- On every client web stack that runs Varnish, the proxy route prefix gets a `pass` rule and streaming is not buffered; the same routes are excluded from the CMS page cache. The route prefix is `TBD` (OpenAPI/ADR). Example intent: requests whose path starts with the proxy prefix `return (pass)`, with no gzip on the stream.
- Managed in Puppet through Hiera data per client and environment, committed to every branch the host's Puppet environment reads (a change one env reads still goes to every branch). Noted in the Puppet traps: the Varnish drop-in is Puppet-managed, and a hand-edited VCL does not survive a rebuild.
- Tested in PP, not assumed: a buffered answer is the plan's named risk. The PP gate in section 7 includes a streaming check through the real client stack (PHP-FPM, Apache, Varnish, NetScaler).
- Per-visitor rate limits need the end-user IP: the client-site proxy works out the real client address on the CMS side (trusted `X-Forwarded-For` handling with a configured hop count, since NetScaler and Varnish both append to it) and forwards it to the core in a dedicated `X-End-User-IP` header, which the core honours only with a secret site key (ADR-0003, governance.md section 4). The hop count is a per-client-stack setting, checked at PP.

## 7. CI/CD: Jenkins, build once, INT to QA to PP to PROD

Standard: Continuous Delivery with manual gates, never Continuous Deployment. Build once and promote the same artifact. Never import data into PROD.

### 7.1 Pipeline shape

| Item | Detail |
| --- | --- |
| Masters | `jenkins` runs INT, QA, build, promote and build-pr. The restricted `jenkins-prod` runs PP and PROD (and DR if added). |
| Job paths | `<client>/<project>/<branch>/<env>/<job>`, env bare (`qa`). Track 1 is `master`. |
| Config | `resources/projects/config/<client>/<project>/{project.yaml, <env>/*.yaml}`. `prod/` holds deploy and export steps only, no import jobs. Separate PRs for config, runtime and step changes. A designated maintainer approves; add them as reviewer at creation. Never commit credentials. |
| Build stages | `checkout`, `build`, `archive`, `upload`, `scan`. One publishing `artifactory-upload` per build. |
| Deploy stages | `backup`, `download`, `deploy`, `migration`, `clear-cache`, `post-deploy`, `cleanup`. The migration stage name is always `migration`. |
| Artifact | One tarball per build in Artifactory (`<project-key>-<branch>`, the build number is the release version): the application code, a wheelhouse of pinned wheels, the prompt files, the eval harness and its config (not the eval data, which lives in the repo and is checked out). Python dependencies pinned with hashes in `requirements.txt`; deploy installs offline from the wheelhouse with `--require-hashes`, so every environment runs the same bytes. |
| Models | Embedding and reranker weights are separate versioned artifacts (section 4.4), referenced by version in config. Not rebuilt per environment. |
| Python build support | Whether the pipeline library already has a Python/FastAPI build and systemd deploy shape: Assumption. If not, the step change is its own PR to the pipeline repo. |
| Secrets in the pipeline | Vault placeholders only (`%VAULT:field%`), never values. Values never in argv or logs. |
| Rollback | Redeploy the previous version from Artifactory. After `decompress` the previous release directory is gone, so the runbook says so beforehand. Index mappings follow expand-contract. Prompt versions roll back with the artifact. A model-change reindex keeps the old index for a defined window (proposal: 14 days) so the alias can switch back. |

### 7.2 Gates per environment

The eval suite is the Phase 0 query set (50+ real FR and EN queries) measuring recall@5, answer citation accuracy, p95 latency and cost per answer against the Phase 0 targets (numbers set by the team, `TBD`). It runs as a stage after each deploy and its result gates promotion to the next environment. Every gate must fail when its status is missing: a named-env `require:` gate silently passes a build that has no statuses, so the pipeline checks for the status itself.

| Stage | Trigger | Gates before the artifact moves on |
| --- | --- | --- |
| PR (`build-pr`) | Pull request | Lint and type check, unit tests, contract tests against the OpenAPI spec, SonarQube, secret scan (`gitleaks` or `trufflehog`), dependency audit. For prompt or setting changes: the `admin` approval record check (governance.md section 2) and the prompt-injection cases. |
| Build (`master`) | By hand or by promotion | All PR gates, then Xray scan (`xray_block_critical: true` blocks Critical only: read the whole scan, a High ends the build UNSTABLE and still publishes it). Publish once. A failed build consumes its version. |
| INT (Devs, auto-deploy) | After build | `/health` and `/ready` green after deploy, integration tests on the core against a small corpus, eval smoke (retrieval only: recall@5, FR and EN separately). |
| QA (QA team, auto-promote from INT) | After INT | Full eval run: recall@5 and citation accuracy per language meet the Phase 0 targets and do not regress against the version in PROD; prompt-injection and unsafe-output cases; contract tests with the plugin stubs; WCAG 2.2 AA check on the widget. Latency and cost are recorded but asserted at PP (CPU-only inference at QA). A QA team sign-off. |
| PP (client UAT, DevOps action, `jenkins-prod`) | After QA | Same artifact. Eval re-run on the PP index with GPU inference: all four Phase 0 targets including p95 latency and cost per answer. Streaming check through the real client stack (first token early, nothing buffered). Unpublished-content index audit. Governance records present for every prompt or setting change since the last PROD. Client UAT. |
| PROD (DevOps action, `jenkins-prod`) | After PP | A recorded client GO (a request for a GO is not a GO; read the whole ticket). Fresh Xray summary: Critical is no-go, High needs a recorded decision. Go/no-go checklist: QA deploy succeeded, artifact in Artifactory, newest build on its track. Same build number as the green QA and PP evals. Pre-deploy `backup` stage takes an Elasticsearch snapshot (section 10). Silo deploy. Post-deploy smoke, a synthetic query, and the weekly drift check scheduled. |
| DR | not planned | `TBD` |

Notes:

- The plan's Phase 1 exit criteria say p95 latency and cost per answer are within the Phase 0 targets alongside "demo site live in QA". This plan asserts latency and cost at PP, because QA inference is CPU-only. Either the Phase 1 exit is read as "at PP-class hardware" or QA gets GPU inference: open point 12 (section 11).
- INT and QA share one non-production LLM endpoint (section 5), so the answer part of the eval at INT and QA depends on it being reachable. A failed LLM call in the eval is a gate failure, not a skip.
- Data: PROD's index is built by indexing the site's content through the API, by plugin or crawler. A snapshot or index from a lower environment is never restored into PROD. A snapshot of PROD's own index restored into PROD during a recovery, under an incident record, is the only restore into PROD.
- The client GO for PROD: which client gives it for a shared core is an open point (section 11). Proposal: the product owner for any core change, plus each client whose tenant behaviour changes.
- Handoff clients get a packaged QA build, not a pipeline PROD promotion (standard), which would matter if a client self-hosts later: `TBD`.

## 8. Observability (Grafana)

Standard: Grafana Alloy on every Puppet-managed host ships logs to Loki and metrics to the Prometheus-compatible store, with Grafana on top. Every Alloy pipeline injects `instance`, `client`, `project`, `env`, `sub`. Versions, retention and endpoints are read live (one per datacenter), not quoted from here.

### 8.1 Service contract

`GET /health` (liveness including Elasticsearch, Redis, tenant-store connectivity), `GET /ready` (can accept traffic: index reachable, inference reachable), `GET /metrics` (Prometheus). Plan names `GET /v1/health` for dependency status: keep both, `/v1/health` as the public contract, the unversioned three as the platform contract. Errors are RFC 9457 Problem Details. Logs are structured (`structlog`, `request_id` bound in middleware) with `timestamp`, `level`, `message`, `request_id`, `service_name`.

### 8.2 What the dashboards show

| Plan requirement | Signal | Notes |
| --- | --- | --- |
| Latency | Request duration histogram p50, p95, p99 per endpoint; time to first token and total duration for the answer stream; per-dependency latency (Elasticsearch, embedding, rerank, LLM) | Standard (RED, p50 p95 p99) |
| Error rate | Errors per endpoint and status; per-dependency errors; breaker state per dependency | Standard |
| Tokens | Input and output tokens per request and total, by model | Proposal |
| Cost per request | Derived from tokens and the configured rates (governance.md section 3); recording rule | Proposal |
| No-result rate | Search returning zero results, answers refused for lack of sources | Proposal |
| Degraded rate | Responses served in degraded mode, by `degraded_reason` | Proposal (a sustained rate alerts) |
| Rate limiting | 429 count by scope (tenant, visitor) | Proposal |
| Also standard | DB pool usage, cache hit and miss ratio, queue depth (ingest lag) | Standard |
| Elasticsearch | Cluster status, heap, disk watermarks, shard count, search latency, snapshot success | Proposal |
| Quality | Weekly drift check score per language, eval score per build | Proposal |

### 8.3 Labels

- Metric labels are bounded. Allowed: `endpoint`, `status`, `locale` (`fr`, `en`), `outcome` (`answered`, `degraded`, `no_result`, `error`), `degraded_reason` (the enum in governance.md section 5), `dependency`, `direction` (`in`, `out`), `model`.
- `tenant`: needed for cost per site and the per-tenant cost alert, but a site ID is an ID and the standard keeps IDs out of metric labels unless the set is demonstrably bounded. Proposal: allow `tenant` on the token, cost and rate-limit metrics only, because the set is bounded by onboarding (capped at about 100 sites), recorded as an exception for the reviewer. Never `visitor`, `query`, `request_id` or URLs in a metric label.
- Loki stream labels: bounded enums only (`level`, the five platform labels). `tenant_id`, `prompt_version`, `model`, `duration_ms`, `token_count`, `document_id`, `request_id` are structured metadata, not labels. Never an empty-valued label.
- No query text, prompt, completion or visitor identifier in any log line, label or trace attribute (governance.md section 6).
- A new Alloy pipeline for this service: the existing application pipelines cover Drupal, Craft, Laravel, Java, Django, Next.js and Node.js, not FastAPI. Either a new numbered `alloy` template or routing through an existing generic one is needed, reviewed against the cardinality rule first. Assumption: no existing pipeline fits.

### 8.4 Traces: plugin to core to LLM, a gap

The plan commits to "traces across plugin → core → LLM". Tink's observability standard says no tracing backend is deployed and traces must not be promised. These conflict. Proposal in two steps:

1. Now, no new platform: propagate a W3C `traceparent` header from the plugin proxy to the core, and on to the inference service and the LLM; log the `trace_id` on every line (the `request_id` can be the same value). A request is then followed across the three hops by querying Loki for the ID. Sample at the entry point (head-based). Name spans after the operation (`search_hybrid`, `rerank`, `llm_organise`, `llm_summarise`), not the class.
2. A trace backend and the OpenTelemetry exporter in the core: a platform decision, `TBD`. Until it exists the plugin to core to LLM "traces" are log correlation, and the cross-cutting row in the plan should say so. Needs a decision and a sign-off from the platform team.

The plugin side (PHP) must forward `traceparent` and add it to its own logs: a requirement to carry into the Phase 2 and 3 adapter work.

### 8.5 Alerts

Routed through the documented on-call path (incident-standards), never Grafana OnCall, no PII in payloads. The alert-rule inventory and silencing are not documented at Tink: this plan assumes Grafana alert rules on the Prometheus-compatible store with Alertmanager silencing for maintenance. Rules (proposal):

- cost burn at 2 times normal over 1 hour (governance.md section 10);
- p95 answer and search latency above the Phase 0 targets for a sustained window;
- error rate above a threshold, per endpoint;
- degraded rate above a threshold for a sustained window;
- Elasticsearch status not green, disk above the low watermark, a failed or missing snapshot;
- inference or LLM breaker open;
- ingest queue depth growing, no document updates from a tenant that normally has them;
- weekly drift check below baseline.

Logs and metrics also serve as ISO 27001 evidence (A.8.15, A.8.16); retention minimums are in governance.md section 8.

## 9. Secrets and site API keys

Standard: credentials never in Git. Git, Hiera and pipeline YAML hold Vault paths, not values. Secrets are read at runtime from the environment or a file; a missing one fails fast. Keep secrets out of logs and argv. Treat every secret as leaked: rotate on suspicion.

### 9.1 Host and service credentials

Elasticsearch users, Redis password, tenant-store credentials, the initial `admin` password (QA, PP and PROD refuse to start while it is the default or unset, governance section 2), the Anthropic API key and any in-house LLM and inference tokens, signing salts. Vault path in Hiera, value reaches the unit through `EnvironmentFile=` (root-owned, mode `0600`, under `/etc/sysconfig/`). The delivery mechanism has two known traps in Tink's Puppet: a `SECRET_`-prefixed environment value lands in the node's cached catalog, and a `credentials_file` seed is filled by hand once and nothing orders it before the unit on a fresh host. Proposal: fill the environment file through the pipeline's `%VAULT:field%` substitution at deploy, so the value is never in a catalog; confirm with the platform team which mechanism they want. Rotation is: edit Vault, redeploy, and restart the unit (files are read once at boot).

### 9.2 Site API keys (per tenant)

Plan: one secret API key per site, held server-side by the plugin and never sent to the browser; plugin-less sites use a search-only public key limited to the site's domains.

| Rule | Detail | Status |
| --- | --- | --- |
| Format | A recognisable prefix plus a random part, for example `aisk_<random>` for secret and `aisp_<random>` for public keys, so a leak is greppable by `gitleaks` rules. At least 128 bits of randomness from the OS CSPRNG. | Proposal |
| Storage in the core | Only a keyed hash of the key (HMAC with a pepper from Vault), never the key. The key is shown once at creation. | Proposal |
| Storage at the client | In Vault at a path per client, site and environment. The plugin reads it from outside its config export (Phase 2 deliverable: "API key stored outside config export"). Git and Hiera hold the path only. | Standard (Vault path rule) |
| Per environment | A separate key per site per environment. A QA key never works in PROD. | Proposal |
| Scope | Secret key: all routes for that tenant, and the right to forward the end-user IP. Public key: search-only routes, the site's domains (checked by origin), per-visitor limits. | Standard (plan) |
| Rotation | Overlap of two valid keys per tenant, new key issued, plugin switched, old key revoked after a grace period. Rotate on suspicion, on a staff change, and on a schedule. Interval `TBD`: Tink's rotation cadence is not documented. | Proposal; TBD (cadence) |
| Revocation | Immediate, effective on all API nodes within a minute (a cached key check has a short TTL). | Proposal |
| Logging | Keys never logged; logs carry the tenant ID and, at most, a key identifier (the non-secret prefix and id). | Standard |
| Transport | Over TLS only, in a header, never in a URL or query string. | Standard |
| Leak response | The Law 25 breach path runs in parallel if it exposed query data (incident-standards). | Standard |

Seeded admin accounts and any bootstrap key are rotated after the first deployment.

## 10. Backups: Elasticsearch snapshot policy

The index is derived data: a site can be re-indexed from its source. But re-embedding is costly (days per large site on CPU, section 4.4), so snapshots make recovery fast. The index holds public content only; the query log is a separate store (governance.md section 8) and is not in the snapshots.

| Item | Proposal |
| --- | --- |
| Mechanism | Elasticsearch snapshot lifecycle management (SLM), available on the Basic licence. |
| Repository | A shared filesystem repository on an NFS host (Foreman role `NFS`), or S3-compatible object storage if the platform offers it (Tink's database backups copy to object storage). Choice: `TBD`. Never on the same disk as the data. |
| Schedule | PROD and PP: daily at an off-peak time. INT and QA: weekly, or none (the index is rebuildable from the eval corpus). |
| Retention | PROD: keep 30 daily snapshots, minimum 7, maximum 60. PP: 7. This mirrors the database backup chain's 30-day local copy. |
| Off-host copy | Copy PROD snapshots to the opposite datacenter (IDS to KO) so a datacenter loss leaves a restorable copy. Both are in Quebec (residency). `TBD`: tooling and retention (the database chain keeps 90 days off-host). |
| Event snapshots | Always before: an Elasticsearch upgrade, a mapping change, an embedding-model reindex and alias switch, and the PROD deploy stage (`backup`). |
| Monitoring | Alert on a failed or missing snapshot (section 8.5). Snapshot results go to Loki as structured logs. A silent failed backup is the finding to avoid. |
| Restore test | Quarterly: restore the latest PROD snapshot into a non-production cluster, run the eval retrieval smoke on it, record the result and the time taken. This is the only evidence a backup works. |
| Restore into PROD | Only a snapshot of PROD's own index, only during a recovery, under an incident record. A snapshot from a lower environment is never restored into PROD. |
| RPO and RTO | RPO: up to 24 hours of index changes, caught up by the plugin sync or a reindex generation (documents refreshed after the snapshot are re-sent). RTO: the restore time of the snapshot, measured in the restore test, plus catch-up. Targets `TBD`. |
| Other state | Tenant store: the Tink database backup chain. Redis: not backed up, rebuildable (queue entries are re-created by a reindex generation). Prompts and config: in Git. Model weights: in Artifactory. Vault: platform. |

## 11. Open points and assumptions to confirm

Open points (need an owner):

1. GPU: does KO or IDS have a vSphere host with a GPU for passthrough or vGPU, and can the NVIDIA driver and CUDA packages be mirrored into the Katello repo set? Without it, the reranker's candidate list is capped and relevance suffers (4.4). Owner: platform team.
2. LLM hosting and capacity: no sizing until the LLM ADR answers section 5.
3. Traces: no backend is deployed; the plan's trace commitment needs a platform decision or a rewording (8.4).
4. DR: not in the plan. Does the service need a DR stack in KO? Business decision.
5. PP size and PROD client GO: PP is the client's UAT. For a shared core, who signs PP and gives the PROD GO (the product owner, each affected client)?
6. Redis and the tenant store are not in the plan: confirm them in the core ADR or choose alternatives (Elasticsearch system index, no shared store). Locally the tenant store is MariaDB in Docker and the counters are in memory (section 12); MariaDB and Redis stay the hosted proposal.
7. A Python version and the pipeline's Python build and deploy shape (7.1): Tink has no written standard for either.
8. Snapshot repository (NFS or object storage), off-host copy tooling, and retention (section 10).
9. Alloy pipeline for a FastAPI service (8.3), and where alert rules live (8.5).
10. NetScaler: internal VIP for the plugin proxy hop, public CS only for the demo site, no buffering or compression on event streams (6.1).
11. Key rotation cadence and secret delivery mechanism (section 9).
12. Where latency and cost targets are asserted: QA (plan, Phase 1 exit) or PP (this plan, section 7.2). Also the measurement point, which `targets.md` leaves open.
13. Hop count for the real client address on each client stack, set on the plugin proxy side (ADR-0003); and how the core gets the client address for public-key calls through NetScaler and Apache (the socket address, per ADR-0003).

Assumptions that could not be confirmed from the standards (all marked above): the `tink` client token and tier tokens for host names; custom VM sizes beyond the presets; user `apache` for the Python service; Redis and MariaDB as supporting stores; traffic and corpus numbers in 4.1 and the GPU/CPU throughput figures in 4.4 (arithmetic from model size and typical hardware, not benchmarks); `flushpackets` and the Apache directives for streaming; Loki and Prometheus retention; the existing NetScaler profile behaviour on event streams.

No Tink standard was found for sizing AI inference, for LLM hosting, or for a Python runtime version: these are gaps in the standards, reported as such rather than invented.

## 12. Local development (Phase 1)

Decided by the project owner, 2026-12-03. Phase 1 is developed locally, with the search engine and the tenant store (MariaDB, updated 2026-12-08) in containers. Nothing here is a hosted-environment design; sections 2 to 11 remain the target.

| Concern | Local development | Hosted environments (INT, QA, PP, PROD) |
| --- | --- | --- |
| Elasticsearch | Docker, official image | Section 4.3 |
| Core service | Local Python virtualenv, no container | Section 4.2 |
| Tenants and API keys | MariaDB in Docker, official `mariadb` image pinned to an LTS (12.3.x), `utf8mb4`, `READ-COMMITTED`, published on 127.0.0.1 only; SQLite file as a fallback (and in-memory SQLite in the tests) | MariaDB, through the same DB layer |
| Rate-limit counters | In memory, single process | Redis, behind an interface |
| LLM | Claude through the Anthropic API (ADR-0004): official `anthropic` SDK, default model `claude-opus-5-5`, configurable per site, streaming, `output_config.effort` `low`. API key from the local environment, never committed. | Same provider, key from Vault; in-house LLM later through the same interface |
| Embedder | bge-m3 on CPU (`EMBEDDER=bge-m3`: dense, 1,024 dimensions, CPU-only PyTorch, model from the local Hugging Face cache; approved 2026-12-04). The deterministic feature-hashing stand-in stays selectable for tests and quick runs | bge-m3, weights from Artifactory loaded from a mounted path in offline mode (section 4.4, core/README.md) |
| Reranker | No-op or lexical stand-in (bge-reranker-v2-m3 is not approved) | bge-reranker-v2-m3, once approved |
| Admin account | Seeded `admin` / `admin` | Set at bootstrap from a secret; start-up is refused while it is the default or unset (QA, PP, PROD) |
| Eval content | Local instance of the VIA Rail site, provided by the project owner (`eval/README.md`) | Per environment |

Rules for the local stack:

- The DB layer and the rate limiter sit behind interfaces, so SQLite versus MariaDB and in-memory versus Redis are configuration. Local MariaDB is a throwaway developer database (app user `aisearch@%`, passwords from the git-ignored `.env`), not the hosted account model (`{env}_{client}_{app}`, Vault, DDL by a separate migration user). Existing tenants and keys in `core/aisearch.db` are not migrated: recreate them. MariaDB `DATETIME` stores whole seconds. A single process shares one in-memory counter, so the local limiter does not test multi-node behaviour: that is asserted in a hosted environment.
- The local `admin` / `admin` seed is only created when the environment is `local`. A test checks that QA, PP and PROD configuration with a default or empty admin password fails to start.
- Eval results with the stand-in reranker (or the hashing embedder), and with content-derived queries, are not representative. Relevance and latency targets are not asserted locally (section 7.2).
- Queries are redacted for PII before they reach the Anthropic API, also in development (governance section 6). Use public content only.
- Elasticsearch runs single node, security settings as in the official image defaults for local use. It is bound to localhost and not reused for any other environment.

### 12.1 Measured: bge-m3 on this development machine

Measured 2026-12-04 on the developer machine: 6 CPUs, 15 GB RAM, no GPU (WSL2 on a shared workstation), Python 3.14, PyTorch 2.15.0 CPU build, transformers 5.26.0, float32, 6 PyTorch threads, model revision `5617a9f`. Through the real `BgeM3Embedder` (thread hop included), after a warm-up, with `scripts/bench_embedder.py`. The machine was shared with other jobs (load average 2 to 7 on 6 CPUs during the runs), so read these as orders of magnitude, not as a benchmark: the same step varied by a factor of two between runs.

| What | Measured |
| --- | --- |
| First download of the model (2.3 GB, Hugging Face, pinned revision) | 36 s on this connection |
| Import of torch and transformers | 1.5 s |
| Model load, files in the page cache | 3.4 to 5.7 s (the weights are memory-mapped and paged in by the first forward passes) |
| Memory (RSS) | 0.7 GB right after load, about 2.0 GB once in use, peak 2.6 GB while embedding batches of 16 to 32 chunks |
| Query embedding, 50 short queries (2 to 7 words, FR and EN), one at a time | p50 81 to 96 ms, p95 160 to 256 ms (two runs; min 73 ms, max 641 ms) |
| Passage throughput, chunks of 256 words plus a title (about 370 tokens, under the 512 limit) | batch 16: 0.56 to 1.07 chunks/s; batch 32: 0.79 to 1.16 chunks/s (4 runs each, 16 to 96 chunks per run). About one second per chunk, and no consistent gain from 32 within the noise: 16 stays the default |

What it means for this plan:

- Query embedding on CPU is fine, as section 4.4 estimated (tens to low hundreds of ms): the visitor-facing cost is about 0.1 s, and a repeated query costs nothing (the core caches query vectors).
- Ingestion is the slow part: at about 1 chunk/s, 1,000 chunks take about 17 minutes and a 400,000-chunk site about 4.6 days on 6 CPUs. Section 4.4's estimate for the same reindex on 16 vCPU (1.5 to 3.5 days) is the same order if throughput scales with CPUs, which this run does not prove. A crawl pushes documents faster than they can be embedded, so a crawl of a large site is bounded by the embedder, and the first full index of a real site needs hours: plan for it, or use a GPU for ingestion.
- A model change (`index reembed`) is the same cost, once per site.
- Chunk throughput scales with the chunk length, so shorter chunks (the chunker cuts at 256 words) are proportionally cheaper.
- One model copy is about 2 GB resident per process: size the API and worker VMs for one copy per uvicorn worker, or serve the model from a single process (section 4.4, "Serving").

Reproduce: install the `ml` extra and fetch the model (core/README.md, "The bge-m3 embedder"), then run `core/.venv/bin/python scripts/bench_embedder.py` from `core/`. The numbers will move with the machine and its load.
