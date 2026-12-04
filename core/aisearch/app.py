"""FastAPI app factory.

Run with ``uvicorn aisearch.app:create_app --factory``. The factory refuses to build the app
(raising :class:`~aisearch.errors.ConfigError`) when the configuration is unsafe, so the process
exits instead of serving.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from aisearch import SERVICE_NAME, __version__
from aisearch.api import admin, demo, platform, widget
from aisearch.api.middleware import (
    BodyLimitMiddleware,
    CorsMiddleware,
    RequestContextMiddleware,
)
from aisearch.api.origins import OriginPolicy
from aisearch.api.problems import register_problem_handlers
from aisearch.api.v1 import router as v1_router
from aisearch.api.v1.documents import LARGE_BODY_ROUTES
from aisearch.config import Settings, check_startup
from aisearch.db import create_tables
from aisearch.logconfig import configure_logging, get_logger
from aisearch.services import Services, build_services

# core/aisearch/app.py -> the repository's widget/ (a checkout; WIDGET_DIR overrides it).
DEFAULT_WIDGET_DIR = Path(__file__).resolve().parents[2] / "widget"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    check_startup(settings)
    configure_logging(settings.log_level)
    log = get_logger(__name__)

    services = build_services(settings)
    if settings.is_local:
        create_tables(services.engine)  # elsewhere: `python -m aisearch.cli init-db`

    # Build the embedder now: a missing `ml` extra or a bad model setting stops the start.
    embedder = services.embedder

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.embedder_preload:
            await embedder.warmup()  # raises (and the app does not start) if the model is unusable
        log.info(
            "startup",
            app_env=settings.app_env,
            version=__version__,
            index_backend=services.index.name,
            llm_provider=services.llm.name,
            llm_model=services.llm.model,
            embedder=embedder.name,
            embedding_model_version=embedder.model_version,
            rate_limiter=services.limiter.name,
        )
        yield
        await services.aclose()
        log.info("shutdown")

    docs = settings.is_local  # interactive docs only on a developer machine
    app = FastAPI(
        title="Tink AI Search core API",
        version=__version__,
        description=f"{SERVICE_NAME}. The contract of record is docs/api/openapi.yaml.",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.services = services
    app.state.settings = settings
    origins = OriginPolicy(services.session_factory)

    register_problem_handlers(app)
    app.include_router(v1_router)
    app.include_router(platform.router)
    app.include_router(admin.router)
    widget_dir = settings.widget_dir or DEFAULT_WIDGET_DIR
    if widget_dir.is_dir():
        app.state.widget = widget.WidgetAssets(widget_dir, origins)
        app.include_router(widget.router)
    else:
        log.warning("widget_dir_missing", widget_dir=str(widget_dir))
    if settings.is_local:  # the plugin-less demo page exists on a developer machine only
        app.include_router(demo.router)

    # The last one added is the outermost.
    app.add_middleware(
        BodyLimitMiddleware,
        max_bytes=settings.max_body_bytes,
        small_max_bytes=settings.max_small_body_bytes,
        large_routes=LARGE_BODY_ROUTES,
    )
    app.add_middleware(CorsMiddleware, origins=origins)
    app.add_middleware(RequestContextMiddleware, metrics=services.metrics)
    return app


__all__ = ["Services", "create_app"]
