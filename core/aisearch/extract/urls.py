"""URL helpers shared by the crawler and the extractor."""

from __future__ import annotations

import hashlib
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}
_TRACKING_PARAMS = frozenset(
    {"gclid", "fbclid", "msclkid", "dclid", "mc_cid", "mc_eid", "_ga", "yclid"}
)


def _is_tracking(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith("utm_") or lowered in _TRACKING_PARAMS


def normalize_url(url: str, base: str | None = None) -> str | None:
    """Absolute, comparable form of an http(s) URL, or ``None`` if it is not one.

    Lower-cases scheme and host, drops the fragment, a default port and tracking parameters
    (``utm_*``, ``gclid``, ...), and gives an empty path as ``/``. The rest of the query string
    is kept as is: on many sites it selects the content. Nothing else is rewritten, so two
    URLs that differ only in a trailing slash stay different (the page's ``rel=canonical`` is
    what merges them).
    """
    try:
        parts = urlsplit(urljoin(base, url.strip()) if base else url.strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    host = host.lower()
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc = f"{netloc}:{port}"
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        kept = [(k, v) for k, v in pairs if not _is_tracking(k)]
        if len(kept) != len(pairs):
            query = urlencode(kept)
    return urlunsplit((scheme, netloc, parts.path or "/", query, ""))


def host_of(url: str) -> str:
    """Lower-cased host of ``url`` ('' if none)."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def entity_id_for(canonical_url: str) -> str:
    """Stable ``entity_id`` of a crawled page: 128 bits of SHA-256 of its canonical URL.

    A page found by crawling has no CMS entity id, and its URL is the only identity that is
    stable between runs. The URL itself cannot be the id: the schema allows only
    ``A-Za-z0-9._~-`` (no ``/``, ``?`` or ``%``) and 128 characters, while URLs go to 2048.
    A digest is always valid and does not change when the title or text does. Each translation
    has its own URL, so FR and EN pages get different digests, and the ``:locale`` suffix keeps
    the contract's shape. A page that moves to a new URL becomes a new document, and the old
    one leaves the index at the next full crawl (generation purge).
    """
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:32]
