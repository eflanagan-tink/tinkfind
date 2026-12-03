"""Rate limiting: the limiter, per-site and per-visitor policy, and the X-End-User-IP trust rule."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from fastapi import FastAPI

from aisearch.app import create_app
from aisearch.config import Settings
from aisearch.interfaces import RateLimitCheck, RateLimitRule
from aisearch.ratelimit.identity import VisitorHasher, resolve_visitor_ip
from aisearch.ratelimit.memory import InMemoryRateLimiter
from tests.conftest import SEARCH_BODY, TenantKeys, bearer, public_headers, services_of

# --- the in-memory limiter ---


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_sliding_window_denies_then_recovers() -> None:
    clock = Clock()
    limiter = InMemoryRateLimiter(clock)
    check = RateLimitCheck("k", RateLimitRule("r", limit=2, window_seconds=60))

    assert (await limiter.hit([check])).allowed
    clock.now += 10
    assert (await limiter.hit([check])).allowed
    denied = await limiter.hit([check])
    assert not denied.allowed
    assert denied.rule == "r"
    assert denied.retry_after_seconds == 50  # the first hit leaves the window 50 s from now

    clock.now += 50
    assert (await limiter.hit([check])).allowed


async def test_a_denied_request_charges_no_counter() -> None:
    limiter = InMemoryRateLimiter(Clock())
    site = RateLimitCheck("site", RateLimitRule("site", limit=100, window_seconds=60))
    visitor = RateLimitCheck("visitor", RateLimitRule("visitor", limit=1, window_seconds=60))
    assert (await limiter.hit([site, visitor])).allowed
    assert not (await limiter.hit([site, visitor])).allowed
    # Only the one allowed request was charged to the site counter: 98 more fit.
    for _ in range(98):
        assert (await limiter.hit([site])).allowed
    assert (await limiter.hit([site])).remaining == 0


async def test_retry_after_is_the_longest_of_the_exceeded_rules() -> None:
    clock = Clock()
    limiter = InMemoryRateLimiter(clock)
    minute = RateLimitCheck("v", RateLimitRule("per_minute", 1, 60))
    day = RateLimitCheck("v", RateLimitRule("per_day", 1, 86_400))
    assert (await limiter.hit([minute, day])).allowed
    denied = await limiter.hit([minute, day])
    assert (denied.rule, denied.retry_after_seconds) == ("per_day", 86_400)


# --- who is the visitor ---


def test_secret_key_trusts_x_end_user_ip_but_public_key_never_does() -> None:
    assert resolve_visitor_ip("secret", "198.51.100.7", "10.0.0.1") == "198.51.100.7"
    assert resolve_visitor_ip("public", "198.51.100.7", "203.0.113.9") == "203.0.113.9"


def test_invalid_or_missing_header_falls_back_to_the_socket_address() -> None:
    assert resolve_visitor_ip("secret", None, "10.0.0.1") == "10.0.0.1"
    assert resolve_visitor_ip("secret", "not-an-ip", "10.0.0.1") == "10.0.0.1"
    assert resolve_visitor_ip("secret", " ", None) == "unknown"


def test_ipv6_visitors_are_counted_per_64_bit_prefix() -> None:
    first = resolve_visitor_ip("secret", "2001:db8:1:2:aaaa::1", None)
    second = resolve_visitor_ip("secret", "2001:db8:1:2:bbbb::9", None)
    other = resolve_visitor_ip("secret", "2001:db8:1:3::1", None)
    assert first == second != other


def test_visitor_key_is_a_salted_hash_that_rotates_daily_and_hides_the_ip() -> None:
    from datetime import UTC, datetime

    hasher = VisitorHasher(b"salt")
    today = datetime(2026, 12, 3, 12, tzinfo=UTC)
    tomorrow = datetime(2026, 12, 4, 12, tzinfo=UTC)
    key = hasher.visitor_key("ten_1", "198.51.100.7", today)
    assert "198.51.100.7" not in key
    assert key == hasher.visitor_key("ten_1", "198.51.100.7", today)
    assert key != hasher.visitor_key("ten_1", "198.51.100.7", tomorrow)
    assert key != VisitorHasher(b"other").visitor_key("ten_1", "198.51.100.7", today)


# --- through the API ---


@pytest.fixture
def tight_app(make_settings: Callable[..., Settings]) -> FastAPI:
    return create_app(
        make_settings(
            rate_limit_visitor_search_per_minute=2,
            rate_limit_tenant_search_per_minute=5,
            rate_limit_visitor_answer_per_minute=1,
        )
    )


@pytest.fixture
def tight_tenant(tight_app: FastAPI) -> TenantKeys:
    from aisearch.db import session_scope
    from aisearch.tenants.service import TenantService

    with session_scope(services_of(tight_app).session_factory) as session:
        service = TenantService(session)
        created = service.create_tenant("Tight", allowed_domains=["www.example.com"])
        secret = service.issue_key(created.id, "secret")
        public = service.issue_key(created.id, "public")
        return TenantKeys(created.id, created.slug, secret.plaintext, public.plaintext)


async def search(client: httpx.AsyncClient, headers: dict[str, str]) -> httpx.Response:
    return await client.post("/v1/search", json=SEARCH_BODY, headers=headers)


async def test_visitor_limit_returns_429_with_retry_after_and_a_problem_body(
    tight_app: FastAPI,
    tight_tenant: TenantKeys,
    make_client: Callable[..., httpx.AsyncClient],
) -> None:
    headers = bearer(tight_tenant.secret) | {"X-End-User-IP": "198.51.100.7"}
    async with make_client(tight_app) as client:
        assert (await search(client, headers)).status_code == 200
        assert (await search(client, headers)).status_code == 200
        limited = await search(client, headers)
    assert limited.status_code == 429
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    assert limited.headers["content-type"].startswith("application/problem+json")
    body = limited.json()
    assert body["type"] == "urn:tink:ai-search:problem:rate-limited"
    assert body["status"] == 429
    assert body["detail"] == "Visitor rate limit exceeded."
    assert body["instance"] == "/v1/search"


async def test_with_a_secret_key_each_forwarded_ip_is_its_own_visitor(
    tight_app: FastAPI,
    tight_tenant: TenantKeys,
    make_client: Callable[..., httpx.AsyncClient],
) -> None:
    async with make_client(tight_app) as client:
        for visitor in ("198.51.100.1", "198.51.100.2"):
            headers = bearer(tight_tenant.secret) | {"X-End-User-IP": visitor}
            assert (await search(client, headers)).status_code == 200
            assert (await search(client, headers)).status_code == 200
            assert (await search(client, headers)).status_code == 429


async def test_with_a_public_key_x_end_user_ip_is_ignored_and_the_socket_address_counts(
    tight_app: FastAPI,
    tight_tenant: TenantKeys,
    make_client: Callable[..., httpx.AsyncClient],
) -> None:
    async with make_client(tight_app, "203.0.113.9") as client:
        statuses = []
        for spoofed in ("198.51.100.1", "198.51.100.2", "198.51.100.3"):
            headers = public_headers(tight_tenant.public) | {"X-End-User-IP": spoofed}
            statuses.append((await search(client, headers)).status_code)
    assert statuses == [200, 200, 429]  # rotating the header did not buy a fresh allowance

    # A different socket address is a different visitor.
    async with make_client(tight_app, "203.0.113.10") as other:
        assert (await search(other, public_headers(tight_tenant.public))).status_code == 200


async def test_secret_key_without_the_header_is_limited_by_socket_address(
    tight_app: FastAPI,
    tight_tenant: TenantKeys,
    make_client: Callable[..., httpx.AsyncClient],
) -> None:
    async with make_client(tight_app, "10.1.1.1") as client:
        codes = [(await search(client, bearer(tight_tenant.secret))).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


async def test_site_limit_applies_across_visitors(
    tight_app: FastAPI,
    tight_tenant: TenantKeys,
    make_client: Callable[..., httpx.AsyncClient],
) -> None:
    async with make_client(tight_app) as client:
        responses = []
        for number in range(7):
            headers = bearer(tight_tenant.secret) | {"X-End-User-IP": f"198.51.100.{number}"}
            responses.append(await search(client, headers))
    assert [r.status_code for r in responses] == [200] * 5 + [429, 429]
    # Reported as the site's limit, not a visitor's.
    assert responses[-1].json()["detail"] == "Site rate limit exceeded."


async def test_answer_has_its_own_tighter_visitor_limit(
    tight_app: FastAPI,
    tight_tenant: TenantKeys,
    make_client: Callable[..., httpx.AsyncClient],
) -> None:
    headers = bearer(tight_tenant.secret) | {"X-End-User-IP": "198.51.100.7"}
    async with make_client(tight_app) as client:
        first = await client.post("/v1/answer", json=SEARCH_BODY, headers=headers)
        second = await client.post("/v1/answer", json=SEARCH_BODY, headers=headers)
        # Search is a separate allowance for the same visitor.
        searched = await search(client, headers)
    assert (first.status_code, second.status_code) == (200, 429)
    assert searched.status_code == 200
