"""The widget served by the core (``/widget/``) and the local-only demo page (``/demo/{slug}``)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from aisearch.app import create_app
from aisearch.config import Settings
from tests.conftest import SEARCH_BODY, TenantKeys, public_headers

NOT_DEFAULT_PASSWORD = {"admin_password": "not-the-default"}


@pytest.fixture
def widget_dir(tmp_path: Path) -> Path:
    root = tmp_path / "widget"
    (root / "test").mkdir(parents=True)
    (root / "demo").mkdir()
    (root / "ai-search.js").write_text("import './session.js';\n")
    (root / "session.js").write_text("export const x = 1;\n")
    (root / "test" / "answer.test.js").write_text("// tests\n")
    (root / "demo" / "index.html").write_text("<html></html>")
    (root / "package.json").write_text(json.dumps({"version": "9.8.7"}))
    (tmp_path / "outside.js").write_text("export const outside = 1;\n")
    (root / "link.js").symlink_to(tmp_path / "outside.js")
    return root


@pytest.fixture
async def widget_client(
    make_settings: Callable[..., Settings],
    make_client: Callable[..., httpx.AsyncClient],
    widget_dir: Path,
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(make_settings(widget_dir=widget_dir))
    async with make_client(app) as c:
        yield c


async def test_a_module_is_served_as_javascript_with_revalidating_cache(
    widget_client: httpx.AsyncClient,
) -> None:
    response = await widget_client.get("/widget/ai-search.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "must-revalidate" in response.headers["cache-control"]
    assert response.text.startswith("import './session.js'")

    again = await widget_client.get(
        "/widget/ai-search.js", headers={"If-None-Match": response.headers["etag"]}
    )
    assert again.status_code == 304
    assert again.content == b""


async def test_the_versioned_tree_is_immutable_and_only_for_the_current_version(
    widget_client: httpx.AsyncClient,
) -> None:
    ok = await widget_client.get("/widget/9.8.7/session.js")
    assert ok.status_code == 200
    assert "immutable" in ok.headers["cache-control"]
    assert (await widget_client.get("/widget/9.8.6/session.js")).status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/widget/../outside.js",
        "/widget/%2e%2e/outside.js",
        "/widget/..%2foutside.js",
        "/widget/%2e%2e%2foutside.js",
        "/widget/..%5coutside.js",
        "/widget/9.8.7/..%2foutside.js",
        "/widget/.env",
        "/widget/package.json",
        "/widget/link.js",  # a symlink pointing out of the directory
        "/widget/test/answer.test.js",
        "/widget/test/",
        "/widget/test",
        "/widget/demo/index.html",
        "/widget/",
        "/widget",
        "/widget/ai-search.js%00.txt",
    ],
)
async def test_traversal_hidden_files_the_test_dir_and_listings_are_not_served(
    widget_client: httpx.AsyncClient, path: str
) -> None:
    response = await widget_client.get(path, follow_redirects=True)
    assert response.status_code in (404, 405)
    assert "export const" not in response.text


async def test_the_real_widget_directory_is_the_default_and_excludes_its_tests(
    client: httpx.AsyncClient,
) -> None:
    served = await client.get("/widget/ai-search.js")
    assert served.status_code == 200
    assert "customElements.define" in served.text
    assert (await client.get("/widget/test/session.test.js")).status_code == 404
    assert (await client.get("/widget/README.md")).status_code == 404


async def test_widget_cors_for_a_registered_domain_and_not_for_another(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    allowed = await client.get(
        "/widget/ai-search.js", headers={"Origin": "https://www.example.com"}
    )
    assert allowed.headers["access-control-allow-origin"] == "https://www.example.com"
    assert "access-control-allow-credentials" not in allowed.headers
    assert "origin" in allowed.headers["vary"].lower()

    other = await client.get("/widget/ai-search.js", headers={"Origin": "https://evil.example.org"})
    assert other.status_code == 200  # public code: the browser, not the server, refuses the module
    assert "access-control-allow-origin" not in other.headers

    null = await client.get("/widget/ai-search.js", headers={"Origin": "null"})
    assert "access-control-allow-origin" not in null.headers


async def test_public_key_search_cors_follows_the_domain_check(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    ok = await client.post(
        "/v1/search",
        json=SEARCH_BODY,
        headers=public_headers(tenant.public, "https://www.example.com"),
    )
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == "https://www.example.com"

    # The domain check, not CORS, is the access control: another origin is refused with 403 and
    # without a usable body for a page on that origin to read the hits from.
    refused = await client.post(
        "/v1/search",
        json=SEARCH_BODY,
        headers=public_headers(tenant.public, "https://evil.example.org"),
    )
    assert refused.status_code == 403
    assert "hits" not in refused.json()


async def test_the_demo_page_serves_without_a_key_and_never_contains_one(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    response = await client.get("/demo/demo")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert "script-src 'self' 'sha256-" in response.headers["content-security-policy"]
    assert tenant.public not in response.text
    assert tenant.secret not in response.text
    assert "/widget/ai-search.js" in response.text
    assert "do not include" in response.text  # the host "test" is not a registered domain
    assert (await client.get("/demo/nope")).status_code == 404


async def test_the_demo_page_does_not_exist_outside_local(
    make_settings: Callable[..., Settings], make_client: Callable[..., httpx.AsyncClient]
) -> None:
    for env in ("int", "qa", "pp", "prod"):
        app: FastAPI = create_app(make_settings(app_env=env, **NOT_DEFAULT_PASSWORD))
        async with make_client(app) as c:
            assert (await c.get("/demo/demo")).status_code == 404, env
            assert (await c.get("/widget/ai-search.js")).status_code == 200, env


async def test_a_served_file_is_read_again_only_when_it_changes(
    widget_client: httpx.AsyncClient, widget_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []
    read_bytes = Path.read_bytes

    def counting(self: Path) -> bytes:
        reads.append(self.name)
        return read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting)

    first = await widget_client.get("/widget/session.js")
    again = await widget_client.get("/widget/session.js")
    assert first.headers["etag"] == again.headers["etag"] and reads == ["session.js"]

    (widget_dir / "session.js").write_text("export const x = 22;\n")  # another size and time
    changed = await widget_client.get("/widget/session.js")
    assert changed.text == "export const x = 22;\n"
    assert changed.headers["etag"] != first.headers["etag"]
    assert reads == ["session.js", "session.js"]
