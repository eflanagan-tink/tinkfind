"""The ``/v1`` router: the eight endpoints of ``docs/api/openapi.yaml``."""

from fastapi import APIRouter

from aisearch.api.v1 import answer, documents, health, search

router = APIRouter(prefix="/v1")
router.include_router(documents.router)
router.include_router(search.router)
router.include_router(answer.router)
router.include_router(health.router)
