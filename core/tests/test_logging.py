"""Logs are JSON with a request id, and never carry keys or query text."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from aisearch.logconfig import configure_logging, get_logger
from tests.conftest import TenantKeys, bearer


@pytest.fixture
def log_lines() -> Iterator[Callable[[], list[dict[str, Any]]]]:
    stream = io.StringIO()
    configure_logging("INFO", stream)

    def read() -> list[dict[str, Any]]:
        return [json.loads(line) for line in stream.getvalue().splitlines() if line.startswith("{")]

    yield read
    logging.getLogger().handlers = []


async def test_request_log_has_the_standard_fields_and_leaks_nothing(
    client: httpx.AsyncClient,
    tenant: TenantKeys,
    log_lines: Callable[[], list[dict[str, Any]]],
) -> None:
    secret_query = "jane.doe@example.com booking 4521"
    response = await client.post(
        "/v1/search?q=also-private",
        json={"query": secret_query, "locale": "fr"},
        headers=bearer(tenant.secret)
        | {"X-End-User-IP": "198.51.100.77", "X-Request-Id": "rid-42"},
    )
    assert response.status_code == 200
    raw = json.dumps(log_lines())

    lines = [line for line in json.loads(raw) if line["message"] == "request"]
    assert len(lines) == 1
    line = lines[0]
    assert line["request_id"] == "rid-42"
    assert line["service_name"] == "aisearch-core"
    assert line["level"] == "info"
    assert line["status"] == 200
    assert line["tenant_id"] == tenant.tenant_id
    assert {"timestamp", "method", "path", "duration_ms"} <= set(line)

    for private in (
        tenant.secret,
        tenant.secret.split(".")[1],
        secret_query,
        "also-private",
        "198.51.100.77",
    ):
        assert private not in raw


def test_sensitive_fields_are_redacted_at_every_level(
    log_lines: Callable[[], list[dict[str, Any]]],
) -> None:
    log = get_logger("test")
    log.info("x", query="hello jane", api_key="aisk_x", authorization="Bearer y", tenant_id="ten_1")
    log.debug("y", query="debug text")
    (line,) = [line for line in log_lines() if line["message"] == "x"]
    assert line["query"] == line["api_key"] == line["authorization"] == "[redacted]"
    assert line["tenant_id"] == "ten_1"
