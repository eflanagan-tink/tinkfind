"""HTTP client rules shared by the crawler (page fetching, pushes to the core) and the eval
harness: where a site key may travel in clear, how long to wait after a ``Retry-After``, and the
exponential backoff between retries."""

from __future__ import annotations

import random
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from aisearch.db import utcnow

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def check_core_url(url: str, *, allow_insecure: bool = False) -> str:
    """The core URL without a trailing slash. The key travels in clear over plain http, so that
    is refused except to this machine (TLS ends at NetScaler in the real environments).
    Raises ``ValueError``."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Not a valid core URL: {url!r}")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK_HOSTS and not allow_insecure:
        raise ValueError(
            "Refusing to send the site key over plain http to a remote host "
            "(--allow-insecure-http overrides)."
        )
    return url.rstrip("/")


def retry_after_seconds(headers: Mapping[str, str], *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (RFC 9110: delay-seconds or an HTTP-date),
    never negative; ``None`` when absent or unreadable. ``headers`` is case-insensitive when it
    is an ``httpx.Headers``."""
    value = (headers.get("retry-after") or "").strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - (now or utcnow())).total_seconds())


def backoff_delay(
    attempt: int, *, base: float, cap: float, retry_after: float | None = None
) -> float:
    """Seconds to wait before retry number ``attempt`` (from 0): ``base * 2**attempt``, at least
    the server's ``Retry-After``, at most ``cap``, plus up to 10% jitter."""
    delay = base * (2**attempt)
    if retry_after is not None:
        delay = max(delay, retry_after)
    delay = min(delay, cap)
    return delay + random.uniform(0, delay * 0.1)  # noqa: S311 - jitter, not security
