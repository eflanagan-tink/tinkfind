"""Registered domains of a site, and matching a browser's Origin or Referer against them."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterable

from aisearch.extract.urls import host_of, normalize_url

_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"^({_LABEL}\.)*{_LABEL}$")


def normalize_domain(value: str) -> str:
    """Return a registered-domain entry: a lower-case host name, or ``*.host`` for subdomains
    only (``*.example.com`` does not match ``example.com`` itself; register both).

    Tolerates a pasted URL (scheme, port and path are dropped). Raises ``ValueError``."""
    text = value.strip().lower()
    if "://" in text:
        text = host_of(text)
    wildcard = text.startswith("*.")
    host = text[2:] if wildcard else text
    host = host.rstrip(".")
    if not host or len(host) > 253 or not _HOST.match(host):
        raise ValueError(f"{value!r} is not a valid domain name.")
    return f"*.{host}" if wildcard else host


def origin_host(origin: str | None) -> str | None:
    """Host of an ``Origin`` or ``Referer`` header value (or of a document URL), lower-cased,
    a non-ASCII name in its ``xn--`` form as domains are registered; None if unusable (absent,
    the literal ``null``, or not an http(s) URL)."""
    url = normalize_url(origin) if origin else None  # None unless an absolute http(s) URL
    host = host_of(url).rstrip(".") if url else ""
    if host and not host.isascii():
        # Not a valid IDN: kept as is, so it matches no registered domain.
        with contextlib.suppress(UnicodeError):
            host = host.encode("idna").decode("ascii")
    return host or None


def host_allowed(host: str | None, allowed_domains: Iterable[str]) -> bool:
    if not host:
        return False
    for entry in allowed_domains:
        if entry.startswith("*."):
            if host.endswith(entry[1:]):  # "*.example.com" -> ".example.com"
                return True
        elif host == entry:
            return True
    return False
