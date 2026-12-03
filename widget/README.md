# `<ai-search>` web component

Search box, results list and a streamed, cited AI summary, as one framework-agnostic custom element (Shadow DOM). CMS plugins embed it instead of rebuilding a UI; plugin-less demo sites load it directly. Plain ES modules: no dependencies, no build step.

Contract: `docs/api/openapi.yaml` (`POST /v1/search`, `POST /v1/answer` as SSE). Traffic rule: `docs/adr/0003-widget-traffic-through-plugin-proxy.md`.

## Embed

Serve the `widget/` files as static assets (keep the module files together: `ai-search.js` imports its siblings; the core does this itself at `/widget/`, see `core/README.md`), then:

```html
<script type="module" src="/path/to/widget/ai-search.js"></script>

<!-- CMS site: the plugin's proxy routes add the secret key server-side -->
<ai-search endpoint="/ai-search/v1"></ai-search>

<!-- Plugin-less site: calls the core directly with the search-only public key -->
<ai-search endpoint="https://search.example.com/v1" public-key="pk_live_xxx" locale="fr"></ai-search>
```

The widget calls `${endpoint}/search` and `${endpoint}/answer` with `POST`. The proxy must pass the answer stream through unbuffered (ADR-0003).

Try it with no backend: `cd widget && python3 -m http.server 8080 --bind 127.0.0.1`, open `http://127.0.0.1:8080/demo/`. (ES modules do not load from `file://`.) The demo runs against `mock.js`; add `?endpoint=/ai-search/v1` to use a real backend.

## Attributes

| Attribute | Default | Meaning |
| --- | --- | --- |
| `endpoint` | required | Base URL of the proxy routes, e.g. `/ai-search/v1`. |
| `public-key` | none | Sent as `X-Search-Key`. **Plugin-less sites only.** Never set a secret key here. |
| `locale` | `<html lang>`, else `en` | `fr` or `en`. Used for the UI strings and as the request `locale`. Regional codes (`fr-CA`) become `fr`. |
| `answers` | on | `off`, `false`, `0` or `no` disables the summary: only `/search` is called. With answers on, `/search` is called only as a fallback and for "Show more results" (see Behaviour). |
| `placeholder` | localized | Placeholder of the search box. |
| `heading-level` | `2` | Level of the "Results" and "Summary" headings (group titles use level + 1). |

Properties and methods: `el.search(query)` runs a query (and fills the box), `el.cancel()` aborts in-flight requests, `el.value`, `el.focus()`, `el.fetchImpl = fn` (a plain property) replaces `fetch` (tests, demo mock).

## Behaviour

- **Answers on (default): one request per query.** Submitting calls `/answer` only. The first page of hits is the stream's `results` event (so the core retrieves once per query, not twice); the list appears as soon as that event arrives and the summary streams in above it. `/search` is not called for the first page.
- **Fallback.** If the stream fails before its `results` event (HTTP error, non-SSE reply, `error` event, cut or empty stream, network error), the widget calls `/search` for the first page so the list still shows; the summary panel shows its failure note. A failure after `results` keeps the stream's list and does not call `/search`.
- **Answers off:** submitting calls `/search` only.
- A new query aborts the previous query's requests (`AbortController`); a late response from an old query is ignored.
- Once the stream is done and groups were sent, the list is re-rendered under the LLM's group headings; hits in no group follow as "Other results". Until then the list does not move.
- `degraded: true` (in `results` or `done`): any partial summary is discarded and a "plain results" note is shown. Failures of `/answer` (HTTP error, `error` event, cut stream, non-SSE reply) show a note in the summary panel only; the results list is unaffected.
- "Show more results" always uses `/search`. After a `/search` first page it sends `next_cursor`. The answer stream has no cursor, so after a stream-sourced page (offered only when the page was full) the first click asks `/search` from the top with `limit` = hits shown + one page, keeps only the hits not already shown, and continues with `next_cursor` from then on.
- No search-as-you-type: a request is sent only on submit, to bound LLM cost.

## Events

All bubble and cross the shadow boundary (`composed`). `detail` never contains keys.

| Event | `detail` |
| --- | --- |
| `ai-search:search` | `{query, locale}` |
| `ai-search:results` | `{query, count, source: 'search' \| 'more'}` (`'search'` is the first page, whether it came from `/search` or from the answer stream's `results` event) |
| `ai-search:answer-done` | `{query, degraded, reason}` |
| `ai-search:error` | `{scope: 'search' \| 'answer', status}` (`0` = network) |
| `ai-search:result-click` | `{url, title, id, position, source: 'result' \| 'citation' \| 'answer-link', query}` |

`result-click` is cancelable: call `preventDefault()` to stop the browser navigation and route yourself. Otherwise use `navigator.sendBeacon` in the handler for analytics, since the page is about to unload. `query` is what the visitor typed: do not log it where it could carry personal data without your own redaction.

```js
document.querySelector('ai-search').addEventListener('ai-search:result-click', (e) => {
  navigator.sendBeacon('/analytics', JSON.stringify(e.detail));
});
```

## Theming

Set any of these custom properties on `ai-search` (or an ancestor). The defaults meet WCAG 2.2 AA; if you change a colour, re-check the pair (`widget/test/i18n-styles.test.js` lists the pairs, and `node --test widget/test/` checks the defaults).

| Variable | Default | Used for |
| --- | --- | --- |
| `--ai-search-font-family` | `inherit` | All text |
| `--ai-search-font-size` | `1rem` | Base size |
| `--ai-search-color-fg` | `#1a1a1a` | Text |
| `--ai-search-color-muted` | `#595959` | Secondary text, placeholder, URLs |
| `--ai-search-color-bg` | `#ffffff` | Input and page background |
| `--ai-search-color-surface` | `#f4f4f4` | Summary panel |
| `--ai-search-color-border` | `#767676` | Input border (needs 3:1 on bg) |
| `--ai-search-color-divider` | `#d4d4d4` | Decorative separators |
| `--ai-search-color-accent` | `#0b5cad` | Links, buttons |
| `--ai-search-color-accent-fg` | `#ffffff` | Text on accent buttons |
| `--ai-search-color-focus` | `#0b5cad` | Focus ring (needs 3:1 on bg and surface) |
| `--ai-search-color-warning-bg` / `-fg` | `#fff4e5` / `#5c3b00` | Plain-results note |
| `--ai-search-color-error` | `#a40000` | Error text and border |
| `--ai-search-radius` | `6px` | Corner radius |
| `--ai-search-gap` | `1rem` | Spacing between sections |
| `--ai-search-max-width` | `none` | Width cap of the widget |

```css
ai-search { --ai-search-color-accent: #8a1538; --ai-search-radius: 0; --ai-search-max-width: 48rem; }
```

## Accessibility (WCAG 2.2 AA)

`role="search"` form with a labelled input; everything is keyboard operable with a visible 3px focus ring; controls are at least 44px, links at least 24px; `aria-busy` while loading; the result count is a polite live region. The streamed summary is not re-announced on every token: while streaming, its visual text is hidden from assistive technology and a polite live region announces complete sentences at most every 2.5 s, then the final text is exposed and "Summary ready." is announced. Animation (the streaming dot) only runs under `prefers-reduced-motion: no-preference`. `lang` is set on the widget and on results in another locale. Headings use `role="heading"` with `aria-level` from `heading-level` so they fit the host page's outline.

Verified by calculation only (colour contrast, in the test suite). Not yet verified with a screen reader or browser: do this before the Phase 1 exit (NVDA + Firefox, VoiceOver + Safari, keyboard-only, 200% zoom and 320 px reflow).

## Security (OWASP LLM05: model output is untrusted)

- **No `innerHTML` for model or API text anywhere.** The summary goes `markdown.js` → AST → `createElement` / `createTextNode`. Raw HTML in the summary is shown as literal text; images are never rendered (alt text only); headings, tables and code blocks are not supported.
- **Links only to known URLs.** A markdown link survives only if its URL exactly equals a URL delivered in a `results` event, a `/search` response or a `citation` event, and is plain `http(s)`. `javascript:`, `data:`, relative and look-alike URLs (a trailing slash difference is enough) become plain text with the URL dropped. Citation markers `[n]` link only if a `citation` event resolved them. Result links are validated the same way (`urls.js`).
- Every SSE payload is validated (types, URL scheme, size caps); malformed events are ignored; nothing is processed after `done` or `error`.
- Server-supplied `detail` text from errors is never shown; messages are the widget's own FR/EN strings plus the request id for support.
- **Keys.** The browser holds no secret. `public-key` exists only for plugin-less sites and only grants search on public content (core restricts it by `Origin`). The widget never sends `X-End-User-IP` or an `Authorization` header; the proxy sets the visitor IP (ADR-0003).
- Styles are applied with a constructed stylesheet and no inline `style` attributes, so a CSP without `'unsafe-inline'` for styles works. The widget needs `connect-src` for the endpoint only.
- The rendering rules above are covered by `test/markdown.test.js`. Prompt-injection resistance of the answer itself is a core concern (LLM01) and part of the Phase 1 security review.

## Files

| File | Role |
| --- | --- |
| `ai-search.js` | The custom element: DOM, rendering, events, announcer |
| `session.js` | Runs `/answer` (or `/search`), fallback, paging, cancellation, state (no DOM) |
| `answer.js` | Pure stream reducer, grouping, request slot, sentence chunker |
| `sse.js` | Incremental `text/event-stream` parser and `fetch` reader |
| `markdown.js`, `urls.js` | Restricted markdown to DOM; URL gate |
| `i18n.js`, `styles.js` | FR/EN strings; theme tokens and CSS |
| `mock.js`, `demo/index.html` | Mock backend and demo page |
| `test/` | `node --test widget/test/` (Node 22+, no dependencies) |

## Tests

```sh
node --test widget/test/
```

Unit tests cover the pure modules (SSE chunk boundaries, markdown refusals, stream state, cancellation, FR/EN key parity, default contrast). The custom element itself needs a browser and has no automated test yet.
