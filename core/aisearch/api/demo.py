"""A plugin-less demo page for one site: ``GET /demo/{site_slug}``. Registered only when
``APP_ENV=local`` (see :func:`aisearch.app.create_app`), so the route does not exist elsewhere.

The page loads the widget from this core (``/widget/ai-search.js``) and points it at ``/v1`` on the
same origin, so ``/v1/search`` and ``/v1/answer`` go out with ``X-Search-Key`` and a real browser
``Origin``. The core never puts the site's public key in the page. The developer pastes it:

* **URL fragment** ``/demo/<slug>#public-key=aipk_...``. A fragment is never sent to a server, so it
  is in no access log, proxy or ``Referer``. The page saves the key to ``localStorage`` and removes
  the fragment from the address bar.
* **``localStorage``** (``aisearch.public-key.<slug>``), which the fragment fills and the page's own
  form fills when neither is there.

A query-string parameter is deliberately not supported: it would reach the server and its logs.
The Origin check still applies: the site's domains must include ``localhost`` / ``127.0.0.1``; the
page says so when they do not.
"""

from __future__ import annotations

import base64
import hashlib
from html import escape
from typing import Final

from fastapi import APIRouter, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse

from aisearch.api.deps import ServicesDep
from aisearch.db import session_scope
from aisearch.tenants.domains import host_allowed
from aisearch.tenants.service import TenantService

router = APIRouter(include_in_schema=False)

_STYLE: Final = """
body { font-family: system-ui, sans-serif; line-height: 1.5; margin: 0; color: #1a1a1a;
  background: #fff; }
main { max-width: 46rem; margin: 0 auto; padding: 1.5rem 1rem 4rem; }
h1 { font-size: 1.5rem; margin-top: 0; }
.note { color: #595959; font-size: .9rem; }
.warn { background: #fff4e5; color: #5c3b00; padding: .5rem .75rem; border-radius: 6px; }
form, .bar { display: flex; flex-wrap: wrap; gap: .5rem; margin: 1rem 0; align-items: center; }
input, button, select { min-height: 2.5rem; padding: .25rem .75rem; font: inherit; }
input { flex: 1 1 18rem; }
code { background: #f4f4f4; padding: 0 .25rem; }
[hidden] { display: none; }
"""

# The only script. It reads the site from data-site (escaped by the server), so its text is
# constant and the Content-Security-Policy can name its hash instead of allowing 'unsafe-inline'.
_SCRIPT: Final = """
import '/widget/ai-search.js';

const slug = document.body.dataset.site;
const storeKey = 'aisearch.public-key.' + slug;
const valid = /^aipk_[A-Za-z0-9._-]+$/;
const mount = document.getElementById('mount');
const form = document.getElementById('key-form');
const bar = document.getElementById('bar');
const mode = document.getElementById('mode');

function load() {
  const hash = new URLSearchParams(location.hash.slice(1)).get('public-key');
  if (hash && valid.test(hash)) {
    localStorage.setItem(storeKey, hash);
    history.replaceState(null, '', location.pathname + location.search);
  }
  const saved = localStorage.getItem(storeKey);
  return saved && valid.test(saved) ? saved : null;
}

function show(key) {
  mount.replaceChildren();
  form.hidden = key !== null;
  bar.hidden = key === null;
  if (key === null) {
    mode.textContent =
      'No public key yet. Paste the site\\u2019s aipk_ key below; it stays in this browser.';
    return;
  }
  mode.textContent =
    'Live: /v1/search and /v1/answer on this origin, with the public key from this browser.';
  const el = document.createElement('ai-search');
  el.setAttribute('endpoint', '/v1');
  el.setAttribute('public-key', key);
  el.setAttribute('locale', document.getElementById('lang').value);
  mount.append(el);
}

form.addEventListener('submit', (e) => {
  e.preventDefault();
  const value = document.getElementById('key').value.trim();
  if (!valid.test(value)) { mode.textContent = 'That is not a public key (aipk_...).'; return; }
  localStorage.setItem(storeKey, value);
  show(value);
});
document.getElementById('forget').addEventListener('click', () => {
  localStorage.removeItem(storeKey);
  show(null);
});
document.getElementById('lang').addEventListener('change', (e) => {
  document.documentElement.lang = e.target.value;
  mount.firstElementChild?.setAttribute('locale', e.target.value);
});
show(load());
"""


def _hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


CSP: Final = "; ".join(
    (
        "default-src 'none'",
        f"script-src 'self' {_hash(_SCRIPT)}",
        f"style-src {_hash(_STYLE)}",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    )
)


def render_page(slug: str, name: str, *, host_note: str | None) -> str:
    warning = f'<p class="warn" role="note">{escape(host_note)}</p>' if host_note else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{escape(name)}: AI Search demo</title>
<style>{_STYLE}</style>
</head>
<body data-site="{escape(slug, quote=True)}">
<main>
<h1>{escape(name)}: AI Search demo</h1>
<p class="note">Local only. Served by the core; the widget runs against this core, not a mock.</p>
{warning}
<p class="note" id="mode" role="status"></p>
<form id="key-form" hidden>
  <label for="key">Public key</label>
  <input id="key" name="key" autocomplete="off" spellcheck="false" placeholder="aipk_...">
  <button type="submit">Use this key</button>
</form>
<div class="bar" id="bar" hidden>
  <label>Language
    <select id="lang">
      <option value="en">English</option>
      <option value="fr">Fran&ccedil;ais</option>
    </select>
  </label>
  <button type="button" id="forget">Forget the key</button>
</div>
<div id="mount"></div>
</main>
<script type="module">{_SCRIPT}</script>
</body>
</html>
"""


@router.get("/demo/{site_slug}")
async def demo(site_slug: str, request: Request, services: ServicesDep) -> Response:
    def load() -> tuple[str, str, list[str]]:
        with session_scope(services.session_factory) as session:
            tenant = TenantService(session).get_tenant(site_slug)  # 404 problem+json if unknown
            return tenant.name, tenant.slug, list(tenant.allowed_domains)

    name, slug, domains = await run_in_threadpool(load)

    host = request.url.hostname
    host_note = None
    if not host_allowed(host, domains):
        flags = " ".join(f"-d {d}" for d in [*domains, "localhost", "127.0.0.1"])
        host_note = (
            f"This site's registered domains do not include {host}, so the core will answer 403 "
            "to the widget. Add the local hosts (the option replaces the list): "
            f"python -m aisearch.cli tenant update {slug} {flags}"
        )
    return HTMLResponse(
        render_page(slug, name, host_note=host_note),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": CSP,
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )
