"""Registered domains of a site, and matching a browser's Origin or Referer against them."""

from __future__ import annotations

import re
from urllib.parse import urlparse

_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"^({_LABEL}\.)*{_LABEL}$")


def normalize_domain(value: str) -> str:
    """Return a registered-domain entry: a lower-case host name, or ``*.host`` for subdomains
    only (``*.example.com`` does not match ``example.com`` itself; register both).

    Tolerates a pasted URL (scheme, port and path are dropped). Raises ``ValueError``."""
    text = value.strip().lower()
    if "://" in text:
        text = urlparse(text).hostname or ""
    wildcard = text.startswith("*.")
    host = text[2:] if wildcard else text
    host = host.rstrip(".")
    if not host or len(host) > 253 or not _HOST.match(host):
        raise ValueError(f"{value!r} is not a valid domain name.")
    return f"*.{host}" if wildcard else host


def origin_host(origin: str | None) -> str | None:
    """Host of an ``Origin`` or ``Referer`` header value, lower-cased; None if unusable
    (absent, the literal ``null``, or not an http(s) URL)."""
    if not origin:
        return None
    parsed = urlparse(origin.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return parsed.hostname.lower().rstrip(".")


def host_allowed(host: str | None, allowed_domains: list[str]) -> bool:
    if not host:
        return False
    for entry in allowed_domains:
        if entry.startswith("*."):
            if host.endswith(entry[1:]):  # "*.example.com" -> ".example.com"
                return True
        elif host == entry:
            return True
    return False
