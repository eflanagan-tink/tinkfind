"""Server-Sent Events framing for ``POST /v1/answer`` (``docs/api/openapi.yaml``).

Each event is an ``event:`` line and a single-line JSON ``data:`` line. Send
:data:`SSE_HEADERS` with the response, and :data:`KEEPALIVE` every 15 seconds on an idle stream.
"""

from __future__ import annotations

from pydantic import BaseModel

SSE_MEDIA_TYPE = "text/event-stream"
SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}
KEEPALIVE = ": keepalive\n\n"


def format_event(name: str, payload: BaseModel) -> str:
    """One SSE event for ``payload``. ``name`` is the event type: ``results``, ``group``,
    ``summary.delta``, ``citation``, ``done`` or ``error`` (``payload`` a ``Problem``)."""
    data = payload.model_dump_json(exclude_none=name == "error")
    return f"event: {name}\ndata: {data}\n\n"


def format_model(event: BaseModel) -> str:
    """Frame one of the answer event models, using its own ``sse_event`` name."""
    name = getattr(type(event), "sse_event", None)
    if not name:
        raise ValueError(f"{type(event).__name__} is internal and is never sent to clients.")
    return format_event(name, event)
