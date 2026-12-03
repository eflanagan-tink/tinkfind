# AI Search core service

The multi-tenant core of Tink AI Search: FastAPI, `/v1` API from [`docs/api/openapi.yaml`](../docs/api/openapi.yaml)
(the contract of record), tenants and API keys, rate limiting, and the interfaces that ingestion, search,
the LLM, the crawler and the widget plug into.

**Status: ingestion and search.** The write path (`PUT`/`DELETE` documents, `documents:bulk`, reindex by generation),
`/v1/search` (hybrid BM25 + kNN, RRF in the core) and `/v1/health` work against the real Elasticsearch, with
the interim stand-ins for the embedder and reranker (see [Ingestion and search](#ingestion-and-search)).
`/v1/answer` still answers `501` problem+json until the LLM work item fills it in (see
[Extension points](#extension-points)).

## Setup

Needs Python 3.12 or later (developed on 3.14) and Docker (Elasticsearch only).

```bash
# 1. From the repo root: .env with a generated Elasticsearch password, then Elasticsearch.
scripts/init-env.sh
docker compose up -d            # single-node Elasticsearch 9.3.0, 127.0.0.1:9200, ~1 GB heap
docker compose ps               # wait for "healthy"

# 2. The service.
cd core
python3 -m venv .venv           # on Debian/Ubuntu this needs the python3-venv package
.venv/bin/python -m pip install --no-deps --require-hashes -r requirements-dev.txt
.venv/bin/python -m pip install -e . --no-deps
```

Use `--no-deps` with the lock files: they list every transitive dependency with hashes, so nothing is
resolved at install time. Without it, `pip install --require-hashes -r requirements-dev.txt` fails: pip-tools
(a dev dependency) pulls in `setuptools`, which `pip-compile` leaves out of the lock as an "unsafe" package, so
pip finds an unpinned requirement. The alternative is to add `--allow-unsafe` to the two `pip-compile` commands
below, which pins and hashes `setuptools` (and `pip`) in the files; then plain `--require-hashes` works.

`requirements.txt` (runtime) and `requirements-dev.txt` are compiled with hashes from the exact pins in
`pyproject.toml`: `pip-compile --generate-hashes --strip-extras pyproject.toml -o requirements.txt` and
`pip-compile --generate-hashes --extra dev pyproject.toml -o requirements-dev.txt`.

Elasticsearch runs with security on. The `elastic` password is `ELASTIC_PASSWORD` in the git-ignored
repo-root `.env` (docker compose reads it); the core reads the same value as `ELASTICSEARCH_PASSWORD`.

## Configuration

Environment variables, or `../.env` (repo root, shared with docker compose) then `core/.env` as an override.
[`.env.example`](../.env.example) lists them all.

| Variable | Default | Meaning |
| --- | --- | --- |
| `APP_ENV` | `local` | `local`, `int`, `qa`, `pp`, `prod`. Outside `local` the app **refuses to start** unless `ADMIN_PASSWORD` is set and is not `admin` |
| `DATABASE_URL` | `sqlite:///./aisearch.db` | Tenant and key store (SQLAlchemy URL; MariaDB later) |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | `admin`, `admin` (local only) | The one admin account |
| `INDEX_BACKEND`, `EMBEDDER` (`hashing`), `RERANKER` (`none`, `lexical`), `LLM_PROVIDER`, `RATE_LIMITER`, `SOURCE_CONNECTOR` | `elasticsearch`, `hashing`, `none`, `stub`, `memory`, `sitemap` | Implementation to use, by name |
| `ELASTICSEARCH_URL`, `ELASTICSEARCH_USERNAME`, `ELASTICSEARCH_PASSWORD` | local ES | Elasticsearch access |
| `ELASTICSEARCH_TIMEOUT_SECONDS`, `ELASTICSEARCH_REPLICAS` | `30`, `0` | Request timeout; replicas of a new site index (0 on a single node, 1 in production) |
| `RATE_LIMIT_*` | governance.md section 4 | Per-site and per-visitor limits |
| `LOG_LEVEL` | `INFO` | JSON logs on stdout |

## Run

```bash
cd core
.venv/bin/uvicorn aisearch.app:create_app --factory --no-proxy-headers --port 8000
curl -s localhost:8000/v1/health        # {"status":"ok", ... "index":{"status":"up"} ...}
```

`--no-proxy-headers` matters locally: the core must use the real socket address for public-key visitors
(ADR-0003). Behind Apache or NetScaler in a deployed environment, how the core learns the client address for
public-key calls is an open platform point (docs/README.md, Platform 4); do not enable `--forwarded-allow-ips`
without settling it. In `local`, interactive docs are at `/docs`.

Platform endpoints outside `/v1`: `/health` (liveness with all dependencies), `/ready`, `/metrics` (Prometheus).

## Create a tenant

A tenant is one site: its own index alias, its allowed domains and locales, its keys.

```bash
cd core
.venv/bin/python -m aisearch.cli tenant create "VIA Rail demo" -d demo.example.com -d "*.demo.example.com" --public-key
.venv/bin/python -m aisearch.cli tenant list
.venv/bin/python -m aisearch.cli key rotate via-rail-demo secret --grace-minutes 30
.venv/bin/python -m aisearch.cli key revoke via-rail-demo <key-id>
```

The plaintext keys (`aisk_…` secret, `aipk_…` public) are printed **once**; only a SHA-256 of the secret part
is stored. The same operations over HTTP Basic (`admin` / `admin` locally), not part of the public contract:

```bash
curl -u admin:admin -X POST localhost:8000/admin/tenants -H 'content-type: application/json' \
  -d '{"name":"VIA Rail demo","allowed_domains":["demo.example.com"],"issue_public_key":true}'
# GET /admin/tenants, GET|PATCH /admin/tenants/{id-or-slug},
# POST /admin/tenants/{ref}/keys, POST /admin/tenants/{ref}/keys/rotate, DELETE /admin/tenants/{ref}/keys/{key-id}
```

Key rules (openapi.yaml): the secret key goes in `Authorization: Bearer`, never in a browser. The public key
goes in `X-Search-Key`, works on `/v1/search` and `/v1/answer` only, and only from an `Origin` (or `Referer`)
on the site's domains. `*.example.com` matches subdomains only; register the bare domain too.

Outside `APP_ENV=local` the tables are not created at startup: run `python -m aisearch.cli init-db` once.

## Tests and lint

```bash
cd core
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

Tests drive the real ASGI app through `httpx.AsyncClient` with an in-memory SQLite store. Most need no
Elasticsearch: `tests/memory_index.py` is a small in-memory index backend. `tests/test_elasticsearch_integration.py`
(marked `integration`) tests the real backend and upsert-to-search against the local Elasticsearch, using throwaway
`zz-test-<random>` indexes it deletes afterwards; it skips itself when Elasticsearch is not reachable
(`pytest -m "not integration"` leaves it out).

## Layout

```
aisearch/
  app.py            app factory (startup guard, wiring, middleware)
  config.py         pydantic-settings, check_startup() (admin password guard)
  interfaces.py     the abstract interfaces (see below)
  models.py         canonical Document, Hit, answer events, Chunk, Passage, ...
  registry.py       name -> implementation, from configuration
  services.py       wired components of a running app
  auth.py           key scopes, Origin check, Principal
  errors.py         AppError family -> problem+json
  api/              routers (v1/, admin.py, platform.py), deps, schemas, problems, sse, middleware
  tenants/          tenant and key tables, key hashing, TenantService, domains
  ratelimit/        in-memory limiter, visitor identity, per-endpoint policy
  llm/stub.py       stub LLM provider
  backends/elasticsearch.py   IndexBackend on Elasticsearch (Basic licence: BM25 and kNN, no RRF/ELSER)
  embedders/hashing.py        interim feature-hashing embedder (stand-in for bge-m3)
  rerankers/lexical.py        interim lexical reranker (stand-in for bge-reranker)
  ingestion/          clean.py (HTML to text), chunking.py, service.py (validate, embed, upsert, reindex)
  retrieval.py        retrieve(): BM25 + kNN, RRF fusion, optional rerank
  searching.py        /v1/search: hits per document, snippets, cursor
  text.py             folding, tokens and stop words shared by the stand-ins
  cli.py            admin CLI
```

## Ingestion and search

**Write path** (`aisearch/ingestion/`). A document is cleaned defensively (markup, scripts, hidden text and data URIs
removed, entities decoded, NFC, whitespace normalised; a body or title that is empty afterwards is a 422), cut into
chunks of up to 256 words with 32 words of overlap, embedded with the title prefixed to each chunk, and written
with all chunks of the id replaced (a shorter new page leaves no old tail). `PUT` is synchronous and answers 201 or
200; `documents:bulk` validates per document (`rejected[]` with the problem and the JSON pointer into the request;
later duplicates of an id in a batch are rejected too) and the batch limits are the request model's (500 documents,
200 000 characters per body) plus the 16 MiB body limit, enforced from `Content-Length` and, for chunked uploads,
from the bytes read.

**Index** (`aisearch/backends/elasticsearch.py`). Per site, `<alias>-v1-<model_version>` behind the alias
`<prefix>-<tenant slug>`, with `french`-style (`fr_text`) and English (`en_text`) analyzers chosen by locale, a 1024
dimension cosine `dense_vector` (HNSW), keyword fields and a `flattened` `taxonomy`. The embedding model version is
recorded in the mapping and `ensure_index` refuses an index of another model. Generation state is kept in
`<alias>-generations` (shared by all API nodes). Searches see writes after about a second (Elasticsearch refresh).

**Retrieval** (`aisearch/retrieval.py`). `retrieve(services, site, RetrievalQuery) -> list[Passage]` runs BM25 and kNN
as separate requests filtered by locale (and types, taxonomy), fuses them with RRF (k=60) and, when `RERANKER` is not
`none`, reranks the top 100. The docstring of that module is the contract the `/v1/answer` work item builds on;
`aisearch.searching.collapse_to_hits` turns passages into the API's hits.

**The stand-ins are not the target** (ADR-0002, "Interim stand-ins"). `EMBEDDER=hashing` is deterministic feature
hashing: it finds shared words and word forms, not meaning, and not across languages. `RERANKER=lexical` rereads
term overlap. Eval numbers measured with them are not representative. Moving to bge-m3 is a re-embed into a new
index and an alias switch; the model version check keeps the two from mixing.

## Extension points

Each follow-up work item implements an interface, registers it by name in `aisearch/registry.py` (one line, or
`registry.register(...)` from its module) and selects it with the environment variable. The app does not change.
Read the docstrings in [`aisearch/interfaces.py`](aisearch/interfaces.py): they are the specification. Common
rules: methods are `async`; build with `from_settings(settings)`; release in `aclose()`; address only
`site.index_alias`; never log keys, document bodies or query text at INFO.

| Interface | Selected by | Implement in | What an implementation must do |
| --- | --- | --- | --- |
| `IndexBackend` | `INDEX_BACKEND` | `aisearch/backends/elasticsearch.py` (done) | One index per site behind `site.index_alias`; `upsert_document` replaces **all** chunks of a document id; `delete_document`, `delete_documents(doc_type, locale)` (returns documents, not chunks); `mark_generation` and `purge_stale` with the refreshed-in-generation rule and persisted, shared state (404 if never marked, 409 after completion, idempotent); `bm25_search` and `knn_search` as separate calls with locale, type and taxonomy filters, fusion and rerank stay in the core; one embedding model version per index; `health` never raises |
| `Embedder` | `EMBEDDER` (`hashing`, `bge-m3`) | `aisearch/embedders/hashing.py` (done: deterministic, no model download), later `bge_m3.py` | `embed(texts, kind)` returns one vector per text in order, `dimensions` floats each; expose `model_version` and `dimensions`; no CPU-bound work on the event loop; no text leaves Tink hosting |
| `Reranker` | `RERANKER` (`none`, `lexical`, `bge-reranker`) | `aisearch/rerankers/lexical.py` (done, stand-in), later `bge.py` | `rerank(query, passages, top_k)` returns at most `top_k` passages best first. `none` means no reranker (the registry returns `None`) |
| `LLMProvider` | `LLM_PROVIDER` (`stub`, `claude`) | `aisearch/llm/claude.py` (stub: `aisearch/llm/stub.py`) | `stream_answer(AnswerInput)` yields group, summary delta and citation events plus a final usage event; raise `LLMError` subclasses (they become degraded answers, not HTTP errors); `health` never raises and spends no tokens. The core adds `results` and `done`, validates citations against the retrieved set, and owns degraded mode. Framing helpers: `aisearch/api/sse.py` |
| `SourceConnector` | `SOURCE_CONNECTOR` (`sitemap`) | `aisearch/connectors/sitemap.py` | `iter_documents(site, since)` yields canonical `Document`s with `access="public"`, skipping empty pages and never aborting on one bad page; the caller sends them to `/v1/documents:bulk` with a generation, then completes it |
| `RateLimiter` | `RATE_LIMITER` (`memory`) | `aisearch/ratelimit/memory.py` (a Redis one later) | `hit(checks)` charges all checks atomically or none, returns the longest `Retry-After`; counters shared across API nodes in production; keys never hold a raw IP |

The endpoints are in `aisearch/api/v1/documents.py` and `aisearch/api/v1/search.py`; handlers stay thin and call a
service. Authentication, scope enforcement, rate limits and request validation are wired through `SecretPrincipal`,
`BulkPrincipal`, `SearchPrincipal` and `AnswerPrincipal`; `principal.site` is the `SiteRef` for the interfaces. What
is left is `/v1/answer`: call `aisearch.retrieval.retrieve`, send `SSE_HEADERS`, a keepalive comment every 15 s, and
the `error` event for failures after the stream has started.

## Logging and privacy

JSON lines with `timestamp`, `level`, `message`, `request_id`, `service_name`. The request id is echoed from
`X-Request-Id` (1 to 64 of `A-Za-z0-9._-`) or generated, and returned on every response. Values of sensitive keys
(`query`, `api_key`, `authorization`, `ip`, ...) are replaced by `[redacted]` at every level. The request line has
method, path (no query string), status, duration and tenant id, nothing else. Visitor addresses are only ever used
as a salted, daily-rotating hash in the rate limiter.
