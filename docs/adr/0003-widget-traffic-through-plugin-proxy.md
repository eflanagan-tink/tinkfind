# ADR-0003: Widget traffic goes through the plugin proxy

Date: 2026-12-03
Status: Proposed

## Context

The `<ai-search>` web component runs in the visitor's browser. The core authenticates each site with a secret API key that must never reach the browser (plan: Security and Tenancy). Answers are streamed (SSE, read with `fetch` because `EventSource` cannot POST), and any layer between the core and the visitor can buffer a stream. The core also needs the visitor's IP for per-visitor rate limits, but it only sees the proxy's.

Related plan items: Phase 2 proxy routes, the "Proxy buffers streamed answers" risk, the Caching cross-cutting row.

## Decision

1. **The widget calls the plugin's proxy routes (search and answer), never the core.** The one exception is a plugin-less site (sitemap crawler demo), which uses a **search-only public key restricted to the site's domains**. That key cannot write, delete or reindex.
2. **The proxy adds the secret API key server-side.** The key is stored outside config exports (Vault or environment, per security standards) and is never returned to the browser or echoed in errors.
3. **Streamed answers pass through unbuffered.** Every layer for the proxy routes is configured as in the table below, and the Phase 2 exit tests it end to end.
4. **The proxy forwards the end-user IP** in `X-Forwarded-For`, built by the proxy from the real client address (from the platform's trusted header, never copied from the incoming request). The core trusts this header **only on requests carrying a site secret key**; for public-key (direct) calls it uses the socket address.

### Unbuffered streaming settings

| Layer | Setting for the proxy routes |
| --- | --- |
| PHP | Disable output buffering for the route (`output_buffering=0`, or flush and end all `ob_*` levels), call `ob_implicit_flush(true)`, `flush()` after each event; no `zlib.output_compression` |
| Drupal | Return a `StreamedResponse`; exclude the routes from the page cache and the dynamic page cache (`max-age=0`, no-cache route option) |
| PHP-FPM | No buffering for these requests; `request_terminate_timeout` and `max_execution_time` long enough for a stream; enough workers, since each open stream holds one |
| Apache | `mod_proxy_fcgi` with `flushpackets=on` on the proxy worker; no `mod_deflate` on the route (`SetEnv no-gzip 1`); adequate `ProxyTimeout` |
| Response headers | `X-Accel-Buffering: no`, `Cache-Control: no-cache, no-store`, `Content-Type: text/event-stream` |
| Varnish | `return(pipe)` for the route, or `pass` with `set beresp.do_stream = true` and no gzip or ESI processing; never cache |
| NetScaler | Response buffering and compression off for the route (TBD: confirm with platform) |

WordPress (Phase 3) and the Next.js route handler (Phase 4) follow the same contract with equivalent settings for their stack.

Rate limits per site and per visitor are enforced in the core; the proxy may add a coarse limit of its own.

## Consequences

- Easier: the secret key never leaves the server; the browser only sees same-origin routes (no CORS); the core can trust the key to identify the site.
- Harder: every CMS adapter must implement a streaming proxy correctly. Misconfiguration shows up as answers appearing all at once, not as an error, so each adapter and PP need a streaming test.
- Risk: spoofed `X-Forwarded-For`. Mitigated by the trust rule above.
- Risk: open streams hold PHP-FPM workers; capacity-plan per site.
- Public-key sites have weaker protection (a domain restriction is not authentication). Keep them search-only, tightly rate limited, and for demos.

## Alternatives Considered

| Option | Why not |
| --- | --- |
| Widget calls the core directly with a public key everywhere | Domain restriction is spoofable outside browsers; weaker per-visitor control |
| Short-lived signed tokens issued by the plugin; widget calls the core | Avoids proxy buffering but needs token issuance, CORS and a second trust path. Revisit if buffering proves unmanageable |
| Central gateway proxy run by Tink | New service to run and a single point of failure; same-origin routes in the CMS are still needed |
