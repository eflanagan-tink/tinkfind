"""The ``<ai-search>`` widget's ES modules, served read-only at ``/widget/`` so a plugin-less site
can load it from the core (``<script type="module" src="https://core/widget/ai-search.js">``).

* **What is served:** the ``*.js`` files directly in ``WIDGET_DIR`` (the repo's ``widget/``),
  nothing else: not ``test/``, ``demo/``, the README or ``package.json``. The name is one path
  segment of ``[A-Za-z0-9._-]`` ending in ``.js`` and starting with an alphanumeric, so there is no
  traversal (``..``, separators, dotfiles) and no listing; the file is also resolved and must sit
  directly in the resolved directory, which stops a symlink pointing out of it.
* **Caching:** the modules import each other by relative path, so a fingerprinted name is not
  possible. ``/widget/<file>`` is revalidated (``max-age=300`` plus an ``ETag``, 304 on a match).
  Under ``/widget/<version>/<file>``, where ``<version>`` is the version in the widget's
  ``package.json``, every relative import stays under the same prefix, so that tree is
  ``immutable`` for a year. Ship a new widget by bumping the version and pointing embeds at the new
  prefix.
* **CORS:** a browser needs it to load a module from another origin. The ``Origin`` is echoed when
  its host is a registered domain of any enabled site (the same rule as for the public key, over all
  sites because no key is presented for a script). Otherwise no CORS headers are sent. No cookies,
  no credentialed mode. The files are public code, so this is a courtesy to the sites, not a secret.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, Request, Response
from sqlalchemy.orm import Session, sessionmaker

from aisearch.db import session_scope
from aisearch.errors import NotFoundError
from aisearch.tenants.domains import host_allowed, origin_host
from aisearch.tenants.service import TenantService

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.js$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")
REVALIDATE = "public, max-age=300, must-revalidate"
IMMUTABLE = "public, max-age=31536000, immutable"
ORIGINS_TTL_SECONDS = 60.0


class WidgetAssets:
    """The widget directory and the answer to "may this Origin load it?"."""

    def __init__(
        self,
        root: Path,
        session_factory: sessionmaker[Session],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = root.resolve()
        self.version = self._read_version()
        self._session_factory = session_factory
        self._clock = clock
        self._domains: list[str] = []
        self._loaded_at: float | None = None

    def _read_version(self) -> str | None:
        try:
            value = json.loads((self.root / "package.json").read_text(encoding="utf-8"))["version"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return value if isinstance(value, str) and _VERSION.match(value) else None

    def locate(self, name: str) -> Path | None:
        """The file for ``name``, or None. The name is checked before the filesystem is touched."""
        if not _NAME.match(name):
            return None
        try:
            path = (self.root / name).resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if path.parent != self.root or not path.is_file():
            return None
        return path

    def _load_domains(self) -> list[str]:
        with session_scope(self._session_factory) as session:
            return [
                domain
                for tenant in TenantService(session).list_tenants()
                if tenant.enabled
                for domain in tenant.allowed_domains
            ]

    async def origin_allowed(self, origin: str | None) -> bool:
        host = origin_host(origin)
        if host is None:
            return False
        now = self._clock()
        if self._loaded_at is None or now - self._loaded_at > ORIGINS_TTL_SECONDS:
            self._domains = await asyncio.to_thread(self._load_domains)
            self._loaded_at = now
        return host_allowed(host, self._domains)


router = APIRouter(include_in_schema=False)


async def _serve(request: Request, name: str, version: str | None) -> Response:
    assets: WidgetAssets = request.app.state.widget
    if version is not None and version != assets.version:
        raise NotFoundError()
    path = assets.locate(name)
    if path is None:
        raise NotFoundError()
    body = await asyncio.to_thread(path.read_bytes)
    etag = f'"{hashlib.sha256(body).hexdigest()[:20]}"'
    headers = {
        "Cache-Control": IMMUTABLE if version else REVALIDATE,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "Vary": "Origin",
    }
    origin = request.headers.get("origin")
    if origin and await assets.origin_allowed(origin):
        headers["Access-Control-Allow-Origin"] = origin
    sent = {
        t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")
    }
    if etag in sent:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="text/javascript", headers=headers)


@router.api_route("/widget/{version}/{name}", methods=["GET", "HEAD"])
async def widget_versioned(version: str, name: str, request: Request) -> Response:
    return await _serve(request, name, version)


@router.api_route("/widget/{name}", methods=["GET", "HEAD"])
async def widget_file(name: str, request: Request) -> Response:
    return await _serve(request, name, None)
