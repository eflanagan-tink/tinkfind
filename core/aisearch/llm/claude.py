"""Claude as the interim LLM provider (ADR-0004), through the official ``anthropic`` SDK.

Credentials are never configuration: the SDK resolves them itself (``ANTHROPIC_API_KEY``, or an
``ant auth login`` profile), and nothing here reads, stores or logs them. ``health`` therefore only
reports whether the SDK found some, and spends nothing.

One streaming Messages call per answer (``messages.stream``), Opus 5.5 by default:

* thinking cannot be switched off on Opus 5.5, so latency is controlled with
  ``output_config.effort`` (``low``); thinking tokens count as output, hence ``max_tokens`` 4096
  while the prompt keeps the visible summary to about 150 words;
* the server-side refusal fallback is on (``fallbacks="default"``, beta
  ``server-side-fallback-2026-07-01``), and a final ``stop_reason == "refusal"`` is an
  ``output_rejected`` answer, never a read of empty content;
* the system prompt is constant and marked cacheable; the query and passages go in the user
  message, escaped and delimited (see :mod:`aisearch.llm.prompt`).

The text the model streams follows the line protocol of :mod:`aisearch.llm.protocol`, which this
class maps to the provider events while it arrives.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import anthropic

from aisearch.config import Settings
from aisearch.interfaces import (
    LLMError,
    LLMOutputRejectedError,
    LLMProvider,
    LLMTimeoutError,
    LLMUnavailableError,
)
from aisearch.llm.prompt import PROMPT_VERSION, SYSTEM_PROMPT, render_user_message
from aisearch.llm.protocol import AnswerStreamParser
from aisearch.logconfig import get_logger
from aisearch.models import AnswerEvent, AnswerInput, AnswerUsageEvent, DependencyStatus

log = get_logger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeProvider(LLMProvider):
    name = "claude"
    prompt_version = PROMPT_VERSION

    def __init__(self, settings: Settings, client: anthropic.AsyncAnthropic | None = None) -> None:
        self.model = settings.llm_model
        self._effort = settings.llm_effort
        self._max_output_tokens = settings.llm_max_output_tokens
        self._max_input_tokens = settings.llm_max_input_tokens
        self._max_passages = settings.llm_max_passages
        # Construction does no I/O. The SDK's own retries stay at one: the core's first-token
        # and total timeouts (governance section 5) are what bound the wait.
        self._client = client or anthropic.AsyncAnthropic(
            max_retries=1, timeout=settings.llm_total_timeout_seconds + 5
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> ClaudeProvider:
        return cls(settings)

    def _configured(self) -> bool:
        client = self._client
        return any(
            getattr(client, attribute, None) is not None
            for attribute in ("api_key", "auth_token", "credentials")
        )

    def available(self) -> bool:
        return self._configured()

    async def health(self) -> DependencyStatus:
        """Configured or not. No call: a probe that spends tokens on every ``/v1/health`` is
        not acceptable, and a metadata call would still need the network."""
        return DependencyStatus(status="up" if self._configured() else "down", latency_ms=0)

    async def aclose(self) -> None:
        await self._client.close()

    async def stream_answer(self, request: AnswerInput) -> AsyncIterator[AnswerEvent]:
        if not self._configured():
            raise LLMUnavailableError("No Anthropic credentials are configured.")
        rendered = render_user_message(
            request.query,
            request.locale,
            request.passages,
            max_passages=self._max_passages,
            max_input_tokens=self._max_input_tokens,
        )
        parser = AnswerStreamParser(rendered.passages)
        model = request.model or self.model
        started = time.perf_counter()
        try:
            async with self._client.beta.messages.stream(
                model=model,
                max_tokens=self._max_output_tokens,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                output_config={"effort": self._effort},
                system=[
                    {
                        "type": "text",
                        "text": SYSTEM_PROMPT,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                messages=[{"role": "user", "content": rendered.user_message}],
            ) as stream:
                async for text in stream.text_stream:
                    for event in parser.feed(text):
                        yield event
                final = await stream.get_final_message()

            usage = _usage(final)
            stop_reason = getattr(final, "stop_reason", None)
            log.info(
                "llm_call",
                model=model,
                prompt_version=PROMPT_VERSION,
                stop_reason=stop_reason,
                tokens_in=usage.tokens_in,
                tokens_out=usage.tokens_out,
                cache_read_tokens=usage.cache_read_tokens,
                duration_ms=round((time.perf_counter() - started) * 1000),
                anthropic_request_id=getattr(final, "_request_id", None),
            )
            if stop_reason == "refusal":
                category = getattr(getattr(final, "stop_details", None), "category", None)
                log.warning("llm_refusal", model=model, category=category)
                yield usage
                raise LLMOutputRejectedError("The model declined the request.")
            if stop_reason == "max_tokens":
                yield usage
                raise LLMOutputRejectedError("The answer was cut off at the output cap.")
            try:
                tail = parser.finish()
            except LLMOutputRejectedError:
                yield usage
                raise
            for event in tail:
                yield event
            yield usage
        except LLMError:
            raise
        except anthropic.APITimeoutError as exc:
            _log_failure(exc)
            raise LLMTimeoutError("The Anthropic request timed out.") from exc
        except anthropic.AnthropicError as exc:
            # Connection errors, 4xx and 5xx (authentication, rate limit, overload, unknown
            # model, spend limits) all mean the same to the visitor: no summary, plain results.
            _log_failure(exc)
            raise LLMUnavailableError("The Anthropic request failed.") from exc


def _usage(message: Any) -> AnswerUsageEvent:
    usage = getattr(message, "usage", None)
    fresh = getattr(usage, "input_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return AnswerUsageEvent(
        tokens_in=fresh + cache_read + cache_write,
        tokens_out=getattr(usage, "output_tokens", 0) or 0,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def _log_failure(exc: Exception) -> None:
    # Type, HTTP status and the vendor request id only: never the message, which can echo input.
    log.warning(
        "llm_call_failed",
        error_type=type(exc).__name__,
        status_code=getattr(exc, "status_code", None),
        anthropic_request_id=getattr(exc, "request_id", None),
    )
