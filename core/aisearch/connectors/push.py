"""Send crawled documents to the core (``docs/api/openapi.yaml``) and run the generation flow.

A full crawl uses one ``generation`` id: every batch goes to ``POST /v1/documents:bulk`` with it,
then ``POST /v1/reindex/{generation}:complete`` deletes what the crawl did not see. An incremental
crawl (``since``) sends batches only and never completes: it saw a subset, so "not seen" means
nothing. Each incremental run still sends a ``generation`` (the contract requires one); it is
never completed, which is harmless.

A full crawl is **not** completed when its result may be incomplete (a sitemap that could not be
read, the page cap hit, too many pages failing with server or network errors): completing would
delete good documents the crawl simply failed to reach.

The secret key is sent as ``Authorization: Bearer`` and appears nowhere else: not in logs, not in
error messages, not in ``repr``.
"""

from __future__ import annotations

import asyncio
import json
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from aisearch.connectors.sitemap import SitemapConnector
from aisearch.logconfig import get_logger
from aisearch.models import SiteRef

log = get_logger(__name__)

MAX_BATCH_DOCUMENTS = 500  # openapi.yaml: BulkRequest.documents maxItems
MAX_BATCH_BYTES = 8 * 1024 * 1024  # the core refuses bodies over 16 MiB; stay well under
_RETRY_STATUSES = frozenset({429}) | frozenset(range(500, 600))
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


class CoreError(Exception):
    """The core refused a call, or could not be reached after retries."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def new_generation(*, incremental: bool = False, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return f"inc-{stamp}" if incremental else stamp


def check_core_url(url: str, *, allow_insecure: bool = False) -> str:
    """The core URL without a trailing slash. The key travels in clear over plain http, so that
    is refused except to this machine (TLS ends at NetScaler in the real environments)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Not a valid core URL: {url!r}")
    if parts.scheme == "http" and parts.hostname not in _LOOPBACK and not allow_insecure:
        raise ValueError("Refusing to send the site key over plain http to a remote host.")
    return url.rstrip("/")


class CoreClient:
    def __init__(
        self,
        base_url: str,
        secret_key: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 60.0,
        max_retries: int = 5,
        backoff_seconds: float = 2.0,
        max_backoff_seconds: float = 60.0,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)
        self._headers = {"Authorization": f"Bearer {secret_key}", "Accept": "application/json"}
        self._max_retries = max_retries
        self._backoff = backoff_seconds
        self._max_backoff = max_backoff_seconds

    def __repr__(self) -> str:
        return f"CoreClient({self._base!r})"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def bulk(self, generation: str, documents: list[dict[str, Any]]) -> dict[str, Any]:
        """One batch. Returns the ``BulkResult`` (``accepted``, ``rejected``)."""
        return await self._post(
            "/v1/documents:bulk", {"generation": generation, "documents": documents}
        )

    async def complete(self, generation: str) -> int:
        """End the generation; returns how many stale documents the core deleted."""
        result = await self._post(f"/v1/reindex/{generation}:complete", None)
        return int(result.get("deleted", 0))

    async def _post(self, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        for attempt in range(self._max_retries + 1):
            wait = self._backoff * (2**attempt)
            try:
                response = await self._client.post(
                    f"{self._base}{path}", json=body, headers=self._headers
                )
            except httpx.HTTPError as exc:
                if attempt >= self._max_retries:
                    raise CoreError(f"Core unreachable ({type(exc).__name__}).") from exc
            else:
                if response.status_code < 300:
                    return response.json()
                if response.status_code not in _RETRY_STATUSES or attempt >= self._max_retries:
                    raise CoreError(_problem(response), status=response.status_code)
                retry_after = response.headers.get("retry-after", "")
                if retry_after.isdigit():
                    wait = max(wait, float(retry_after))
            wait = min(wait, self._max_backoff)
            await asyncio.sleep(wait + random.uniform(0, wait * 0.1))  # noqa: S311 - jitter
        raise AssertionError("unreachable")  # pragma: no cover


def _problem(response: httpx.Response) -> str:
    """'409 Conflict: <detail>' from a problem+json body, without echoing anything else."""
    detail = ""
    try:
        data = response.json()
        detail = f"{data.get('title', '')}: {data.get('detail', '')}".strip(": ")
    except (ValueError, AttributeError):
        pass
    return f"Core answered {response.status_code}" + (f" ({detail})" if detail else "") + "."


@dataclass(slots=True)
class CrawlSummary:
    generation: str
    documents: int = 0
    accepted: int = 0
    rejected: int = 0
    batches: int = 0
    completed: bool = False
    deleted: int | None = None
    not_completed: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)


async def run_crawl(
    connector: SitemapConnector,
    site: SiteRef,
    *,
    core: CoreClient | None,
    generation: str,
    since: datetime | None = None,
    batch_size: int = 200,
    dry_run_path: Path | None = None,
    max_error_ratio: float = 0.05,
) -> CrawlSummary:
    """Crawl and push. With ``dry_run_path`` the documents go to that JSONL file instead and
    ``core`` is unused. Raises :class:`CoreError` if the core refuses a batch."""
    if dry_run_path is None and core is None:
        raise ValueError("A core client is needed unless this is a dry run.")
    batch_size = max(1, min(batch_size, MAX_BATCH_DOCUMENTS))
    summary = CrawlSummary(generation=generation)
    batch: list[dict[str, Any]] = []
    batch_bytes = 0
    sink = dry_run_path.open("w", encoding="utf-8") if dry_run_path else None

    async def flush() -> None:
        nonlocal batch, batch_bytes
        if not batch:
            return
        assert core is not None
        result = await core.bulk(generation, batch)
        summary.batches += 1
        summary.accepted += int(result.get("accepted", 0))
        rejected = result.get("rejected") or []
        summary.rejected += len(rejected)
        for item in rejected:
            problem = item.get("problem") or {}
            log.warning(
                "document_rejected",
                document_id=item.get("id"),
                problem=problem.get("title") or problem.get("type"),
            )
        batch, batch_bytes = [], 0

    try:
        async for document in connector.iter_documents(site, since=since):
            data = document.model_dump(mode="json", exclude_none=True)
            summary.documents += 1
            if sink is not None:
                sink.write(json.dumps(data, ensure_ascii=False) + "\n")
                continue
            size = len(json.dumps(data))
            if batch and batch_bytes + size > MAX_BATCH_BYTES:
                await flush()
            batch.append(data)
            batch_bytes += size
            if len(batch) >= batch_size:
                await flush()
        await flush()
    finally:
        if sink is not None:
            sink.close()

    report = connector.report
    summary.counts = dict(sorted(report.counts.items()))
    if sink is not None:
        summary.not_completed.append("dry run")
    elif since is not None:
        summary.not_completed.append("incremental run")
    else:
        summary.not_completed.extend(_completion_blockers(connector, summary, max_error_ratio))
        if not summary.not_completed:
            assert core is not None
            summary.deleted = await core.complete(generation)
            summary.completed = True
    return summary


def _completion_blockers(
    connector: SitemapConnector, summary: CrawlSummary, max_error_ratio: float
) -> list[str]:
    report = connector.report
    reasons = list(report.incomplete)
    failures = report.transient_failures + report.counts["errors"]
    if report.attempted and failures / report.attempted > max_error_ratio:
        reasons.append(f"{failures} of {report.attempted} pages failed to load")
    if summary.documents == 0:
        reasons.append("no documents were found")
    return reasons
