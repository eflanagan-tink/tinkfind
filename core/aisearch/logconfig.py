"""Structured JSON logging with a request id.

Every line is one JSON object with ``timestamp``, ``level``, ``message``, ``request_id`` (when
inside a request) and ``service_name``. Standard-library loggers (uvicorn, httpx) are routed
through the same formatter.

Privacy: values of sensitive keys (API keys, passwords, query text) are replaced by
``[redacted]`` at every level, so a stray ``log.info("x", query=text)`` cannot leak them. Log
ids and counts instead (``docs/governance.md`` section 6).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import MutableMapping
from typing import Any, TextIO

import structlog

from aisearch import SERVICE_NAME

REDACTED = "[redacted]"
_SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "x_search_key",
        "x-search-key",
        "api_key",
        "key",
        "secret",
        "secret_key",
        "public_key",
        "password",
        "token",
        "query",
        "q",
        "end_user_ip",
        "x-end-user-ip",
        "ip",
        "client_ip",
    }
)


def _add_service_name(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    event_dict["service_name"] = SERVICE_NAME
    return event_dict


def _rename_event_to_message(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    event_dict["message"] = event_dict.pop("event", "")
    return event_dict


def _redact(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    for key in event_dict:
        if key.lower() in _SENSITIVE_KEYS:
            event_dict[key] = REDACTED
    return event_dict


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> None:
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
        _add_service_name,
        _redact,
    ]
    structlog.configure(
        processors=[
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            _rename_event_to_message,
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())
    # uvicorn installs its own handlers: route them through ours. Our request middleware
    # writes the access log (without query strings), so silence uvicorn's.
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines carry full URLs


def get_logger(name: str = "aisearch") -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
