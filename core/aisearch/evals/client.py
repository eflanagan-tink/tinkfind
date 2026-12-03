"""HTTP client for the core: ``/v1/search``, the ``/v1/answer`` SSE stream, ``/metrics`` and
``/v1/health``. Timings are taken here, at the client, so the measurement point is "the harness's
HTTP client" (README: p95 latency states its measurement point). Nothing here logs a key or a
query."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from prometheus_client.parser import text_string_to_metric_families

from aisearch.evals.metrics import DocRef

COST_METRIC = "aisearch_llm_cost_usd_total"
# An answer stream shows model output with the first of these events.
FIRST_TOKEN_EVENTS = frozenset({"group", "summary.delta"})


@dataclass
class SearchOutcome:
    ok: bool
    latency_s: float
    hits: list[DocRef] = field(default_factory=list)
    error: str | None = None


@dataclass
class AnswerOutcome:
    ok: bool
    total_s: float
    hits: list[DocRef] = field(default_factory=list)
    citations: list[DocRef] = field(default_factory=list)
    groups: int = 0
    summary_deltas: int = 0
    degraded: bool = False
    reason: str | None = None
    first_token_s: float | None = None
    error: str | None = None


def _doc(raw: dict[str, Any]) -> DocRef:
    return DocRef(id=str(raw["id"]), url=str(raw["url"]))


def _problem(response: httpx.Response) -> str:
    """A one-line description of an error response: status and Problem ``type`` only."""
    try:
        kind = response.json().get("type", "")
    except (ValueError, AttributeError):
        kind = ""
    return f"HTTP {response.status_code} {kind}".strip()


class CoreClient:
    """Calls one core with one site key. ``http`` is an ``httpx.AsyncClient`` with the core's base
    URL (tests pass an ASGI transport). A 429 is retried after ``Retry-After`` (capped by
    ``max_retry_wait``), up to ``max_retries`` times; only the successful attempt is timed."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        site_key: str,
        *,
        end_user_ip: Callable[[int], str] | None = None,
        max_retries: int = 3,
        max_retry_wait: float = 65.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._key = site_key
        self._end_user_ip = end_user_ip
        self._max_retries = max_retries
        self._max_retry_wait = max_retry_wait
        self._sleep = sleep

    def _headers(self, index: int) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._key}"}
        if self._end_user_ip is not None:
            headers["X-End-User-IP"] = self._end_user_ip(index)
        return headers

    async def _backoff(self, response: httpx.Response, attempt: int) -> bool:
        """Sleep for a 429 and say whether to try again."""
        if response.status_code != 429 or attempt >= self._max_retries:
            return False
        try:
            wait = float(response.headers.get("Retry-After", "1"))
        except ValueError:
            wait = 1.0
        await self._sleep(min(max(wait, 0.0), self._max_retry_wait))
        return True

    async def search(self, query: str, locale: str, index: int, limit: int = 10) -> SearchOutcome:
        body = {"query": query, "locale": locale, "limit": limit}
        attempt = 0
        while True:
            started = time.perf_counter()
            try:
                response = await self._http.post(
                    "/v1/search", json=body, headers=self._headers(index)
                )
            except httpx.HTTPError as exc:
                return SearchOutcome(False, time.perf_counter() - started, error=type(exc).__name__)
            elapsed = time.perf_counter() - started
            if await self._backoff(response, attempt):
                attempt += 1
                continue
            if response.status_code != 200:
                return SearchOutcome(False, elapsed, error=_problem(response))
            try:
                hits = [_doc(hit) for hit in response.json()["hits"]]
            except (ValueError, KeyError, TypeError):
                return SearchOutcome(False, elapsed, error="malformed search response")
            return SearchOutcome(True, elapsed, hits)

    async def answer(self, query: str, locale: str, index: int, limit: int = 10) -> AnswerOutcome:
        body = {"query": query, "locale": locale, "limit": limit}
        attempt = 0
        while True:
            started = time.perf_counter()
            try:
                async with self._http.stream(
                    "POST", "/v1/answer", json=body, headers=self._headers(index)
                ) as response:
                    if response.status_code == 200:
                        return await _read_stream(response, started)
                    await response.aread()
                    elapsed = time.perf_counter() - started
                    if await self._backoff(response, attempt):
                        attempt += 1
                        continue
                    return AnswerOutcome(False, elapsed, error=_problem(response))
            except httpx.HTTPError as exc:
                return AnswerOutcome(False, time.perf_counter() - started, error=type(exc).__name__)

    async def cost_total(self) -> float | None:
        """Sum of the core's ``aisearch_llm_cost_usd_total`` counter, or None when ``/metrics``
        cannot be read. The counter has no series until the first costed answer, which reads 0."""
        try:
            response = await self._http.get("/metrics")
            if response.status_code != 200:
                return None
            total = 0.0
            for family in text_string_to_metric_families(response.text):
                total += sum(s.value for s in family.samples if s.name == COST_METRIC)
            return total
        except (httpx.HTTPError, ValueError):
            return None

    async def health(self) -> dict[str, Any] | None:
        """Overall and LLM status from ``/v1/health`` (recorded in the report), or None."""
        try:
            response = await self._http.get("/v1/health")
            data = response.json()
            return {
                "status": data["status"],
                "version": data.get("version"),
                "llm": data["dependencies"]["llm"]["status"],
                "index": data["dependencies"]["index"]["status"],
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None


async def _read_stream(response: httpx.Response, started: float) -> AnswerOutcome:
    """Parse an SSE stream (``event:`` and ``data:`` lines, blank line ends an event, ``:`` lines
    are keepalives) and time its first model event and its end."""
    outcome = AnswerOutcome(True, 0.0)
    event = ""
    data: list[str] = []
    finished = False

    def dispatch(name: str, payload: str) -> None:
        nonlocal finished
        try:
            body = json.loads(payload) if payload else {}
        except ValueError:
            outcome.ok, outcome.error = False, f"malformed {name} event"
            return
        if name == "results":
            outcome.hits = [_doc(hit) for hit in body.get("hits", [])]
        elif name == "group":
            outcome.groups += 1
        elif name == "summary.delta":
            outcome.summary_deltas += 1
        elif name == "citation":
            outcome.citations.append(_doc(body))
        elif name == "done":
            outcome.degraded = bool(body.get("degraded"))
            outcome.reason = body.get("reason")
            finished = True
        elif name == "error":
            outcome.ok, outcome.error = False, f"error event {body.get('type', '')}".strip()
            finished = True
        if name in FIRST_TOKEN_EVENTS and outcome.first_token_s is None:
            outcome.first_token_s = time.perf_counter() - started

    try:
        async for line in response.aiter_lines():
            if line == "":
                if event:
                    dispatch(event, "\n".join(data))
                event, data = "", []
            elif line.startswith(":"):
                continue
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        if event:  # a stream that ends without the final blank line
            dispatch(event, "\n".join(data))
    except httpx.HTTPError as exc:
        outcome.ok, outcome.error = False, type(exc).__name__
    outcome.total_s = time.perf_counter() - started
    if outcome.ok and not finished:
        outcome.ok, outcome.error = False, "stream ended without done"
    return outcome
