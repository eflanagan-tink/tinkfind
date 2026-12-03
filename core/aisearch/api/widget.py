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
from pathlib import Path

from fastapi import APIRouter, Request, Response

from aisearch.api.origins import OriginPolicy
from aisearch.errors import NotFoundError

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.js$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")
REVALIDATE = "public, max-age=300, must-revalidate"
IMMUTABLE = "public, max-age=31536000, immutable"


class WidgetAssets:
    """The widget directory and the origin policy that says who may load it."""

    def __init__(self, root: Path, origins: OriginPolicy) -> None:
        self.root = root.resolve()
        self.version = self._read_version()
        self.origins = origins
        self._files: dict[
            Path, tuple[tuple[int, int], bytes, str]
        ] = {}  # path -> stamp, body, etag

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

    def _content(self, path: Path) -> tuple[bytes, str]:
        """The body and ETag of ``path``, read and hashed again only when the file changed (its
        modification time or size). Blocking: call it in a thread."""
        info = path.stat()
        stamp = (info.st_mtime_ns, info.st_size)
        cached = self._files.get(path)
        if cached is None or cached[0] != stamp:
            body = path.read_bytes()
            cached = (stamp, body, f'"{hashlib.sha256(body).hexdigest()[:20]}"')
            self._files[path] = cached
        return cached[1], cached[2]

    async def content(self, path: Path) -> tuple[bytes, str]:
        return await asyncio.to_thread(self._content, path)


router = APIRouter(include_in_schema=False)


async def _serve(request: Request, name: str, version: str | None) -> Response:
    assets: WidgetAssets = request.app.state.widget
    if version is not None and version != assets.version:
        raise NotFoundError()
    path = assets.locate(name)
    if path is None:
        raise NotFoundError()
    body, etag = await assets.content(path)
    headers = {
        "Cache-Control": IMMUTABLE if version else REVALIDATE,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "Vary": "Origin",
    }
    origin = request.headers.get("origin")
    if origin and await assets.origins.allows(origin):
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
