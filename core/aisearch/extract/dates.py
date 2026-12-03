"""Timestamp parsing for sitemap ``lastmod``, ``<meta>`` dates and HTTP ``Last-Modified``."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time
from email.utils import parsedate_to_datetime

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_timestamp(value: str | None) -> datetime | None:
    """An aware datetime from W3C/ISO 8601 (sitemap, meta tags) or RFC 7231 (HTTP) text.

    A value without an offset is read as UTC; a date alone is midnight UTC. ``None`` for
    anything unreadable, so a bad date never fails a page.
    """
    if not value or not value.strip():
        return None
    text = value.strip()
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
    if parsed is None:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def latest_possible(value: str | None) -> datetime | None:
    """Like :func:`parse_timestamp`, but a date alone means the *end* of that day.

    Used to decide whether a page can be skipped as "not changed since": a page whose
    ``lastmod`` is only a date could have changed any time that day, so it is skipped only
    when the whole day is over.
    """
    parsed = parse_timestamp(value)
    if parsed is not None and value is not None and _DATE_ONLY.match(value.strip()):
        return datetime.combine(parsed.date(), time.max, tzinfo=UTC)
    return parsed
