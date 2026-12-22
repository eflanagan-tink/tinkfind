# AI Search core service

The multi-tenant core of Tink AI Search: FastAPI, `/v1` API from [`docs/api/openapi.yaml`](../docs/api/openapi.yaml)
(the contract of record), tenants and API keys, rate limiting, and the interfaces that ingestion, search,
the LLM, the crawler and the widget plug into.

**Status: ingestion and search.** The write path (`PUT`/`DELETE` documents, `documents:bulk`, reindex by generation),
`/v1/search` (hybrid BM25 + kNN, RRF in the core) and `/v1/health` work against the real Elasticsearch, with
the hashing stand-in or the real bge-m3 embedder, and the lexical stand-in reranker (see
[Ingestion and search](#ingestion-and-search) and [The bge-m3 embedder](#the-bge-m3-embedder)).
`/v1/answer` streams results and a cited summary (see [Answers](#answers)); the pluggable parts are in
[Extension points](#extension-points).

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
`pip-compile --generate-hashes --extra dev pyproject.toml -o requirements-dev.txt`. `requirements-ml.txt` is the
third lock, for the optional real embedder: see [The bge-m3 embedder](#the-bge-m3-embedder).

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
| `INDEX_BACKEND`, `EMBEDDER` (`hashing`, `bge-m3`), `RERANKER` (`none`, `lexical`), `LLM_PROVIDER` (`stub`, `claude`, `claude-code`), `RATE_LIMITER` | `elasticsearch`, `hashing`, `none`, `stub`, `memory` | Implementation to use, by name (an unknown name stops the start and lists the available ones) |
| `EMBEDDER_MODEL`, `EMBEDDER_MODEL_REVISION` | `BAAI/bge-m3`, a pinned commit | `EMBEDDER=bge-m3` only. The Hugging Face id and the revision to load; the revision is pinned because the weights are a `.bin` (pickle) file, so what runs is the approved commit (empty: follow `main`) |
| `EMBEDDER_MODEL_PATH`, `EMBEDDER_CACHE_DIR`, `EMBEDDER_OFFLINE` | unset, unset (`HF_HOME`), `false` | A local model directory (a mirror: wins over the id, never touches the network); the Hugging Face cache (default `HF_HOME`, else `~/.cache/huggingface`, outside the repo); never reach the Hub (the model must be cached) |
| `EMBEDDER_MAX_SEQ_LENGTH`, `EMBEDDER_QUERY_MAX_SEQ_LENGTH`, `EMBEDDER_BATCH_SIZE`, `EMBEDDER_THREADS`, `EMBEDDER_PRELOAD` | `512`, `128`, `16`, unset (one per CPU), `true` | Tokens kept per chunk and per query; chunks per forward pass; PyTorch threads; load the model at start so a bad setup stops the start (`false`: first use) |
| `ELASTICSEARCH_URL`, `ELASTICSEARCH_USERNAME`, `ELASTICSEARCH_PASSWORD` | local ES | Elasticsearch access |
| `ELASTICSEARCH_TIMEOUT_SECONDS`, `ELASTICSEARCH_REPLICAS` | `30`, `0` | Request timeout; replicas of a new site index (0 on a single node, 1 in production) |
| `RATE_LIMIT_*` | governance.md section 4 | Per-site and per-visitor limits |
| `ANTHROPIC_API_KEY` | none | Read by the Anthropic SDK itself (or an `ant auth login` profile) when `LLM_PROVIDER=claude`. Without credentials answers are degraded (`llm_unavailable`). Never logged |
| `LLM_MODEL`, `LLM_SITE_MODELS` | `claude-opus-5-5`, `{}` | Global default model, and a per-site override by tenant slug as JSON (`{"demo": "claude-sonnet-5-5"}`). Both providers use them |
| `LLM_EFFORT`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_MAX_INPUT_TOKENS`, `LLM_MAX_PASSAGES` | `low`, `4096`, `6000`, `8` | Opus 5.5 cannot disable thinking, so effort `low` is the latency control; the output cap counts thinking tokens (governance section 3) |
| `LLM_FIRST_TOKEN_TIMEOUT_SECONDS`, `LLM_TOTAL_TIMEOUT_SECONDS` | `5`, `20` | Past either, the answer is degraded (`llm_timeout`). Not used by the `claude-code` provider, which has its own (next rows) |
| `CLAUDE_CODE_PATH` | `claude` | `LLM_PROVIDER=claude-code` only (`APP_ENV=local` only): the Claude Code CLI, a name on `PATH` or a full path |
| `LLM_CLAUDE_CODE_FIRST_TOKEN_TIMEOUT_SECONDS`, `LLM_CLAUDE_CODE_TOTAL_TIMEOUT_SECONDS` | `15`, `45` | `claude-code` only, instead of the two above (CLI start-up adds seconds). Past either, degraded (`llm_timeout`) and the process is killed. Measured: first token 1.2 to 1.9 s, whole answer 1.9 to 3.2 s |
| `LLM_DAILY_TOKEN_BUDGET_PER_SITE` | `0` (unlimited) | In memory, per process. Over it: degraded (`budget_exceeded`) |
| `LLM_INPUT_USD_PER_MTOK`, `LLM_OUTPUT_USD_PER_MTOK`, `LLM_CACHE_READ_USD_PER_MTOK`, `LLM_CACHE_WRITE_USD_PER_MTOK` | `4`, `20`, `0.20`, `5` | Rates for the cost metric (Opus 5.5 list prices) |
| `CRAWLER_BASE_URL`, `CRAWLER_ALLOWED_HOSTS`, `CRAWLER_MAX_PAGES`, `CRAWLER_CONCURRENCY`, `CRAWLER_DELAY_SECONDS` | unset | The `crawl` command's defaults, which its options override (`--base-url`, `--allowed-host`, `--max-pages`, `--concurrency`, `--delay`). What neither sets is the crawler's own default: 5000 pages, 4 requests in flight, 0.5 s between requests to a host |
| `MAX_BODY_BYTES`, `MAX_SMALL_BODY_BYTES` | 16 MiB, 64 KiB | Largest request body: `PUT /v1/documents/{id}` and `POST /v1/documents:bulk` take the first, every other route the second (413 problem+json over it) |
| `HEALTH_TIMEOUT_SECONDS`, `HEALTH_CACHE_SECONDS` | `2`, `5` | Deadline of one dependency probe; how long its result is shared by `/health`, `/ready`, `/v1/health` and `/metrics` (`0`: probe every call) |
| `WIDGET_DIR` | the repo's `widget/` | Where the `<ai-search>` modules are served from (see [Widget and demo page](#widget-and-demo-page)) |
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
The core also serves the widget at `/widget/` and, in `local` only, a demo page at `/demo/{site_slug}`.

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
on the site's domains. `*.example.com` matches subdomains only; register the bare domain too. The same list
restricts document URLs: once a site has any domain, a document whose `url` host is not on it is rejected (422),
so register the content's hosts as well as the widget's origins.

Outside `APP_ENV=local` the tables are not created at startup: run `python -m aisearch.cli init-db` once.

### Check tenant data

`tenant check` looks for data that got in around the service's validators (a hand edit, a restore, a changed
`EMBEDDER`) and for indexes that no longer match it. It only reads: it repairs nothing and creates nothing, so
unlike the other commands it does not make the tables (or a SQLite file) with `APP_ENV=local`.

```bash
.venv/bin/python -m aisearch.cli tenant check                  # every site, and keys and indexes of no site
.venv/bin/python -m aisearch.cli tenant check demo --chunks    # one site (id or slug), its chunks too
.venv/bin/python -m aisearch.cli tenant check --no-index --json
```

- `--no-index`: the tenant database only. The index checks are also skipped when the index backend is not
  Elasticsearch; either way a notice goes to stderr.
- `--chunks`: also reads **every** indexed chunk, to find URLs outside the site's domains and locales the site no
  longer has. Off by default: it takes as long as the index is large.
- `--json`: the findings as a JSON list (`severity`, `code`, `site`, `detail`) on stdout.
- Exit code 0: clean, or warnings only. 1: at least one error, or the check could not run (unknown site, no
  database file or tables, database or Elasticsearch unreachable; then nothing is printed on stdout). 2: unknown
  `INDEX_BACKEND` or `EMBEDDER`, or bad options.

| Code | Severity | Meaning |
| --- | --- | --- |
| `slug-invalid`, `domain-invalid`, `locale-invalid` | error | A stored value the service would not have accepted (the index of a slug with characters outside `a-z0-9._-` is not queried) |
| `date-invalid` | error | A site's `created_at` or `updated_at` cannot be read, so the site cannot be loaded |
| `key-orphan`, `key-malformed` | error | A key of a site that does not exist; a key with an unknown kind, a damaged hash or an unreadable date |
| `no-active-secret` | warning | An enabled site with no active secret key |
| `alias-missing` | warning | The site has no index yet (normal before the first ingestion) |
| `alias-is-index` | error | An index bears the alias's name: the site is served from it (its model and chunks are not checked) |
| `alias-multi` | error | The site's alias points at several indexes |
| `alias-foreign` | error | The alias points at an index not named for this site and that index's model, possibly another site's |
| `index-unreadable` | error | A request about one index, or the listing of all of them, failed while Elasticsearch still answers. A closed or red index shows with `--chunks` |
| `index-model` | error | The live index was built with another model than the configured `EMBEDDER` |
| `index-orphan` | warning | A `<INDEX_PREFIX>-*` index of no site. Old model indexes kept for a rollback belong to their site. Another deployment on the same cluster whose prefix starts with yours plus `-` shows up here |
| `chunk-host`, `chunk-locale` | error | `--chunks` only: one finding per site, with a chunk count and a few document ids |

## Widget and demo page

**`/widget/`** serves the `<ai-search>` ES modules read-only from `WIDGET_DIR` (default: the repo's `widget/`), so a
plugin-less site loads the widget from the core: `<script type="module" src="https://search.example.com/widget/ai-search.js">`.
Only `*.js` files directly in that directory are served: not `test/`, `demo/`, the README or `package.json`; names
with `..`, separators or a leading dot are 404, there is no directory listing, and a symlink out of the directory is
not followed. Content type is `text/javascript`.

- **Caching:** the modules import each other by relative path, so file names cannot carry a hash. `/widget/<file>` is
  `max-age=300, must-revalidate` with an `ETag` (304 on a match). `/widget/<version>/<file>`, where `<version>` is the
  `version` in `widget/package.json` (a different one is 404), is `immutable` for a year, and the relative imports stay
  under the same prefix. Embed the versioned URL in production and bump the version to release.
- **CORS:** one origin policy (`aisearch/api/origins.py`) serves the widget files and the public-key routes: the `Origin`
  is echoed when its host is a registered domain of an **enabled** site (read from the tenant store at most once a
  minute, one reader at a time), otherwise there is no `Access-Control-Allow-Origin` and the browser refuses. On
  `/v1/search` and `/v1/answer` that means a preflight from another origin gets a bare `204` without allow headers, and
  an `X-Search-Key` response is only readable from a registered origin (a refused origin sees a CORS error rather than
  the 403 body). No credentials. The domain check on the key stays the access control; a site added or disabled shows
  up in CORS within the minute.

**`/demo/{site_slug}`** exists only with `APP_ENV=local` (404 elsewhere; the route is not registered). It is a
plugin-less page: the widget from `/widget/ai-search.js`, `endpoint="/v1"` on the same origin, so search and answer go
out with `X-Search-Key` and the browser's `Origin`. The core never puts a key in the page. You give it the site's public
key (`aipk_...`, printed once by `tenant create --public-key`) in one of two ways:

- the **URL fragment**: `http://127.0.0.1:8000/demo/<slug>#public-key=aipk_...`. A fragment is never sent to a server, so
  it reaches no log and no `Referer`. The page saves it to `localStorage` and clears the fragment from the address bar;
- **`localStorage`** (`aisearch.public-key.<slug>`), filled by the above or by the form the page shows when it has no key.

A query-string parameter is deliberately not supported: it would reach the server and the logs. "Forget the key" clears
`localStorage`. The page has a strict CSP (the one inline script is allowed by hash) and escapes the site name.

The key only works from a registered domain, and the demo's origin is `localhost` or `127.0.0.1`, so register both on the
demo site (the option replaces the list, so repeat the existing domains). The list also restricts document URLs, so add
the host of the content you index (here `www.example.com`; for the local VIA Rail import, `via-rail-website.ddev.site`),
or every document is rejected:

```bash
.venv/bin/python -m aisearch.cli tenant create "Demo" -d www.example.com -d localhost -d 127.0.0.1 --public-key
.venv/bin/python -m aisearch.cli tenant update demo -d demo.example.com -d www.example.com -d localhost -d 127.0.0.1   # an existing site
.venv/bin/uvicorn aisearch.app:create_app --factory --no-proxy-headers --port 8000
# index something (crawl, or PUT /v1/documents), then open
#   http://127.0.0.1:8000/demo/demo#public-key=aipk_...
```

Use the same host in the address bar and in the domains (`localhost` and `127.0.0.1` are different origins). The page
warns when the host it was opened on is not registered. Answers need `LLM_PROVIDER=claude` and credentials (or, on a developer machine, `LLM_PROVIDER=claude-code`, see [Local Claude Code provider](#local-claude-code-provider)); without them
the widget shows plain results and the "plain results" note. Not verified in a browser from this repository's tests:
the pages are tested over HTTP, and the inline script is syntax-checked, but a person should open it once.

### Restart the local VIA Rail demo

The `demo` site already holds the VIA Rail pages imported from the local Drupal database, embedded with bge-m3; its
data is kept in Elasticsearch's Docker volume and the local SQLite database, so a restart needs no re-import:

```bash
cd ~/www/tools/tinkfind
docker compose up -d                      # Elasticsearch
cd core
set -a; . ../.env; set +a                 # ELASTIC_PASSWORD
export ELASTICSEARCH_PASSWORD=$ELASTIC_PASSWORD APP_ENV=local \
       EMBEDDER=bge-m3 EMBEDDER_OFFLINE=true LLM_PROVIDER=claude-code RERANKER=lexical
.venv/bin/uvicorn aisearch.app:create_app --factory --no-proxy-headers --host 127.0.0.1 --port 8000
# wait for "Uvicorn running", then open http://127.0.0.1:8000/demo/demo  (Ctrl+C stops it)
```

`EMBEDDER=bge-m3` must match the index the `demo` alias points at (the core refuses a mismatch). `EMBEDDER_OFFLINE`
loads the model from the local cache without calling Hugging Face. The browser remembers the public key; if it was
forgotten, use the fragment link with the key printed by `tenant create`.

## Crawler

Indexes a site that has no CMS plugin: reads its sitemap, extracts each page to the canonical document
([`docs/api/document-schema.md`](../docs/api/document-schema.md)) and pushes it to the core's `/v1` API. Point it only at
sites you are allowed to crawl; it identifies itself as `TinkAISearchCrawler/0.1`.

```bash
cd core
export AISEARCH_SITE_KEY=aisk_...            # the site's secret key; or --key-file /path/to/file. Never an argument
.venv/bin/python -m aisearch.cli crawl --site via-rail-demo --base-url https://www.example.com/ \
    --core-url http://127.0.0.1:8000          # or AISEARCH_CORE_URL
# Look before pushing: writes JSONL (one canonical document per line), needs no key, pushes nothing
.venv/bin/python -m aisearch.cli crawl --site via-rail-demo --base-url https://www.example.com/ --dry-run docs.jsonl
# Incremental: only pages changed after a time; sends batches, deletes nothing
.venv/bin/python -m aisearch.cli crawl --site via-rail-demo --base-url https://www.example.com/ --since 2026-12-01T00:00:00Z
```

Useful options (`crawl --help` lists all): `--allowed-host` (repeat; the base host is implied, e.g. add the bare domain
when the base is `www.`), `--sitemap-url`, `--locale` / `--default-locale` (pages in other languages are skipped),
`--type-rule '^/(fr|en)/blogue?/=post'` (path regex to document `type`, first match wins, default `page`),
`--max-pages`, `--concurrency`, `--delay`, `--timeout`, `--batch-size`.

What it does and honours:

- **Discovery:** `robots.txt` `Sitemap:` lines, else `/sitemap.xml`; sitemap indexes and urlsets, `.xml.gz` too.
  Same-host only; a redirect off the allowed hosts is not followed.
- **Manners:** `robots.txt` `Disallow` (the group naming this crawler, else `*`; `*` and `$` wildcards, longest match,
  `Crawl-delay` as a minimum delay), `noindex` in `<meta name="robots">` and `X-Robots-Tag`, a delay per host,
  bounded concurrency, request deadline, retries with backoff on 5xx and 429 (`Retry-After` honoured, as seconds or an
  HTTP date), non-HTML skipped
  before the body is downloaded. An unreachable `robots.txt` (5xx) means the host is skipped for the run.
- **Extraction:** title from `og:title`, `<title>` or `<h1>` (a trailing site name is cut); body from `main`,
  `[role=main]` or a single `article`, else `body`, without navigation, header/footer, sidebars, forms, scripts, cookie
  banners and hidden text; locale from `<html lang>` (`fr-CA` becomes `fr`), else `Content-Language`, else a `/fr/` or
  `/en/` path prefix; canonical URL from `rel=canonical` (tracking parameters dropped). A page whose body is empty is
  not sent.
- **Ids:** `{sha256(canonical URL)[:32]}:{locale}`. A crawled page has no CMS entity id and its URL is the only
  stable identity; a digest always fits the id rules. A page that moves to a new URL becomes a new document.
- **`updated_at`:** sitemap `lastmod`, else the page's modified-time meta tag, else `Last-Modified`, else the crawl time.
- **Generations:** a full crawl sends every batch (200 documents by default, at most 500) with one `generation`, then calls
  `POST /v1/reindex/{generation}:complete`, which deletes what the crawl did not see. An incremental run
  (`--since`: sitemaps and URLs with an older `lastmod` are not fetched, other pages are asked with
  `If-Modified-Since`) never completes. A full crawl is **not** completed, and the command says why, when its result may
  be partial: a sitemap that could not be read, `--max-pages` hit, more than `--max-error-ratio` (5%) of pages failing
  with a server or network error, more than the same ratio of documents rejected by the core (for example a URL host
  outside the site's registered domains), or no documents at all.
- **Secrets and logs:** the key is read from the environment or a file and sent only as `Authorization: Bearer`. Plain
  `http://` to a non-local core is refused (`--allow-insecure-http` overrides). Logs carry counts and URLs, never bodies
  or keys. The core limits bulk calls per site (10 a minute by default); a 429 is retried after `Retry-After`.
- **Defaults:** the options above default to the `CRAWLER_*` settings, then to the crawler's own values
  (`aisearch/connectors/fetch.py` and `sitemap.py` hold them once).

The crawler tests run against a fixture site and a fake core served on 127.0.0.1; nothing else is fetched.

## Drupal database connector

Reads a Drupal site's public content straight from its database, for a site whose copy is available locally (the
VIA Rail local ddev instance) and no CMS plugin exists yet. It is **read-only** and limited to content tables, published
and anonymous-accessible translations: [`aisearch/connectors/DRUPAL_DB_NOTES.md`](aisearch/connectors/DRUPAL_DB_NOTES.md)
lists the tables it reads, the ones it never touches, the counts found and the mapping choices.

```bash
cd core
export DRUPAL_DB_PASSWORD=...                # never in the URL or an argument; ddev's local defaults are db / db
export AISEARCH_SITE_KEY=aisk_...            # unless --dry-run
# Look before pushing: JSONL, one canonical document per line (client content: keep it out of git)
.venv/bin/python -m aisearch.cli drupal-import --site via-rail --base-url https://via-rail-website.ddev.site \
    --db-url mysql://db@127.0.0.1:49160/db --dry-run /path/to/docs.jsonl
# Push with a generation (like crawl), then complete it
.venv/bin/python -m aisearch.cli drupal-import --site via-rail --base-url https://via-rail-website.ddev.site \
    --db-url mysql://db@127.0.0.1:49160/db --core-url http://127.0.0.1:8000
```

Options: `--db-url` (or `DRUPAL_DB_URL`), `--db-password-env`, `--bundle` (repeat; default: every mapped type but `text` and
`webform`), `--locale`, `--since`, `--batch-size`, `--generation`, `--max-error-ratio`, `--dry-run`. It reuses
`aisearch/connectors/push.py`, so generations behave as for `crawl`: a full import completes its generation and deletes
what it did not see; `--since`, a subset of `--bundle` or `--locale`, a dry run, a failed read, or too many documents rejected by the core (`--max-error-ratio`) never complete. All
reads happen before the first document is sent, in one read-only snapshot.

- **Ids and URLs:** `{nid}:{langcode}`; base URL + `/{langcode}` + the path alias (or `/node/{nid}`).
- **Body:** node fields plus the paragraph tree and reusable blocks in a fixed reading order, cleaned with the crawler's
  HTML helper (`html_fragment_to_text`); Drupal tokens such as `[url:x]` and `{{x}}` are removed; text is never borrowed
  from another language.
- **`taxonomy`:** vocabulary id to term names in the translation's language. **`metadata`:** `nid` and `bundle`.
- **Boundaries in code, not just by convention:** a read-only session that is verified, one `SELECT` per statement,
  and an allow list of table names (`check_select_sql`), so users, sessions, webform submissions, logs, caches and
  config cannot be read even by a coding mistake. Per-translation `status`, and `node_access` (an `all` grant for
  anonymous visitors) decide what is sent. A new site or bundle adds an entry to `BUNDLE_SPECS`.
- There is no registry switch: like the crawler, the command builds the connector.

The tests use a Drupal-shaped SQLite in memory (`tests/test_drupal_db.py`); the real database is only used by hand.

## Observability

`GET /metrics` (Prometheus text) exports, all with bounded labels (docs/hosting.md section 8.3):

| Metric | Labels | Use |
| --- | --- | --- |
| `aisearch_http_requests_total` | `method`, `route` (template, e.g. `/v1/documents/{id}`), `status` | Request rate; **error rate by route** is the `5..` share of the same route |
| `aisearch_http_request_duration_seconds` | `method`, `route` | Latency p50/p95/p99 (an answer stream counts until it ends) |
| `aisearch_answers_total` | `degraded_reason` (`none`, the governance enum, `error`, `disconnected`) | **Degraded answers by reason** |
| `aisearch_answer_first_token_seconds` | none | Time to first token |
| `aisearch_llm_tokens_total` | `tenant`, `kind` | Tokens by site (the documented bounded `tenant` exception) |
| `aisearch_llm_cost_usd_total` | `tenant` | Estimated cost by site |
| `aisearch_search_queries_total` | `endpoint` (`search`, `answer`), `locale`, `outcome` (`results`, `no_result`) | **No-result rate**; first page of a search only |
| `aisearch_dependency_up` | `dependency` (`index`, `llm`, `tenant_store`) | Dependency health, probed when a scrape or health call finds the shared result older than 5 s |

No-result rate is by locale, not by site: `tenant` is allowed on the token and cost series only. Not exported yet:
per-dependency latency, breaker state, rate-limit 429 by scope (the 429 count by route is in the request counter),
ingest queue depth, Elasticsearch heap and disk (need an Elasticsearch exporter). Search-side degraded reasons
(`rerank_unavailable`, `vector_unavailable`) are not emitted by the core yet.

Deliverables, in [`../ops/`](../ops):

- `grafana/aisearch-dashboard.json`: import in Grafana and choose the Prometheus-compatible data source in the
  `Prometheus` variable. Latency p50 and p95 per route, request and error rate, tokens and cost per site, cost burn
  against the alert line, degraded answers by reason, no-result rate, first token, dependency state.
- `alerts/aisearch-rules.yml`: Prometheus rule groups (recording rules for cost, then alerts): cost burn at 2x the 7-day
  average hourly burn over 1 hour (per site and total, with a floor and a history guard, see the comments), 5xx rate per
  route, search p95 over 1 s, answer p95 over 12 s, first token p95 over 3 s, Elasticsearch down, tenant store down,
  metrics absent, LLM unavailable for 15 minutes, degraded share over 20%. Latency thresholds are the `docs/targets.md`
  starting points (the team has not set targets); the cost floors are placeholders to set from real traffic. Load it with
  `rule_files:` in Prometheus; for Grafana-managed alerts, import it through Grafana's rule provisioning.
  Routing to on-call is configured outside this file (incident-standards).

`tests/test_observability_assets.py` parses both files and checks that every metric and label they use is exported.
Neither Grafana nor `promtool` is available in this repository's environment, so neither file has been loaded into the real
tools: run `promtool check rules ops/alerts/aisearch-rules.yml` and import the dashboard in INT before relying on them.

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
(`pytest -m "not integration"` leaves it out). `pytest -m model` runs the tests that load the real bge-m3 (see [The bge-m3 embedder](#the-bge-m3-embedder); they skip when the model is not cached). The eval harness has its own self-tests (`tests/test_evals_*.py`): metric units, an in-process run on synthetic documents, and one run against the local Elasticsearch.

## Layout

```
aisearch/
  app.py            app factory (startup guard, wiring, middleware)
  config.py         pydantic-settings, check_startup() (admin password guard)
  interfaces.py     the abstract interfaces (see below)
  models.py         canonical Document, Hit, answer events, Chunk, Passage, ...
  registry.py       name -> implementation tables (index backend, embedder, reranker, LLM, rate limiter)
  services.py       wired components of a running app
  auth.py           key scopes, Origin check, Principal
  errors.py         AppError family -> problem+json
  api/              routers (v1/, admin.py, platform.py, widget.py, demo.py), deps, schemas, problems, sse, middleware,
                    origins.py (who may read responses cross-origin)
  tenants/          tenant and key tables, key hashing, TenantService, domains
  ratelimit/        in-memory limiter, visitor identity, per-endpoint policy
  llm/              stub.py, claude.py (Claude provider), claude_code.py (Claude Code CLI provider, local only),
                    prompt.py (versioned prompt),
                    protocol.py (parser of the model's streamed output), budget.py (tokens per site)
  answering.py      /v1/answer orchestration: results, LLM events, done, degraded mode
  redaction.py      PII redaction of the query before it reaches the LLM
  backends/elasticsearch.py   IndexBackend on Elasticsearch (Basic licence: BM25 and kNN, no RRF/ELSER)
  embedders/hashing.py        interim feature-hashing embedder (stand-in)
  embedders/bge_m3.py         bge-m3 on CPU (dense, thread offload, lazy load; needs the `ml` extra)
  reembed.py          model change: re-embed a site into a new index, then switch the alias (CLI `index`)
  rerankers/lexical.py        interim lexical reranker (stand-in for bge-reranker)
  ingestion/          clean.py (HTML to text), chunking.py, service.py (validate, embed, upsert, reindex)
  retrieval.py        retrieve(): BM25 + kNN, RRF fusion, optional rerank
  searching.py        /v1/search: hits per document, snippets, cursor
  text.py             folding, tokens, stop words and whitespace cleaning shared by the stand-ins and the cleaners
  net.py              check_core_url, Retry-After parsing and backoff, shared by the crawler and the eval client
  embedcache.py       LRU of query embeddings (keyed by model version and a digest of the query)
  cli.py            admin CLI and the `crawl` command
  connectors/       sitemap crawler: sitemap.py (SourceConnector), fetch.py, robots.py, push.py (core client)
  extract/          HTML to canonical document: html.py, urls.py, dates.py
  evals/            eval harness, `python -m aisearch.evals` (black-box over HTTP; see ../eval/README.md)
```

## Ingestion and search

**Write path** (`aisearch/ingestion/`). A document is cleaned defensively (markup, scripts, hidden text and data URIs
removed, entities decoded, NFC, whitespace normalised; a body or title that is empty afterwards is a 422), cut into
chunks of up to 256 words with 32 words of overlap, embedded with the title prefixed to each chunk, and written
with all chunks of the id replaced (a shorter new page leaves no old tail). `PUT` is synchronous and answers 201 or
200; `documents:bulk` validates per document (`rejected[]` with the problem and the JSON pointer into the request;
later duplicates of an id in a batch are rejected too) and the batch limits are the request model's (500 documents,
200 000 characters per body) plus the 16 MiB body limit of these two routes (every other route takes 64 KiB), enforced from
`Content-Length` and, for chunked uploads, from the bytes read.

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
term overlap. Eval numbers measured with them are not representative. The real embedder is `EMBEDDER=bge-m3`
([next section](#the-bge-m3-embedder)); the reranker is still the lexical stand-in. Moving a site to another
embedding model is a re-embed into a new index and an alias switch, done by two CLI commands (below); the model
version check keeps two models from mixing.

## The bge-m3 embedder

`EMBEDDER=bge-m3` (ADR-0002): BAAI/bge-m3, dense vectors only, 1024 dimensions, L2-normalised, on CPU. The code is
`aisearch/embedders/bge_m3.py`; its docstring is the specification. It uses `transformers` and PyTorch directly:
the dense vector is the first token's final hidden state, normalised, so `sentence-transformers` and its extra
dependencies are not needed.

**Install.** The ML stack is an optional extra, `ml`, with its own hashed lock, `requirements-ml.txt`: the runtime
set plus the CPU-only PyTorch build (`torch==2.15.0+cpu`, from PyTorch's index, which the lock names in its
`--extra-index-url` line) and `transformers`. Without it the base service stays small and `EMBEDDER=bge-m3` stops the
start with the command below.

```bash
cd core
.venv/bin/python -m pip install --no-deps --require-hashes -r requirements-dev.txt   # as in Setup
.venv/bin/python -m pip install --no-deps --require-hashes -r requirements-ml.txt    # base + torch (CPU) + transformers
.venv/bin/python -m pip install -e . --no-deps
```

The ml lock holds the runtime and ML packages, not the dev tools, so install the dev lock first for tests and lint.
Compile it with `pip-compile --generate-hashes --strip-extras --extra ml --extra-index-url
https://download.pytorch.org/whl/cpu pyproject.toml -o requirements-ml.txt` (the hashes cover every wheel the
two indexes list for these versions; recompile on the Python you deploy). Do not use `pip install .[ml]`: it would
look for the `+cpu` build on PyPI. `pip check` reports `setuptools` missing for torch: as with the dev lock, it is
left out as an "unsafe" pin and inference does not need it. Pins are exact: `torch` and `transformers` in
`pyproject.toml`, everything else by the compile.

**The model** (about 2.3 GB, `pytorch_model.bin`) comes from the Hugging Face cache, outside the repo. Without
`EMBEDDER_OFFLINE` the first start downloads it (only the weights, config and tokenizer, at the pinned revision).
To fetch it ahead of time, or into a directory that production mounts:

```bash
.venv/bin/python -c "
from huggingface_hub import snapshot_download
print(snapshot_download('BAAI/bge-m3', revision='5617a9f61b028005a4858fdac845db406aefb181',
      allow_patterns=['config.json', 'tokenizer*.json', 'special_tokens_map.json', 'pytorch_model.bin']))"
# a mirror instead of the cache: add local_dir='/srv/models/bge-m3', then EMBEDDER_MODEL_PATH=/srv/models/bge-m3
```

`EMBEDDER_MODEL_PATH` and `EMBEDDER_OFFLINE` stop every Hugging Face call (they set `HF_HUB_OFFLINE` for the process:
`local_files_only` alone still lets transformers ask the Hub about safetensors conversions), which is how a hosted
environment must run (hosting.md section 4.4: weights are an Artifactory artifact, never fetched at runtime).

**Behaviour.**

- No instruction prefix: bge-m3 is trained without "query: " and "passage: " prefixes, so `kind` only changes the length
  limit (`EMBEDDER_QUERY_MAX_SEQ_LENGTH` for a query, `EMBEDDER_MAX_SEQ_LENGTH` for a chunk, which is cut, never rejected).
  A 256-word French chunk with its title is about 370 tokens, under the 512 default.
- `model_version` is `bge-m3-dense-v1`; a limit other than 512 changes the vectors of long chunks, so it becomes
  `bge-m3-dense-v1-len<N>` and an index never mixes the two.
- Inference runs on one worker thread (PyTorch uses every CPU for one pass; a second pass in parallel would only
  compete). A call is cut into batches of `EMBEDDER_BATCH_SIZE`, by text length so that padding stays small, and awaited
  one batch at a time, so a visitor's query waits for the batch in flight and not for a whole ingestion call. The event loop
  is never blocked.
- The model loads once per process, at start with `EMBEDDER_PRELOAD` (a missing extra, path or cached file stops the
  start with a clear message), else on first use. Measured RAM is about 2 GB resident per process, 2.6 GB at peak
  (weights are memory-mapped and paged in by the first forward passes): with several uvicorn workers, size for one copy
  each. docs/hosting.md section 12.1 has the measurements; `scripts/bench_embedder.py` repeats them.
- Query embeddings are cached by model version and a digest of the query (`embedcache.py`).

Tests: `pytest` runs the unit tests with a fake encoder (`tests/test_bge_m3_embedder.py`). `pytest -m model` loads the
real model (`tests/test_bge_m3_model.py`: dimensions, unit length, a French query closer to its French and English
paraphrases than to an unrelated sentence) and skips itself when the extra or the cached model is missing; a test never
downloads anything.

### Moving a site to another embedding model

What the backend does, accurately. The index of a site is `<alias>-v1-<model_version>` behind the alias
`<prefix>-<slug>`. `ensure_index` runs before every write and search and only *verifies*: when the alias exists and its
index was built with another model, it refuses (503, `index_model_mismatch` in the log). It creates
`<alias>-v1-<model_version>` only when the alias does not exist, that is, for a new site. So setting `EMBEDDER=bge-m3`
on a service with an existing hashing site does not create a new index: that site's searches and writes answer 503
until the site is moved. Moving is two explicit steps, not a crawl:

```bash
cd core
# 1. Copy: with the NEW embedder selected. Creates <alias>-v1-bge-m3-dense-v1 without the alias, reads every chunk of
#    the live index (the stored title and text), embeds it again, writes it there. The site keeps answering from the
#    old index. Safe to repeat (a repeat replaces). Needs the ml extra and the model, like the service.
EMBEDDER=bge-m3 .venv/bin/python -m aisearch.cli index reembed via-rail-demo
# 2. Switch, once the copy is complete: stop writes (a crawl, PUTs), then
EMBEDDER=bge-m3 .venv/bin/python -m aisearch.cli index switch-alias via-rail-demo
#    and start every API node with EMBEDDER=bge-m3.
```

`switch-alias` moves the alias in one atomic request (a search sees the old index or the new one, never neither), and
refuses an index that does not exist, is of another model, or holds fewer chunks than the live one (an unfinished
copy or documents added since; `--force` overrides). The old index is kept, which is the way back:
`index switch-alias via-rail-demo --model-version hashing-v1-1024`, with `EMBEDDER=hashing` on the nodes. Delete it by hand
once the new one is verified (ADR-0002 proposes 14 days):
`curl -u elastic:$ELASTICSEARCH_PASSWORD -X DELETE localhost:9200/aisearch-via-rail-demo-v1-hashing-v1-1024`.

Things to know: (1) `reembed` copies the index as it is when it scans: a document written or deleted afterwards is not
carried, so pause writes between the last copy and the switch, or run a full crawl after it (a full generation re-adds
what was missed and deletes what is gone). (2) A running node has cached that its model check passed. After the switch,
a node still on the old `EMBEDDER` would write old-model vectors into the new index, so restart every node with the
switch. (3) The new index doubles the site's storage until the old one is deleted. (4) CPU speed is the cost: see the
measured chunks per second in docs/hosting.md section 12.

## Extension points

Each follow-up work item implements an interface, imports it in `aisearch/registry.py` and adds one line to that
kind's table (`INDEX_BACKENDS`, `EMBEDDERS`, `RERANKERS`, `LLM_PROVIDERS`, `RATE_LIMITERS`: name to a factory, normally
the class's `from_settings`), then selects it with the environment variable. The app does not change. Tests that need a
fake add it to the table for the length of the test (`tests/conftest.py` restores the tables).
Read the docstrings in [`aisearch/interfaces.py`](aisearch/interfaces.py): they are the specification. Common
rules: methods are `async`; build with `from_settings(settings)`; release in `aclose()`; address only
`site.index_alias`; never log keys, document bodies or query text at INFO.

| Interface | Selected by | Implement in | What an implementation must do |
| --- | --- | --- | --- |
| `IndexBackend` | `INDEX_BACKEND` | `aisearch/backends/elasticsearch.py` (done) | One index per site behind `site.index_alias`; `upsert_document` replaces **all** chunks of a document id; `delete_document`, `delete_documents(doc_type, locale)` (returns documents, not chunks); `mark_generation` and `purge_stale` with the refreshed-in-generation rule and persisted, shared state (404 if never marked, 409 after completion, idempotent); `bm25_search` and `knn_search` as separate calls with locale, type and taxonomy filters, fusion and rerank stay in the core; one embedding model version per index; `health` never raises |
| `Embedder` | `EMBEDDER` (`hashing`, `bge-m3`) | `aisearch/embedders/hashing.py` (done: deterministic, no download), `bge_m3.py` (done: the real model, needs the `ml` extra) | `embed(texts, kind)` returns one vector per text in order, `dimensions` floats each; expose `model_version` and `dimensions`; no CPU-bound work on the event loop; optional `warmup()` loads a model at start; no text leaves Tink hosting |
| `Reranker` | `RERANKER` (`none`, `lexical`; `bge-reranker` planned) | `aisearch/rerankers/lexical.py` (done, stand-in), later `bge.py` | `rerank(query, passages, top_k)` returns at most `top_k` passages best first. `none` means no reranker (the registry returns `None`) |
| `LLMProvider` | `LLM_PROVIDER` (`stub`, `claude`, `claude-code`) | `aisearch/llm/claude.py` (Anthropic API), `aisearch/llm/claude_code.py` (local CLI, `APP_ENV=local` only, see [below](#local-claude-code-provider)); stub: `aisearch/llm/stub.py` | `stream_answer(AnswerInput)` yields group, summary delta and citation events (or one `AnswerDeclinedEvent`) plus a final usage event, also when it then raises; raise `LLMError` subclasses (they become degraded answers, not HTTP errors); `health` never raises and spends no tokens. The core adds `results` and `done`, validates citations against the retrieved set, and owns degraded mode. A provider may declare its own `first_token_timeout_seconds` / `total_timeout_seconds` (default `None`: the global ones) and `bills_per_token = False` (tokens are recorded, cost is 0). Framing helpers: `aisearch/api/sse.py` |
| `SourceConnector` | no switch: the `crawl` command builds the connector (`SitemapConnector.from_settings` reads `CRAWLER_*`), and `drupal-import` builds `DrupalDbConnector` | `aisearch/connectors/sitemap.py` (done, see [Crawler](#crawler)); `aisearch/connectors/drupal_db.py` (done, see [Drupal database connector](#drupal-database-connector)) | `iter_documents(site, since)` yields canonical `Document`s with `access="public"`, skipping empty pages and never aborting on one bad page; the caller sends them to `/v1/documents:bulk` with a generation, then completes it |
| `RateLimiter` | `RATE_LIMITER` (`memory`) | `aisearch/ratelimit/memory.py` (a Redis one later) | `hit(checks)` charges all checks atomically or none, returns the longest `Retry-After`; counters shared across API nodes in production; keys never hold a raw IP |

The endpoints are in `aisearch/api/v1/documents.py`, `aisearch/api/v1/search.py` and `aisearch/api/v1/answer.py`;
handlers stay thin and call a service. Authentication, scope enforcement, rate limits and request validation are
wired through `SecretPrincipal`, `BulkPrincipal`, `SearchPrincipal` and `AnswerPrincipal` (the last two also check
the request's `locale` against the site's, so a read handler cannot skip it); `principal.site` is the `SiteRef` for
the interfaces.

## Answers

`POST /v1/answer` retrieves with `aisearch.retrieval.retrieve(services, site, RetrievalQuery) -> list[Passage]` (tests override
the `get_retrieve` dependency), then streams
`results` (the same hits, snippets and scores as `/v1/search` for that query), the LLM's `group`, `summary.delta` and
`citation` events, and `done`. Any LLM problem (no credentials,
error, first token over 5 s, total over 20 s (the `claude-code` provider: 15 s and 45 s), refusal, rejected output, over budget, answers off, redaction
failure) ends in the plain results and `done` with `degraded: true` and a `reason`. Only a bug after the first byte
becomes an `error` event. The visitor's query is redacted (`redaction.py`) before it enters the prompt; retrieval
gets the original text.

The Claude provider asks the model for a line protocol, parsed while it streams (`llm/prompt.py`, `llm/protocol.py`):

```
@@groups
1 | Group title | 3,1        <- passage ids as numbered in the prompt, one `group` event per line
@@summary
Text with citations [3] and [1].   <- [n] markers become `citation` events, renumbered per document
```

or the single line `@@no_answer`. Ids the model was not shown are dropped, and the core re-checks every event
against the returned hits. The system prompt never varies per request (`PROMPT_VERSION` is logged with every
answer); the query and passages travel escaped in delimited blocks as data. A live test against the real API runs
with `ANTHROPIC_API_KEY=... .venv/bin/pytest -m live`.

## Local Claude Code provider

`LLM_PROVIDER=claude-code` answers through the owner's locally installed Claude Code CLI (`claude -p`, the owner's own
login) for **local development only**: there is no Anthropic Console account or API key. It uses the same versioned
prompt and the same line-protocol parser as the `claude` provider, so the events are identical.

```bash
# .env (repo root) or the environment; claude must be logged in (run `claude` once) and on PATH
APP_ENV=local
LLM_PROVIDER=claude-code
# CLAUDE_CODE_PATH=/home/me/.local/bin/claude     # if it is not on PATH
```

- **Local only.** With any other `APP_ENV` the app refuses to start (`check_startup`), and the registry refuses to build
  the provider: a personal plan must not serve a shared service. Use `claude` (API key) or the in-house LLM there.
- **Model and effort.** `LLM_MODEL` / `LLM_SITE_MODELS` as for `claude` (default `claude-opus-5-5`); `LLM_EFFORT` (default
  `low`) goes to the CLI's `--effort`. `LLM_MAX_OUTPUT_TOKENS` is not applied (the CLI has no flag for it).
- **Timeouts.** `LLM_CLAUDE_CODE_FIRST_TOKEN_TIMEOUT_SECONDS` (15) and `LLM_CLAUDE_CODE_TOTAL_TIMEOUT_SECONDS` (45)
  replace the API provider's 5 s / 20 s while it is active. On the developer machine the CLI took 1.2 to 1.9 s to the
  first text token and 1.9 to 3.2 s for a whole answer (4 runs, Opus 5.5, effort low, about 100 output tokens), so the
  defaults leave a wide margin for a cold start or a busy plan. Past a deadline the answer is degraded
  (`llm_timeout`) and the subprocess is killed.
- **Isolation.** One subprocess per answer, with `--print --output-format stream-json --verbose
  --include-partial-messages` (text arrives as it is written), `--system-prompt` (our constant prompt replaces the CLI's),
  `--tools ""` (no tools), `--strict-mcp-config` with no MCP config (no MCP server), `--setting-sources ""` (no user,
  project or local settings, hooks or permissions), `--disable-slash-commands` (no skills), `--safe-mode` (no `CLAUDE.md`,
  plugins, hooks, agents), `--no-session-persistence` (nothing saved). It runs in an empty temporary directory, removed
  afterwards. The user message (escaped passages, redacted query) is sent on **stdin**, never in argv, so it is not
  visible in `ps` and has no length limit; only the constant system prompt is in argv. `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`
  is set. Checked with the real CLI: with these flags the call carried about 0.7k input tokens, against about 138k with
  the owner's configuration loaded. What the CLI still adds and we cannot remove: the account's email address and an
  environment block (working directory, OS) in the context. They go to Anthropic only, as with any Claude Code call.
- **Under a parent Claude Code session.** A session exports `CLAUDECODE`, `CLAUDE_CODE_*` (session id, messaging socket
  and token, entrypoint), `CLAUDE_PID` and `CLAUDE_EFFORT` to its children. The provider removes them from the child's
  environment so it does not behave as a nested session of the owner's; it keeps `CLAUDE_CODE_OAUTH_TOKEN` and
  `CLAUDE_CONFIG_DIR`/`HOME` (where the login lives). It also removes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN`, so
  the call always uses the login and never silently bills an API key.
- **Failures are degraded answers, never HTTP errors.** A CLI that is missing or cannot start, exits non-zero, ends
  without a result, or reports an error (login expired, plan rate limit, unknown model) is `llm_unavailable`; a refusal, a
  cut-off or output outside the protocol is `output_rejected`; a deadline is `llm_timeout`. The process group is killed on
  timeout, on cancellation (the client left, the core's deadline) and when the stream ends, so no process is left behind.
  Logs carry counts, durations, the exit code, the HTTP status and the CLI's own error code, never the query, the model's
  text or the CLI's stderr.
- **Usage and cost.** Tokens come from the `result` message of the stream and feed the token counters and the daily
  budget as for the API provider. Cost is **0**: a plan is not billed per token, so the per-token rates do not apply, and the
  CLI's own `total_cost_usd` is a list-price estimate, not what the plan charges. Plan limits are real, though: a
  burst of answers can hit the five-hour or weekly limit, and the answers then degrade (`llm_unavailable`, `api_error_status`
  429 in the log). The eval harness reads cost from the counters, so a run against this provider reports no cost.
- **Health.** `/v1/health` reports `up` when the CLI is on `PATH` and `claude --version` runs (no model call, no tokens),
  `down` otherwise (the service is then `degraded`, as for any LLM outage).
- **Caveats.** POSIX only (own process group). Each answer starts a CLI process, so expect heavier answers than the API
  (`RATE_LIMIT_*` still apply). The flags are those of Claude Code 2.1.336; a CLI upgrade that renames one makes the call
  fail (degraded), and the opt-in live test shows it: `AISEARCH_LIVE_CLAUDE_CODE=1 .venv/bin/pytest -m live_cli -s` (a few
  short calls on the plan, prints the measured latency). The unit tests use a fake `claude` script
  (`tests/fake_claude.py`) and spend nothing.

## Logging and privacy

JSON lines with `timestamp`, `level`, `message`, `request_id`, `service_name`. The request id is echoed from
`X-Request-Id` (1 to 64 of `A-Za-z0-9._-`) or generated, and returned on every response. Values of sensitive keys
(`query`, `api_key`, `authorization`, `ip`, ...) are replaced by `[redacted]` at every level. The request line has
method, path (no query string), status, duration and tenant id, nothing else. Visitor addresses are only ever used
as a salted, daily-rotating hash in the rate limiter.
