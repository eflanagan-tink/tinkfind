"""ClaudeCodeProvider against a fake ``claude`` executable: the events it maps to (identical to the
API provider's, through the same parser), error and exit-code mapping, the deadlines, process
cleanup, the isolation of the subprocess, health, and the refusal to run outside ``APP_ENV=local``.
No real CLI and no network: ``tests/fake_claude.py`` writes the script."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from aisearch import registry
from aisearch.app import create_app
from aisearch.config import Settings, check_startup
from aisearch.errors import ConfigError
from aisearch.interfaces import (
    LLMError,
    LLMOutputRejectedError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from aisearch.llm.claude_code import ClaudeCodeProvider, build_command, child_environment
from aisearch.llm.prompt import SYSTEM_PROMPT, render_user_message
from aisearch.llm.protocol import AnswerStreamParser
from aisearch.models import (
    AnswerEvent,
    AnswerInput,
    AnswerSummaryDeltaEvent,
    AnswerUsageEvent,
)
from tests.answer_helpers import MODEL_OUTPUT, PASSAGES, answer, chunked, install, last, names
from tests.conftest import TenantKeys, services_of
from tests.fake_claude import (
    FakeClaude,
    assistant,
    init_line,
    make_fake_claude,
    message_delta,
    result,
    success_lines,
    text_delta,
)

type MakeSettings = Callable[..., Settings]


def request(**kwargs: object) -> AnswerInput:
    return AnswerInput(
        query="changer mon billet",
        locale="fr",
        passages=tuple(PASSAGES),
        **kwargs,  # type: ignore[arg-type]
    )


def provider_for(make_settings: MakeSettings, fake: FakeClaude, **overrides: object):
    return ClaudeCodeProvider.from_settings(
        make_settings(llm_provider="claude-code", claude_code_path=str(fake.path), **overrides)
    )


async def run(
    provider: ClaudeCodeProvider, req: AnswerInput | None = None
) -> tuple[list[AnswerEvent], LLMError | None]:
    """Everything the provider yielded, and the LLMError it ended with (None when it did not)."""
    events: list[AnswerEvent] = []
    try:
        async for event in provider.stream_answer(req or request()):
            events.append(event)
    except LLMError as exc:
        return events, exc
    return events, None


def exists(path: str) -> bool:
    return Path(path).exists()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def gone(pid: int, within: float = 3.0) -> bool:
    """Whether the pid has disappeared (a killed grandchild is reparented, then reaped)."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        await asyncio.sleep(0.02)
    return not alive(pid)


def expected_events(chunks: list[str]) -> list[AnswerEvent]:
    """What the shared protocol parser makes of the same text: the API provider's events."""
    parser = AnswerStreamParser(
        render_user_message(
            "changer mon billet", "fr", PASSAGES, max_passages=8, max_input_tokens=6000
        ).passages
    )
    events: list[AnswerEvent] = []
    for chunk in chunks:
        events.extend(parser.feed(chunk))
    return [*events, *parser.finish()]


# --- events ---------------------------------------------------------------------------------


async def test_the_streamed_text_maps_to_the_same_events_as_the_api_provider(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    chunks = chunked(MODEL_OUTPUT)
    fake = make_fake_claude(
        tmp_path, success_lines(chunks, input_tokens=300, cache_read=900, cache_write=100)
    )
    events, error = await run(provider_for(make_settings, fake))

    assert error is None
    assert events[:-1] == expected_events(chunks)  # group, summary deltas and citations
    # Tokens as the API provider counts them: in = fresh + cache reads + cache writes.
    assert events[-1] == AnswerUsageEvent(
        tokens_in=1300, tokens_out=200, cache_read_tokens=900, cache_write_tokens=100
    )
    assert fake.model_runs()[0]["argv"][fake.model_runs()[0]["argv"].index("--model") + 1] == (
        "claude-opus-5-5"
    )


async def test_a_decline_is_one_declined_event(make_settings: MakeSettings, tmp_path: Path) -> None:
    fake = make_fake_claude(tmp_path, success_lines(["@@no_", "answer\n"]))
    events, error = await run(provider_for(make_settings, fake))
    assert error is None
    assert [type(e).__name__ for e in events] == ["AnswerDeclinedEvent", "AnswerUsageEvent"]


async def test_the_site_model_override_is_the_model_flag(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(tmp_path, success_lines(chunked(MODEL_OUTPUT)))
    await run(provider_for(make_settings, fake), request(model="claude-sonnet-5-5"))
    argv = fake.model_runs()[0]["argv"]
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"


async def test_a_model_name_that_could_be_a_flag_is_refused(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(tmp_path, success_lines(chunked(MODEL_OUTPUT)))
    _, error = await run(provider_for(make_settings, fake), request(model="--dangerous"))
    assert isinstance(error, LLMUnavailableError) and not fake.model_runs()


async def test_without_partial_messages_the_complete_message_is_used(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(
        tmp_path, [init_line(), assistant(MODEL_OUTPUT), message_delta("end_turn"), result()]
    )
    events, error = await run(provider_for(make_settings, fake))
    assert error is None and events[:-1] == expected_events([MODEL_OUTPUT])


async def test_lines_that_are_not_stream_json_or_not_ours_are_ignored(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    sub_agent_text = text_delta("@@no_answer\n") | {"parent_tool_use_id": "toolu_1"}
    lines = [
        init_line(),
        "warning: not json at all",
        '["a json value that is not an object"]',
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
        sub_agent_text,
        *success_lines(chunked(MODEL_OUTPUT))[1:],
    ]
    events, error = await run(provider_for(make_settings, make_fake_claude(tmp_path, lines)))
    assert error is None and events[:-1] == expected_events(chunked(MODEL_OUTPUT))


# --- errors ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "exit_code"),
    [
        pytest.param(
            [init_line(), result(is_error=True, api_error_status=429, input_tokens=0)],
            1,
            id="is_error result (login, rate limit, model)",
        ),
        pytest.param([init_line(), result(is_error=True)], 0, id="is_error with exit 0"),
        pytest.param(
            [init_line(), {**result(), "subtype": "error_during_execution"}], 0, id="error subtype"
        ),
        pytest.param([init_line()], 1, id="non-zero exit without a result"),
        pytest.param([init_line()], 0, id="clean exit without a result"),
        pytest.param([], 0, id="no output at all"),
        pytest.param(success_lines(chunked(MODEL_OUTPUT)), 3, id="result but exit code 3"),
    ],
)
async def test_cli_failures_are_llm_unavailable(
    lines: list[object], exit_code: int, make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(tmp_path, lines, exit_code=exit_code)
    _, error = await run(provider_for(make_settings, fake))
    assert isinstance(error, LLMUnavailableError)
    assert error.reason == "llm_unavailable"


async def test_an_error_message_in_the_assistant_turn_is_not_fed_to_the_parser(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    lines = [
        init_line(),
        assistant("There's an issue with the selected model"),
        result(is_error=True),
    ]
    events, error = await run(
        provider_for(make_settings, make_fake_claude(tmp_path, lines, exit_code=1))
    )
    assert isinstance(error, LLMUnavailableError)
    assert not any(isinstance(e, AnswerSummaryDeltaEvent) for e in events)


async def test_usage_is_still_reported_when_the_cli_reports_an_error(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    lines = [init_line(), text_delta("@@summary\nPartiel "), result(is_error=True, output_tokens=7)]
    events, error = await run(
        provider_for(make_settings, make_fake_claude(tmp_path, lines, exit_code=1))
    )
    assert isinstance(error, LLMUnavailableError)
    assert isinstance(events[-1], AnswerUsageEvent) and events[-1].tokens_out == 7


async def test_a_missing_executable_is_llm_unavailable_and_not_available(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    provider = ClaudeCodeProvider.from_settings(
        make_settings(claude_code_path=str(tmp_path / "no-such-claude"))
    )
    assert provider.available() is False
    _, error = await run(provider)
    assert isinstance(error, LLMUnavailableError)


async def test_an_executable_that_cannot_run_is_llm_unavailable(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    broken = tmp_path / "claude"
    broken.write_text("#!/nonexistent/interpreter\n")
    broken.chmod(0o755)
    _, error = await run(
        ClaudeCodeProvider.from_settings(make_settings(claude_code_path=str(broken)))
    )
    assert isinstance(error, LLMUnavailableError)


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
async def test_refusal_and_cut_off_are_output_rejected(
    stop_reason: str, make_settings: MakeSettings, tmp_path: Path
) -> None:
    lines = [
        init_line(),
        text_delta("@@summary\nDébut [1]"),
        message_delta(stop_reason),
        result(stop_reason=stop_reason),
    ]
    events, error = await run(provider_for(make_settings, make_fake_claude(tmp_path, lines)))
    assert isinstance(error, LLMOutputRejectedError) and error.reason == "output_rejected"
    assert isinstance(events[-1], AnswerUsageEvent)  # usage comes before the error


async def test_output_outside_the_protocol_is_output_rejected(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(tmp_path, success_lines(["Sure! Here is what I think.\n"]))
    events, error = await run(provider_for(make_settings, fake))
    assert isinstance(error, LLMOutputRejectedError)
    assert isinstance(events[-1], AnswerUsageEvent)


# --- deadlines and process cleanup -------------------------------------------------------------


async def test_a_first_token_timeout_kills_the_process_and_its_children(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(tmp_path, steps=[{"line": init_line()}, {"sleep": 30}], grandchild=True)
    provider = provider_for(
        make_settings,
        fake,
        llm_claude_code_first_token_timeout_seconds=0.4,
        llm_claude_code_total_timeout_seconds=30,
    )
    started = time.monotonic()
    _, error = await run(provider)

    assert isinstance(error, LLMTimeoutError) and error.reason == "llm_timeout"
    assert time.monotonic() - started < 5
    run_record = fake.model_runs()[0]
    assert await gone(run_record["pid"]) and await gone(run_record["grandchild"])


async def test_a_total_timeout_after_some_text_kills_the_process(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(
        tmp_path,
        steps=[{"line": init_line()}, {"line": text_delta("@@summary\nUn ")}, {"sleep": 30}],
    )
    provider = provider_for(
        make_settings,
        fake,
        llm_claude_code_first_token_timeout_seconds=5,
        llm_claude_code_total_timeout_seconds=0.6,
    )
    events, error = await run(provider)

    assert isinstance(error, LLMTimeoutError)
    assert not any(isinstance(e, AnswerUsageEvent) for e in events)  # no result was ever sent
    assert await gone(fake.model_runs()[0]["pid"])


async def test_cancelling_the_consumer_kills_the_process(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    """The core cancels the pending read when its own deadline passes or the client leaves."""
    fake = make_fake_claude(
        tmp_path,
        steps=[{"line": init_line()}, {"line": text_delta("@@summary\nUn ")}, {"sleep": 30}],
        grandchild=True,
    )
    provider = provider_for(make_settings, fake)
    iterator = provider.stream_answer(request()).__aiter__()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1.0):
            while True:
                await anext(iterator)
    run_record = fake.model_runs()[0]
    assert await gone(run_record["pid"]) and await gone(run_record["grandchild"])


async def test_closing_the_stream_early_kills_the_process_and_removes_the_directory(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(
        tmp_path,
        steps=[
            {"line": init_line()},
            {"line": text_delta("@@groups\n1 | Billets | 1\n@@summary\nUn [1] ")},
            {"sleep": 30},
        ],
    )
    stream = provider_for(make_settings, fake).stream_answer(request())
    first = await anext(stream)  # the group line
    assert first is not None
    await stream.aclose()  # type: ignore[attr-defined]
    run_record = fake.model_runs()[0]
    assert await gone(run_record["pid"])
    assert not exists(run_record["cwd"])


async def test_a_finished_run_leaves_no_process_and_no_directory(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(tmp_path, success_lines(chunked(MODEL_OUTPUT)), grandchild=True)
    await run(provider_for(make_settings, fake))
    run_record = fake.model_runs()[0]
    assert await gone(run_record["pid"]) and await gone(run_record["grandchild"])
    assert not exists(run_record["cwd"])


# --- isolation --------------------------------------------------------------------------------


async def test_the_subprocess_is_isolated_and_gets_the_user_message_on_stdin(
    make_settings: MakeSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION_ID": "parent-session",
        "CLAUDE_CODE_MESSAGING_TOKEN": "parent-token",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_PID": "123",
        "CLAUDE_EFFORT": "high",
        "ANTHROPIC_API_KEY": "sk-ant-should-not-reach-the-cli",
        "ANTHROPIC_AUTH_TOKEN": "token-should-not-reach-the-cli",
        "CLAUDE_CODE_OAUTH_TOKEN": "login-token-kept",
        "CLAUDE_CONFIG_DIR": "/somewhere/login",
        "SOME_OTHER_VARIABLE": "kept",
    }.items():
        monkeypatch.setenv(name, value)
    fake = make_fake_claude(tmp_path, success_lines(chunked(MODEL_OUTPUT)))
    _, error = await run(provider_for(make_settings, fake))
    assert error is None

    seen = fake.model_runs()[0]
    argv = seen["argv"]

    def value_of(flag: str) -> str:
        return argv[argv.index(flag) + 1]

    # Output and streaming.
    assert "--print" in argv and value_of("--output-format") == "stream-json"
    assert "--verbose" in argv and "--include-partial-messages" in argv
    # The constant system prompt through the flag; nothing user-supplied in argv.
    assert value_of("--system-prompt") == SYSTEM_PROMPT
    assert "changer mon billet" not in " ".join(argv)
    assert PASSAGES[0].text not in " ".join(argv)
    assert "<query>changer mon billet</query>" in seen["stdin"]
    assert '<passage id="1">' in seen["stdin"]
    # No tools, no MCP, no settings sources, no skills, no safe-mode customizations, no session.
    assert value_of("--tools") == ""
    assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
    assert value_of("--setting-sources") == ""
    assert "--disable-slash-commands" in argv and "--safe-mode" in argv
    assert "--no-session-persistence" in argv
    assert value_of("--effort") == "low" and value_of("--model") == "claude-opus-5-5"
    # An empty temporary working directory, not the repository, and gone afterwards.
    assert seen["listing"] == [] and not exists(seen["cwd"])
    assert Path(seen["cwd"]).name.startswith("aisearch-claude-code-")
    # The environment of a parent Claude Code session and API credentials do not reach it.
    env = seen["env"]
    for stripped in (
        "CLAUDECODE",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_PID",
        "CLAUDE_EFFORT",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    ):
        assert stripped not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "login-token-kept"
    assert env["CLAUDE_CONFIG_DIR"] == "/somewhere/login" and env["SOME_OTHER_VARIABLE"] == "kept"
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


def test_the_effort_setting_is_passed_through() -> None:
    argv = build_command("claude", model="m", effort="high")
    assert argv[argv.index("--effort") + 1] == "high"


def test_child_environment_does_not_mutate_the_source() -> None:
    source = {"CLAUDECODE": "1", "HOME": "/home/x"}
    assert child_environment(source) == {"HOME": "/home/x", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    assert source == {"CLAUDECODE": "1", "HOME": "/home/x"}


# --- health -----------------------------------------------------------------------------------


async def test_health_runs_version_and_never_a_model_call(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    fake = make_fake_claude(tmp_path, success_lines(chunked(MODEL_OUTPUT)))
    status = await provider_for(make_settings, fake).health()
    assert status.status == "up" and status.latency_ms is not None
    assert [run["argv"] for run in fake.runs()] == [["--version"]]  # nothing else was started


async def test_health_is_down_when_the_cli_is_missing_or_does_not_run(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    missing = ClaudeCodeProvider.from_settings(make_settings(claude_code_path="no-such-claude-xyz"))
    assert (await missing.health()).status == "down"
    broken = make_fake_claude(tmp_path, version_exit=2)
    assert (await provider_for(make_settings, broken).health()).status == "down"


async def test_a_health_probe_cancelled_by_its_deadline_leaves_no_process(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    slow = tmp_path / "claude"
    slow.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\nexec sleep 30\n")
    slow.chmod(0o755)
    provider = ClaudeCodeProvider.from_settings(make_settings(claude_code_path=str(slow)))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await provider.health()
    assert await gone(int((tmp_path / "pid").read_text()))


# --- local only -------------------------------------------------------------------------------


@pytest.mark.parametrize("app_env", ["int", "qa", "pp", "prod"])
def test_startup_refuses_the_provider_outside_local(
    app_env: str, make_settings: MakeSettings
) -> None:
    settings = make_settings(app_env=app_env, llm_provider="claude-code", admin_password="s3cret-x")
    with pytest.raises(ConfigError, match="only with APP_ENV=local"):
        check_startup(settings)
    with pytest.raises(ConfigError, match="only with APP_ENV=local"):
        registry.create_llm_provider(settings)  # also where the provider is built
    with pytest.raises(ConfigError, match="only with APP_ENV=local"):
        create_app(settings)


def test_other_providers_still_start_outside_local(make_settings: MakeSettings) -> None:
    check_startup(make_settings(app_env="qa", llm_provider="claude", admin_password="s3cret-x"))


def test_local_builds_the_provider_with_looser_deadlines_than_the_api_provider(
    make_settings: MakeSettings,
) -> None:
    settings = make_settings(llm_provider="claude-code")
    check_startup(settings)
    provider = registry.create_llm_provider(settings)
    assert isinstance(provider, ClaudeCodeProvider) and provider.name == "claude-code"
    assert (provider.first_token_timeout_seconds, provider.total_timeout_seconds) == (15.0, 45.0)
    assert provider.first_token_timeout_seconds > settings.llm_first_token_timeout_seconds
    assert provider.total_timeout_seconds > settings.llm_total_timeout_seconds
    assert provider.bills_per_token is False and provider.model == "claude-opus-5-5"


# --- through the app --------------------------------------------------------------------------


async def test_through_the_app_the_provider_streams_degrades_and_costs_nothing(
    make_settings: MakeSettings,
    app: FastAPI,
    client: httpx.AsyncClient,
    tenant: TenantKeys,
    tmp_path: Path,
) -> None:
    services = services_of(app)
    install(app)
    # The API provider's 5 s / 20 s must not apply: 1 ms would time the fake CLI out.
    services.settings.llm_first_token_timeout_seconds = 0.001
    services.settings.llm_total_timeout_seconds = 0.001
    fake = make_fake_claude(tmp_path, success_lines(chunked(MODEL_OUTPUT), cache_read=900))
    services.llm = provider_for(make_settings, fake)

    _, events = await answer(client, tenant.secret)
    assert names(events)[0] == "results" and names(events)[-1] == "done"
    assert last(events, "done") == {"degraded": False, "reason": None}
    assert any(name == "citation" for name, _ in events)

    failing = make_fake_claude(
        tmp_path,
        [init_line(), result(is_error=True, input_tokens=0, output_tokens=0)],
        exit_code=1,
        name="claude-failing",
    )
    services.llm = provider_for(make_settings, failing)
    response, degraded = await answer(client, tenant.secret)
    assert response.status_code == 200 and names(degraded) == ["results", "done"]
    assert last(degraded, "done") == {"degraded": True, "reason": "llm_unavailable"}

    metrics = services.metrics.render().decode()
    assert 'aisearch_llm_tokens_total{kind="cache_read",tenant="demo"} 900.0' in metrics
    assert 'aisearch_llm_tokens_total{kind="output",tenant="demo"} 200.0' in metrics
    # Plan usage: tokens recorded, no per-token cost series for the site.
    assert not [m for m in metrics.splitlines() if m.startswith("aisearch_llm_cost_usd_total{")]


async def test_a_slow_cli_degrades_with_llm_timeout_at_the_providers_own_deadline(
    make_settings: MakeSettings,
    app: FastAPI,
    client: httpx.AsyncClient,
    tenant: TenantKeys,
    tmp_path: Path,
) -> None:
    services = services_of(app)
    install(app)
    fake = make_fake_claude(tmp_path, steps=[{"line": init_line()}, {"sleep": 30}])
    services.llm = provider_for(
        make_settings, fake, llm_claude_code_first_token_timeout_seconds=0.4
    )
    started = time.monotonic()
    _, events = await answer(client, tenant.secret)
    assert time.monotonic() - started < 4
    assert last(events, "done") == {"degraded": True, "reason": "llm_timeout"}
    assert await gone(fake.model_runs()[0]["pid"])
