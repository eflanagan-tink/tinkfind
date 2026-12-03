"""Shared fixtures. Tests go through the real ASGI app with ``httpx.AsyncClient`` and an in-memory
SQLite tenant store. The only fake is the index backend: Elasticsearch is not needed to test
authentication, limits and error shapes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field

import httpx
import pytest
from fastapi import FastAPI

from aisearch import registry
from aisearch.app import create_app
from aisearch.config import Settings
from aisearch.db import session_scope
from aisearch.interfaces import IndexBackend, IndexSpec
from aisearch.models import (
    Chunk,
    DependencyStatus,
    GenerationState,
    Passage,
    RetrievalQuery,
    SiteRef,
    UpsertResult,
)
from aisearch.services import Services
from aisearch.tenants.service import TenantService

SEARCH_BODY = {"query": "changer mon billet", "locale": "fr"}
DOCUMENT = {
    "id": "123:fr",
    "url": "https://www.example.com/fr/billets/changer",
    "title": "Changer un billet",
    "body": "Vous pouvez changer votre billet.",
    "locale": "fr",
    "type": "page",
    "access": "public",
    "updated_at": "2026-11-20T15:04:05Z",
}


class FakeIndex(IndexBackend):
    """Health only; flip ``up`` to simulate an outage."""

    name = "fake"

    def __init__(self) -> None:
        self.up = True

    async def health(self) -> DependencyStatus:
        return (
            DependencyStatus(status="up", latency_ms=1)
            if self.up
            else DependencyStatus(status="down")
        )

    async def ensure_index(self, site: SiteRef, spec: IndexSpec) -> None:
        raise NotImplementedError

    async def upsert_document(
        self,
        site: SiteRef,
        document_id: str,
        chunks: Sequence[Chunk],
        *,
        generation: str | None = None,
    ) -> UpsertResult:
        raise NotImplementedError

    async def delete_document(self, site: SiteRef, document_id: str) -> bool:
        raise NotImplementedError

    async def delete_documents(
        self, site: SiteRef, *, doc_type: str | None = None, locale: str | None = None
    ) -> int:
        raise NotImplementedError

    async def mark_generation(self, site: SiteRef, generation: str) -> GenerationState:
        raise NotImplementedError

    async def purge_stale(self, site: SiteRef, generation: str) -> int:
        raise NotImplementedError

    async def bm25_search(self, site: SiteRef, query: RetrievalQuery) -> list[Passage]:
        raise NotImplementedError

    async def knn_search(
        self, site: SiteRef, vector: Sequence[float], query: RetrievalQuery
    ) -> list[Passage]:
        raise NotImplementedError


@dataclass
class TenantKeys:
    tenant_id: str
    slug: str
    secret: str
    public: str
    domains: list[str] = field(default_factory=list)


@pytest.fixture(autouse=True)
def _register_fake_index() -> None:
    registry.register("index_backend", "fake", lambda _settings: FakeIndex())


@pytest.fixture
def make_settings() -> Callable[..., Settings]:
    def factory(**overrides: object) -> Settings:
        values: dict[str, object] = {
            "app_env": "local",
            "database_url": "sqlite://",
            "index_backend": "fake",
            "log_level": "WARNING",
            "rate_limit_salt": "test-salt",
        }
        values.update(overrides)
        return Settings(_env_file=None, **values)  # type: ignore[arg-type]

    return factory


@pytest.fixture
def settings(make_settings: Callable[..., Settings]) -> Settings:
    return make_settings()


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


def services_of(app: FastAPI) -> Services:
    return app.state.services  # type: ignore[no-any-return]


@pytest.fixture
def make_client() -> Callable[..., httpx.AsyncClient]:
    """A client whose requests arrive from the given socket address."""
    created: list[httpx.AsyncClient] = []

    def factory(app: FastAPI, address: str = "203.0.113.50") -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(address, 4321)),
            base_url="http://test",
        )
        created.append(client)
        return client

    yield factory  # type: ignore[misc]


@pytest.fixture
async def client(
    app: FastAPI, make_client: Callable[..., httpx.AsyncClient]
) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(app) as c:
        yield c


@pytest.fixture
def tenant(app: FastAPI) -> TenantKeys:
    """A site with a secret key, a public key and one registered domain."""
    with session_scope(services_of(app).session_factory) as session:
        service = TenantService(session)
        created = service.create_tenant(
            "Demo site", slug="demo", allowed_domains=["www.example.com", "*.demo.test"]
        )
        secret = service.issue_key(created.id, "secret")
        public = service.issue_key(created.id, "public")
        return TenantKeys(
            created.id,
            created.slug,
            secret.plaintext,
            public.plaintext,
            list(created.allowed_domains),
        )


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def public_headers(key: str, origin: str | None = "https://www.example.com") -> dict[str, str]:
    headers = {"X-Search-Key": key}
    if origin:
        headers["Origin"] = origin
    return headers
