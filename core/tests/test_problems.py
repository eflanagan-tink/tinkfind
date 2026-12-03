"""Every error is application/problem+json in the contract's shape (RFC 9457)."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from tests.conftest import DOCUMENT, SEARCH_BODY, TenantKeys, bearer

PROBLEM_URN = "urn:tink:ai-search:problem:"


def assert_problem(response: httpx.Response, status: int, slug: str) -> dict[str, object]:
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["type"] == PROBLEM_URN + slug
    assert body["status"] == status
    assert isinstance(body["title"], str) and body["title"]
    assert body["request_id"] == response.headers["x-request-id"]
    return body  # type: ignore[no-any-return]


async def test_401_shape(client: httpx.AsyncClient) -> None:
    response = await client.post("/v1/search", json=SEARCH_BODY)
    body = assert_problem(response, 401, "unauthorized")
    assert body["instance"] == "/v1/search"
    assert response.headers["www-authenticate"] == "Bearer"


async def test_instance_keeps_the_percent_encoded_colon_and_drops_the_query_string(
    client: httpx.AsyncClient,
) -> None:
    response = await client.delete("/v1/documents/123%3Afr?secret=1")
    assert assert_problem(response, 401, "unauthorized")["instance"] == "/v1/documents/123%3Afr"


async def test_validation_errors_are_422_with_json_pointers(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    bad = {"query": "", "locale": "zz-private", "filters": {"type": ["page", "page"]}, "limit": 99}
    response = await client.post("/v1/search", json=bad, headers=bearer(tenant.secret))
    body = assert_problem(response, 422, "validation-error")
    pointers = {e["pointer"] for e in body["errors"]}  # type: ignore[attr-defined]
    assert {"/query", "/locale", "/filters/type", "/limit"} <= pointers
    assert "zz-private" not in response.text  # offending input is never echoed back


async def test_document_rules_from_the_contract_are_enforced(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    cases = {
        "/access": DOCUMENT | {"access": "private"},
        "/locale": DOCUMENT | {"id": "123:en"},  # id suffix differs from locale
        "/url": DOCUMENT | {"url": "ftp://example.com/x"},
        "/updated_at": DOCUMENT | {"updated_at": "2026-11-20T15:04:05"},  # no offset
        "/extra": DOCUMENT | {"extra": 1},  # unknown top-level field
    }
    for pointer, document in cases.items():
        response = await client.put(
            "/v1/documents/123%3Afr", json=document, headers=bearer(tenant.secret)
        )
        body = assert_problem(response, 422, "validation-error")
        assert pointer in {e["pointer"] for e in body["errors"]}, pointer  # type: ignore[attr-defined]


async def test_answer_refuses_cursor_and_large_limit(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    response = await client.post(
        "/v1/answer",
        json=SEARCH_BODY | {"cursor": "abc", "limit": 21},
        headers=bearer(tenant.secret),
    )
    body = assert_problem(response, 422, "validation-error")
    assert {"/cursor", "/limit"} <= {e["pointer"] for e in body["errors"]}  # type: ignore[attr-defined]


async def test_malformed_json_is_400(client: httpx.AsyncClient, tenant: TenantKeys) -> None:
    response = await client.post(
        "/v1/search",
        content=b'{"query": ',
        headers=bearer(tenant.secret) | {"Content-Type": "application/json"},
    )
    assert_problem(response, 400, "bad-request")


async def test_bad_path_parameter_is_422(client: httpx.AsyncClient, tenant: TenantKeys) -> None:
    response = await client.delete("/v1/documents/nocolon", headers=bearer(tenant.secret))
    assert_problem(response, 422, "validation-error")


async def test_unknown_route_and_wrong_method(client: httpx.AsyncClient) -> None:
    assert_problem(await client.get("/v1/nope"), 404, "not-found")
    response = await client.get("/v1/search")
    assert_problem(response, 405, "method-not-allowed")
    assert "POST" in response.headers["allow"]


async def test_oversized_body_is_413(client: httpx.AsyncClient, tenant: TenantKeys) -> None:
    response = await client.post(
        "/v1/documents:bulk",
        content=b"x",
        headers=bearer(tenant.secret) | {"Content-Length": str(17 * 1024 * 1024)},
    )
    assert_problem(response, 413, "payload-too-large")


async def test_unexpected_exception_is_a_500_problem_without_internals(app: FastAPI) -> None:
    async def boom() -> None:
        raise RuntimeError("leaky detail: visitor typed jane@example.com")

    app.add_api_route("/boom", boom)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/boom")
    body = assert_problem(response, 500, "internal-error")
    assert "jane@example.com" not in response.text
    assert "leaky" not in str(body)


@pytest.mark.parametrize("sent", ["abc-123", "a" * 64])
async def test_request_id_is_echoed_and_otherwise_generated(
    client: httpx.AsyncClient, sent: str
) -> None:
    echoed = await client.get("/v1/health", headers={"X-Request-Id": sent})
    assert echoed.headers["x-request-id"] == sent
    for bad in ("a" * 65, "has space", "new\nline"):
        try:
            replaced = await client.get("/v1/health", headers={"X-Request-Id": bad})
        except httpx.InvalidURL:  # httpx may refuse the header itself
            continue
        assert replaced.headers["x-request-id"] != bad
        assert 1 <= len(replaced.headers["x-request-id"]) <= 64
