"""Key scopes on the real endpoints (docs/api/openapi.yaml, "Authentication").

A response that is not 401, 403 or 429 means the request got past authentication, scope and
rate limiting to the handler, which is how these tests tell "accepted" from "refused"."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from aisearch.api.origins import OriginPolicy
from aisearch.auth import Principal
from aisearch.db import session_scope
from aisearch.errors import ValidationProblem
from aisearch.tenants.service import TenantService
from tests.conftest import DOCUMENT, SEARCH_BODY, TenantKeys, bearer, public_headers, services_of

REFUSED = (401, 403, 429)


# --- write endpoints are secret-key only ---

WRITES = [
    ("PUT", "/v1/documents/123%3Afr", DOCUMENT),
    ("DELETE", "/v1/documents/123%3Afr", None),
    ("DELETE", "/v1/documents", None),
    ("POST", "/v1/documents:bulk", {"generation": "g1", "documents": [DOCUMENT]}),
    ("POST", "/v1/reindex/g1:complete", None),
]


@pytest.mark.parametrize(("method", "path", "body"), WRITES)
async def test_secret_key_is_accepted_on_every_write(
    client: httpx.AsyncClient, tenant: TenantKeys, method: str, path: str, body: object
) -> None:
    response = await client.request(method, path, json=body, headers=bearer(tenant.secret))
    assert response.status_code not in REFUSED


@pytest.mark.parametrize(("method", "path", "body"), WRITES)
async def test_public_key_is_forbidden_on_every_write(
    client: httpx.AsyncClient, tenant: TenantKeys, method: str, path: str, body: object
) -> None:
    response = await client.request(method, path, json=body, headers=public_headers(tenant.public))
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("application/problem+json")


@pytest.mark.parametrize(("method", "path", "body"), WRITES)
async def test_no_key_is_401_before_the_body_is_even_validated(
    client: httpx.AsyncClient, method: str, path: str, body: object
) -> None:
    response = await client.request(method, path, json={"junk": True})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


# --- misplaced and bad keys are 401 ---


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/v1/search"), ("POST", "/v1/answer"), ("DELETE", "/v1/documents/123%3Afr")],
)
async def test_public_key_as_bearer_is_401(
    client: httpx.AsyncClient, tenant: TenantKeys, method: str, path: str
) -> None:
    response = await client.request(method, path, json=SEARCH_BODY, headers=bearer(tenant.public))
    assert response.status_code == 401


async def test_secret_key_in_x_search_key_is_401(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    response = await client.post(
        "/v1/search", json=SEARCH_BODY, headers=public_headers(tenant.secret)
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer aisk_000000000000." + "a" * 43},  # well formed, unknown
        {"Authorization": "Bearer nonsense"},
        {"Authorization": "Basic Zm9vOmJhcg=="},
        {"X-Search-Key": "aipk_000000000000." + "a" * 43, "Origin": "https://www.example.com"},
    ],
)
async def test_unknown_or_malformed_credentials_are_401(
    client: httpx.AsyncClient, tenant: TenantKeys, headers: dict[str, str]
) -> None:
    response = await client.post("/v1/search", json=SEARCH_BODY, headers=headers)
    assert response.status_code == 401


async def test_a_wrong_secret_with_a_valid_key_id_is_401(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    key_id = tenant.secret.split("_", 1)[1].split(".", 1)[0]
    forged = f"aisk_{key_id}.{'b' * 43}"
    response = await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(forged))
    assert response.status_code == 401


async def test_revoked_key_is_401(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    key_id = tenant.secret.split("_", 1)[1].split(".", 1)[0]
    with session_scope(services_of(app).session_factory) as session:
        TenantService(session).revoke_key(tenant.slug, key_id)
    response = await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(tenant.secret))
    assert response.status_code == 401


# --- public key: search and answer, from registered domains only ---


@pytest.mark.parametrize("path", ["/v1/search", "/v1/answer"])
async def test_public_key_is_accepted_on_search_and_answer_from_an_allowed_origin(
    client: httpx.AsyncClient, tenant: TenantKeys, path: str
) -> None:
    for origin in ("https://www.example.com", "http://www.example.com:8080", "https://a.demo.test"):
        response = await client.post(
            path, json=SEARCH_BODY, headers=public_headers(tenant.public, origin)
        )
        assert response.status_code not in REFUSED, origin


async def test_public_key_falls_back_to_referer_when_there_is_no_origin(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    headers = public_headers(tenant.public, origin=None) | {
        "Referer": "https://www.example.com/fr/recherche?q=billet"
    }
    response = await client.post("/v1/search", json=SEARCH_BODY, headers=headers)
    assert response.status_code not in REFUSED


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example.net",
        "https://www.example.com.evil.net",  # suffix trick
        "https://demo.test",  # "*.demo.test" matches subdomains only
        "null",
    ],
)
async def test_public_key_from_another_origin_is_403(
    client: httpx.AsyncClient, tenant: TenantKeys, origin: str
) -> None:
    response = await client.post(
        "/v1/search", json=SEARCH_BODY, headers=public_headers(tenant.public, origin)
    )
    assert response.status_code == 403
    assert response.json()["type"] == "urn:tink:ai-search:problem:forbidden"


async def test_public_key_with_no_origin_and_no_referer_is_403(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    response = await client.post(
        "/v1/search", json=SEARCH_BODY, headers=public_headers(tenant.public, origin=None)
    )
    assert response.status_code == 403


async def test_a_bad_origin_cannot_be_rescued_by_a_good_referer(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    headers = public_headers(tenant.public, "https://evil.example.net") | {
        "Referer": "https://www.example.com/"
    }
    response = await client.post("/v1/search", json=SEARCH_BODY, headers=headers)
    assert response.status_code == 403


async def test_secret_key_ignores_origin(client: httpx.AsyncClient, tenant: TenantKeys) -> None:
    headers = bearer(tenant.secret) | {"Origin": "https://anything.invalid"}
    response = await client.post("/v1/search", json=SEARCH_BODY, headers=headers)
    assert response.status_code not in REFUSED


async def test_disabled_site_is_refused(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    with session_scope(services_of(app).session_factory) as session:
        TenantService(session).update_tenant(tenant.slug, enabled=False)
    response = await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(tenant.secret))
    assert response.status_code == 403


# --- CORS for the plugin-less widget ---


async def test_preflight_is_answered_without_a_key_and_responses_echo_the_origin(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    preflight = await client.options(
        "/v1/answer",
        headers={
            "Origin": "https://www.example.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-search-key",
        },
    )
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == "https://www.example.com"
    assert "x-search-key" in preflight.headers["access-control-allow-headers"].lower()

    actual = await client.post(
        "/v1/search", json=SEARCH_BODY, headers=public_headers(tenant.public)
    )
    assert actual.headers["access-control-allow-origin"] == "https://www.example.com"

    # Server-to-server traffic through the plugin proxy gets no CORS headers.
    proxied = await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(tenant.secret))
    assert "access-control-allow-origin" not in proxied.headers


# --- tenant locale restriction ---


def test_principal_rejects_a_locale_the_site_does_not_serve() -> None:
    principal = Principal("t", "demo", "aisearch-demo", ("fr",), "k", "secret")
    principal.require_locale("fr")
    with pytest.raises(ValidationProblem) as raised:
        principal.require_locale("en")
    assert raised.value.extra["errors"][0]["pointer"] == "/locale"


async def test_cors_headers_go_only_to_registered_domains_of_enabled_sites(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    def preflight(origin: str) -> object:
        return client.options(
            "/v1/search",
            headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
        )

    registered = await preflight("https://www.example.com")
    assert registered.headers["access-control-allow-origin"] == "https://www.example.com"
    assert "x-search-key" in registered.headers["access-control-allow-headers"].lower()

    for origin in ("https://evil.example.org", "null", "https://example.com"):
        refused = await preflight(origin)  # no allow headers: the browser refuses
        assert refused.status_code == 204
        assert not [h for h in refused.headers if h.startswith("access-control-")], origin

    wildcard = await preflight("https://shop.demo.test")  # registered as *.demo.test
    assert wildcard.headers["access-control-allow-origin"] == "https://shop.demo.test"

    # A response is readable by the registered origin only, whatever key it presents.
    other = await client.post(
        "/v1/search",
        json=SEARCH_BODY,
        headers=public_headers(tenant.public, "https://evil.example.org"),
    )
    assert other.status_code == 403
    assert "access-control-allow-origin" not in other.headers


async def test_a_disabled_site_gets_no_cors_headers(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    with session_scope(services_of(app).session_factory) as session:
        TenantService(session).update_tenant(tenant.slug, enabled=False)
    preflight = await client.options(
        "/v1/answer",
        headers={"Origin": "https://www.example.com", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in preflight.headers


async def test_the_origin_policy_reads_the_domains_once_per_ttl_for_concurrent_callers(
    app: FastAPI, tenant: TenantKeys
) -> None:
    now = 1000.0
    policy = OriginPolicy(services_of(app).session_factory, ttl=60.0, clock=lambda: now)
    loads = 0
    load = policy._load

    def counting() -> frozenset[str]:
        nonlocal loads
        loads += 1
        return load()

    policy._load = counting  # type: ignore[method-assign]

    answers = await asyncio.gather(*(policy.allows("https://www.example.com") for _ in range(20)))
    assert all(answers) and loads == 1
    assert await policy.allows("https://elsewhere.test") is False and loads == 1

    now += 61
    assert await policy.allows("https://www.example.com") and loads == 2
