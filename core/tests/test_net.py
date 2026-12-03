"""The retry and URL rules shared by the crawler and the eval harness."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from aisearch.net import backoff_delay, check_core_url, retry_after_seconds

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def headers(value: str | None) -> httpx.Headers:
    return httpx.Headers({"Retry-After": value} if value is not None else {})


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("7", 7.0),
        (" 2.5 ", 2.5),
        ("0", 0.0),
        ("-3", 0.0),
        ("Tue, 01 Dec 2026 12:01:30 GMT", 90.0),  # an HTTP-date, 90 seconds ahead
        ("Tue, 01 Dec 2026 11:00:00 GMT", 0.0),  # already past
        ("soon", None),
        ("", None),
        (None, None),
    ],
)
def test_retry_after_is_seconds_or_an_http_date(value: str | None, expected: float | None) -> None:
    assert retry_after_seconds(headers(value), now=NOW) == expected


def test_backoff_doubles_honours_retry_after_and_is_capped() -> None:
    def delay(attempt: int, **kwargs: float | None) -> float:
        return backoff_delay(attempt, base=1.0, cap=30.0, **kwargs)  # type: ignore[arg-type]

    assert 1.0 <= delay(0) <= 1.1
    assert 4.0 <= delay(2) <= 4.4
    assert 10.0 <= delay(0, retry_after=10.0) <= 11.0  # the server asked for more
    assert 4.0 <= delay(2, retry_after=1.0) <= 4.4  # the server asked for less
    assert 30.0 <= delay(10) <= 33.0  # capped before the jitter
    assert 30.0 <= delay(0, retry_after=3600.0) <= 33.0


def test_plain_http_is_refused_except_to_this_machine() -> None:
    assert check_core_url("http://127.0.0.1:8000/") == "http://127.0.0.1:8000"
    assert check_core_url("http://localhost:8000") == "http://localhost:8000"
    assert check_core_url("https://core.example.test/") == "https://core.example.test"
    with pytest.raises(ValueError, match="plain http"):
        check_core_url("http://core.example.test")
    assert check_core_url("http://core.example.test", allow_insecure=True)
    with pytest.raises(ValueError, match="Not a valid core URL"):
        check_core_url("ftp://core.example.test")
