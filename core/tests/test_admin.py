"""The admin account: the non-local startup guard, Basic auth, and the tenant and key lifecycle."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from aisearch.app import create_app
from aisearch.config import Settings, check_startup
from aisearch.db import create_tables
from aisearch.errors import ConfigError
from tests.conftest import SEARCH_BODY, bearer, services_of

# --- startup guard ---


@pytest.mark.parametrize("env", ["int", "qa", "pp", "prod"])
@pytest.mark.parametrize("password", [None, "admin", ""])
def test_non_local_env_refuses_to_start_without_a_real_admin_password(
    make_settings: Callable[..., Settings], env: str, password: str | None
) -> None:
    settings = make_settings(app_env=env, admin_password=password)
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        check_startup(settings)
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        create_app(settings)  # the factory enforces it too, so uvicorn exits


@pytest.mark.parametrize("env", ["int", "qa", "pp", "prod"])
def test_non_local_env_starts_with_a_non_default_password(
    make_settings: Callable[..., Settings], env: str
) -> None:
    settings = make_settings(app_env=env, admin_password="a-long-unique-passphrase")
    check_startup(settings)
    create_app(settings)


def test_local_env_defaults_to_admin_admin(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings()
    check_startup(settings)
    assert (settings.admin_username, settings.admin_password_value()) == ("admin", "admin")


def test_docs_are_only_served_locally(make_settings: Callable[..., Settings]) -> None:
    prod = create_app(make_settings(app_env="prod", admin_password="a-long-unique-passphrase"))
    assert prod.docs_url is None
    assert prod.openapi_url is None


async def test_non_local_admin_works_only_with_the_configured_password(
    make_settings: Callable[..., Settings], make_client: Callable[..., httpx.AsyncClient]
) -> None:
    app = create_app(make_settings(app_env="qa", admin_password="a-long-unique-passphrase"))
    create_tables(services_of(app).engine)  # outside local this is `cli init-db`, not startup
    async with make_client(app) as client:
        default = await client.get("/admin/tenants", auth=("admin", "admin"))
        configured = await client.get("/admin/tenants", auth=("admin", "a-long-unique-passphrase"))
    assert default.status_code == 401
    assert configured.status_code == 200


# --- Basic auth on the admin API ---


async def test_admin_api_needs_the_admin_account(client: httpx.AsyncClient) -> None:
    anonymous = await client.get("/admin/tenants")
    wrong = await client.get("/admin/tenants", auth=("admin", "nope"))
    wrong_user = await client.get("/admin/tenants", auth=("root", "admin"))
    assert anonymous.status_code == wrong.status_code == wrong_user.status_code == 401
    assert anonymous.headers["www-authenticate"].startswith("Basic")
    assert anonymous.headers["content-type"].startswith("application/problem+json")


async def test_a_site_key_is_not_an_admin_credential(
    client: httpx.AsyncClient, tenant: object
) -> None:
    response = await client.get("/admin/tenants", headers=bearer(tenant.secret))  # type: ignore[attr-defined]
    assert response.status_code == 401


# --- tenant and key lifecycle through the admin API ---

ADMIN = ("admin", "admin")


async def test_created_tenant_gets_a_key_that_works_and_is_shown_only_once(
    client: httpx.AsyncClient,
) -> None:
    created = await client.post(
        "/admin/tenants",
        auth=ADMIN,
        json={
            "name": "VIA Rail demo",
            "allowed_domains": ["demo.example.com"],
            "locales": ["fr", "en"],
            "issue_public_key": True,
        },
    )
    assert created.status_code == 201
    body = created.json()
    secret, public = body["secret_key"]["key"], body["public_key"]["key"]
    assert secret.startswith("aisk_") and public.startswith("aipk_")
    assert body["tenant"]["index_alias"] == "aisearch-via-rail-demo"

    # The keys authenticate.
    ok = await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(secret))
    assert ok.status_code == 200  # past auth
    from_site = await client.post(
        "/v1/search",
        json=SEARCH_BODY,
        headers={"X-Search-Key": public, "Origin": "https://demo.example.com"},
    )
    assert from_site.status_code == 200

    # Listing shows metadata, never a key.
    listing = await client.get("/admin/tenants", auth=ADMIN)
    assert listing.status_code == 200
    assert secret not in listing.text and public not in listing.text
    assert len(listing.json()[0]["keys"]) == 2


async def test_rotate_and_revoke_through_the_admin_api(client: httpx.AsyncClient) -> None:
    created = (
        await client.post("/admin/tenants", auth=ADMIN, json={"name": "Rotating site"})
    ).json()
    old = created["secret_key"]["key"]
    slug = created["tenant"]["slug"]

    rotated = await client.post(
        f"/admin/tenants/{slug}/keys/rotate", auth=ADMIN, json={"kind": "secret"}
    )
    assert rotated.status_code == 201
    new = rotated.json()
    assert (
        await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(old))
    ).status_code == 401
    assert (
        await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(new["key"]))
    ).status_code == 200

    revoked = await client.delete(f"/admin/tenants/{slug}/keys/{new['key_id']}", auth=ADMIN)
    assert revoked.status_code == 204
    assert (
        await client.post("/v1/search", json=SEARCH_BODY, headers=bearer(new["key"]))
    ).status_code == 401


async def test_admin_input_errors_are_problem_details(client: httpx.AsyncClient) -> None:
    bad_domain = await client.post(
        "/admin/tenants", auth=ADMIN, json={"name": "X site", "allowed_domains": ["not a domain"]}
    )
    assert bad_domain.status_code == 422
    assert bad_domain.json()["errors"][0]["pointer"] == "/allowed_domains"

    await client.post("/admin/tenants", auth=ADMIN, json={"name": "Dup site"})
    duplicate = await client.post("/admin/tenants", auth=ADMIN, json={"name": "Dup site"})
    assert duplicate.status_code == 409

    missing = await client.get("/admin/tenants/nope", auth=ADMIN)
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("application/problem+json")
