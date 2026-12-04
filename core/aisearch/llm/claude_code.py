"""Claude through the owner's locally installed Claude Code CLI: local development only.

The owner has no Anthropic Console account or API key, so ``LLM_PROVIDER=claude-code`` answers
through ``claude -p`` and the owner's own Claude Code login (a personal plan). Because of that it is
refused anywhere but ``APP_ENV=local`` (:func:`aisearch.config.require_local_for_claude_code`).

The prompt and the output protocol are exactly the API provider's: the versioned system prompt and
the escaped user message of :mod:`aisearch.llm.prompt`, and the text deltas of the CLI's
``stream-json`` output go through the same :class:`~aisearch.llm.protocol.AnswerStreamParser`, so
the events are identical to :class:`~aisearch.llm.claude.ClaudeProvider`'s.

One subprocess per answer, started like this (every flag exists in Claude Code 2.1.336's
``claude --help``):

========================================  ====================================================
``-p --output-format stream-json``        non-interactive, one JSON object per line
``--verbose --include-partial-messages``  stream-json needs ``--verbose``; the second one makes
                                          ``text_delta`` events arrive while the model writes
``--model M --effort E``                  the site or default model, ``LLM_EFFORT`` (low)
``--system-prompt P``                     replaces the CLI's default prompt with ours
``--tools ""``                            no built-in tools
``--strict-mcp-config``                   with no ``--mcp-config``: no MCP server at all
``--setting-sources ""``                  no user, project or local settings (hooks, plugins,
                                          permissions, ``CLAUDE.md`` through settings)
``--disable-slash-commands``              no skills or commands
``--safe-mode``                           CLAUDE.md, plugins, hooks, MCP, agents, themes off,
                                          login and model selection still work
``--no-session-persistence``              nothing is written to the session store
========================================  ====================================================

The user message (escaped passages, redacted query) goes in on **stdin**, never in argv, so it is
not visible in ``ps`` and has no argument-length limit. The working directory is an empty temporary
directory, removed afterwards, so the CLI finds no project files. The environment is cleaned in
:func:`child_environment`. Measured with the real CLI: the isolated call sent about 0.7k tokens
against about 138k for the same call with the owner's configuration loaded.

Failures map to :class:`~aisearch.interfaces.LLMError` subclasses (never an HTTP error): a CLI that
cannot start, exits non-zero, ends without a result or reports ``is_error`` (login expired, plan
rate limit, unknown model) is ``LLMUnavailableError``; a refusal, a cut-off or output outside the
protocol is ``LLMOutputRejectedError``; the first-token and total deadlines are
``LLMTimeoutError``. The subprocess (its whole process group) is killed on timeout, cancellation
and any other exit of the generator: no orphan processes.

Cost: usage on a plan is not billed per token, so the provider reports tokens (from the result
message) and ``bills_per_token = False`` makes the core record a cost of 0. The CLI's own
``total_cost_usd`` is a list-price estimate and is deliberately not used.

Nothing here logs the query, the passages, the model's text, the CLI's stderr or its error text:
only counts, durations, exit codes and the CLI's own error code tag.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import tempfile
import time
from collections.abc import AsyncIterator, Mapping
from typing import Any

from aisearch.config import Settings, require_local_for_claude_code
from aisearch.errors import ConfigError
from aisearch.interfaces import (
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

# stream-json lines carry whole messages (the init line lists tools, plugins and agents).
STREAM_LINE_LIMIT = 4 * 1024 * 1024
STDERR_LIMIT = 8 * 1024
EXIT_WAIT_SECONDS = 2.0
VERSION_TIMEOUT_SECONDS = 10.0

# Variables of a running Claude Code session. Left in place they would make the child behave as a
# nested session of the owner's (session id, the parent's messaging socket and token, entrypoint,
# effort), so everything CLAUDE_CODE_* goes, except the one that carries a login.
_PARENT_SESSION_VARIABLES = frozenset({"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT"})
_KEPT_CLAUDE_CODE_VARIABLES = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})
# An API key in the environment would make the CLI bill the API instead of using the login.
_API_CREDENTIAL_VARIABLES = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"})

_ERROR_TAG = re.compile(r"^\[(claude-code:[a-z_]+)\]")
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]*$")


def child_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of the CLI subprocess: the parent's, minus what would change its behaviour.

    Removed: ``CLAUDECODE`` and the other variables a running Claude Code session exports to its
    children (``CLAUDE_CODE_*`` such as the session id and messaging socket, ``CLAUDE_PID``,
    ``CLAUDE_EFFORT``), and ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` so the call always
    uses the owner's login. Kept: ``HOME`` and ``CLAUDE_CONFIG_DIR`` (where the login lives),
    ``CLAUDE_CODE_OAUTH_TOKEN`` (a login given by environment) and everything else.
    ``CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`` is set so no auto-memory is loaded.
    """
    source = os.environ if environ is None else environ
    env = {
        key: value
        for key, value in source.items()
        if key not in _PARENT_SESSION_VARIABLES
        and key not in _API_CREDENTIAL_VARIABLES
        and (not key.startswith("CLAUDE_CODE_") or key in _KEPT_CLAUDE_CODE_VARIABLES)
    }
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def build_command(executable: str, *, model: str, effort: str) -> list[str]:
    """The argv. Constant text only: the user message is sent on stdin."""
    return [
        executable,
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--model", model,
        "--effort", effort,
        "--system-prompt", SYSTEM_PROMPT,
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--disable-slash-commands",
        "--safe-mode",
        "--no-session-persistence",
    ]  # fmt: skip


class ClaudeCodeProvider(LLMProvider):
    name = "claude-code"
    prompt_version = PROMPT_VERSION
    bills_per_token = False

    def __init__(self, settings: Settings) -> None:
        require_local_for_claude_code(settings)
        self.model = settings.llm_model
        self.first_token_timeout_seconds = settings.llm_claude_code_first_token_timeout_seconds
        self.total_timeout_seconds = settings.llm_claude_code_total_timeout_seconds
        self._path = settings.claude_code_path
        self._effort = settings.llm_effort
        self._max_input_tokens = settings.llm_max_input_tokens
        self._max_passages = settings.llm_max_passages
        if not _SAFE_MODEL.match(self.model):
            raise ConfigError(f"LLM_MODEL {self.model!r} is not a valid model name.")

    @classmethod
    def from_settings(cls, settings: Settings) -> ClaudeCodeProvider:
        return cls(settings)

    def _executable(self) -> str | None:
        return shutil.which(self._path)

    def available(self) -> bool:
        return self._executable() is not None

    async def health(self) -> DependencyStatus:
        """The CLI is on PATH and ``claude --version`` runs. No model call, no tokens."""
        started = time.perf_counter()
        executable = self._executable()
        if executable is None:
            return DependencyStatus(status="down")
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                executable,
                "--version",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=tempfile.gettempdir(),
                env=child_environment(),
                start_new_session=True,
            )
            async with asyncio.timeout(VERSION_TIMEOUT_SECONDS):
                out, _ = await proc.communicate()
        except (OSError, TimeoutError):
            return DependencyStatus(status="down")
        finally:
            if proc is not None:
                await _terminate(proc)
        if proc.returncode != 0 or not out.strip():
            return DependencyStatus(status="down")
        return DependencyStatus(
            status="up", latency_ms=round((time.perf_counter() - started) * 1000)
        )

    async def stream_answer(self, request: AnswerInput) -> AsyncIterator[AnswerEvent]:
        executable = self._executable()
        if executable is None:
            raise LLMUnavailableError("The Claude Code CLI was not found.")
        model = request.model or self.model
        _check_model(model)
        rendered = render_user_message(
            request.query,
            request.locale,
            request.passages,
            max_passages=self._max_passages,
            max_input_tokens=self._max_input_tokens,
        )
        parser = AnswerStreamParser(rendered.passages)
        argv = build_command(executable, model=model, effort=self._effort)
        started = time.perf_counter()
        workdir = tempfile.mkdtemp(prefix="aisearch-claude-code-")
        proc: asyncio.subprocess.Process | None = None
        background: list[asyncio.Task[Any]] = []
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=workdir,
                    env=child_environment(),
                    start_new_session=True,  # its own process group: killed as a whole
                    limit=STREAM_LINE_LIMIT,
                )
            except OSError as exc:
                log.warning("llm_call_failed", error_type=type(exc).__name__)
                raise LLMUnavailableError("The Claude Code CLI could not be started.") from exc
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            background.append(
                asyncio.create_task(_write_stdin(proc.stdin, rendered.user_message.encode()))
            )
            stderr_task = asyncio.create_task(_read_capped(proc.stderr, STDERR_LIMIT))
            background.append(stderr_task)

            state = _StreamState()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.total_timeout_seconds
            while True:
                timeout = deadline - loop.time()
                if not state.text_seen:
                    timeout = min(timeout, self.first_token_timeout_seconds)
                try:
                    async with asyncio.timeout(max(timeout, 0)):
                        line = await proc.stdout.readline()
                except TimeoutError as exc:
                    raise LLMTimeoutError("The Claude Code CLI took too long.") from exc
                except ValueError as exc:  # a line over STREAM_LINE_LIMIT
                    raise LLMUnavailableError("The Claude Code CLI output is malformed.") from exc
                if not line:
                    break
                text = state.handle(line)
                if state.first_token_at is None and state.text_seen:
                    state.first_token_at = time.perf_counter()
                if text:
                    for event in parser.feed(text):
                        yield event
                if state.result is not None:
                    break  # the result message is the last one: do not wait for pipe EOF

            try:
                async with asyncio.timeout(EXIT_WAIT_SECONDS):
                    await proc.wait()
            except TimeoutError:
                pass  # killed below; the result message decides the outcome
            error_tag = await _error_tag(stderr_task)
            usage = _usage(state.result)
            log.info(
                "llm_call",
                provider=self.name,
                model=model,
                prompt_version=PROMPT_VERSION,
                stop_reason=state.stop_reason,
                tokens_in=usage.tokens_in,
                tokens_out=usage.tokens_out,
                cache_read_tokens=usage.cache_read_tokens,
                exit_code=proc.returncode,
                api_error_status=(state.result or {}).get("api_error_status"),
                cli_error=error_tag,
                first_token_ms=_ms(started, state.first_token_at),
                duration_ms=_ms(started, time.perf_counter()),
            )
            if state.failed(proc.returncode):
                yield usage
                raise LLMUnavailableError("The Claude Code CLI reported an error.")
            if state.stop_reason == "refusal":
                yield usage
                raise LLMOutputRejectedError("The model declined the request.")
            if state.stop_reason == "max_tokens":
                yield usage
                raise LLMOutputRejectedError("The answer was cut off at the output cap.")
            if not state.text_seen and state.fallback_text:
                # Partial messages were not streamed: use the complete message.
                for event in parser.feed(state.fallback_text):
                    yield event
            try:
                tail = parser.finish()
            except LLMOutputRejectedError:
                yield usage
                raise
            for event in tail:
                yield event
            yield usage
        finally:
            if proc is not None:
                await _terminate(proc)
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            shutil.rmtree(workdir, ignore_errors=True)


class _StreamState:
    """What the stream-json lines say, one line at a time. Unknown types and lines are ignored."""

    def __init__(self) -> None:
        self.text_seen = False
        self.first_token_at: float | None = None
        self.stop_reason: str | None = None
        self.fallback_text = ""
        self.result: dict[str, Any] | None = None

    def handle(self, raw: bytes) -> str | None:
        """Update from one line; return the text delta it carries, if any."""
        try:
            message = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(message, dict) or message.get("parent_tool_use_id"):
            return None
        kind = message.get("type")
        if kind == "stream_event":
            event = message.get("event")
            if not isinstance(event, dict):
                return None
            delta = event.get("delta")
            if not isinstance(delta, dict):
                return None
            if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    self.text_seen = True
                    return text
            elif event.get("type") == "message_delta" and delta.get("stop_reason"):
                self.stop_reason = str(delta["stop_reason"])
        elif kind == "assistant":
            content = (message.get("message") or {}).get("content")
            if isinstance(content, list):
                self.fallback_text += "".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
        elif kind == "result":
            self.result = message
            self.stop_reason = str(message.get("stop_reason") or self.stop_reason or "") or None
        return None

    def failed(self, returncode: int | None) -> bool:
        """No result, a result that says error, or a non-zero exit."""
        result = self.result
        if result is None or result.get("is_error"):
            return True
        if str(result.get("subtype", "success")).startswith("error"):
            return True
        return returncode not in (0, None)


def _usage(result: dict[str, Any] | None) -> AnswerUsageEvent:
    usage = (result or {}).get("usage")
    usage = usage if isinstance(usage, dict) else {}
    fresh = usage.get("input_tokens") or 0
    cache_read = usage.get("cache_read_input_tokens") or 0
    cache_write = usage.get("cache_creation_input_tokens") or 0
    return AnswerUsageEvent(
        tokens_in=fresh + cache_read + cache_write,
        tokens_out=usage.get("output_tokens") or 0,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def _ms(start: float, end: float | None) -> int | None:
    return None if end is None else round((end - start) * 1000)


def _check_model(model: str) -> None:
    # The model is argv: a value starting with "-" would be read as a flag.
    if not _SAFE_MODEL.match(model):
        raise LLMUnavailableError("The model name is not valid.")


async def _write_stdin(stream: asyncio.StreamWriter, data: bytes) -> None:
    try:
        stream.write(data)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the CLI exited early: its output and exit code say why
    finally:
        with contextlib.suppress(OSError):
            stream.close()


async def _read_capped(stream: asyncio.StreamReader, limit: int) -> bytes:
    """Drain the stream (a full pipe blocks the CLI), keeping only the first ``limit`` bytes."""
    kept = b""
    while chunk := await stream.read(4096):
        if len(kept) < limit:
            kept += chunk[: limit - len(kept)]
    return kept


async def _error_tag(stderr_task: asyncio.Task[bytes]) -> str | None:
    """The CLI's own error code (``claude-code:unrecognized_model``), never the text around it."""
    try:
        async with asyncio.timeout(0.5):
            stderr = await asyncio.shield(stderr_task)
    except TimeoutError:
        return None
    match = _ERROR_TAG.match(stderr.decode("utf-8", "replace").strip())
    return match.group(1) if match else None


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """Kill the process group (also what a finished process left behind), and reap it."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)  # its own group: start_new_session=True
    await proc.wait()
