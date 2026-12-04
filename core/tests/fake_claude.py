"""A fake ``claude`` executable for the claude-code provider tests.

``make_fake_claude`` writes a small Python script (shebang: the test interpreter) that behaves like
``claude -p --output-format stream-json`` as the scenario says: it prints canned stream-json lines,
optionally slowly or never finishing, exits with a given code, and records what it was run with
(argv, stdin, working directory and its listing, selected environment, pid) in a JSON-lines file,
one record per invocation, so tests can assert on isolation. ``--version`` answers like the real
one and is recorded too.
"""

from __future__ import annotations

import json
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCRIPT = r"""#!{python}
import json, os, subprocess, sys, time

SCENARIO = json.loads({scenario!r})
RECORD = {record!r}


def record(entry):
    with open(RECORD, "a") as handle:
        handle.write(json.dumps(entry) + "\n")


argv = sys.argv[1:]
if argv == ["--version"]:
    record({{"argv": argv, "pid": os.getpid()}})
    if SCENARIO.get("version_exit"):
        sys.exit(SCENARIO["version_exit"])
    print("9.9.9 (Claude Code)")
    sys.exit(0)

stdin = sys.stdin.read()
grandchild = None
if SCENARIO.get("grandchild"):
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
record({{
    "argv": argv,
    "stdin": stdin,
    "cwd": os.getcwd(),
    "listing": sorted(os.listdir(".")),
    "env": {{k: v for k, v in os.environ.items()}},
    "pid": os.getpid(),
    "grandchild": grandchild.pid if grandchild else None,
}})
if SCENARIO.get("stderr"):
    sys.stderr.write(SCENARIO["stderr"])
    sys.stderr.flush()
for step in SCENARIO["steps"]:
    if "sleep" in step:
        time.sleep(step["sleep"])
    if "line" in step:
        line = step["line"]
        print(line if isinstance(line, str) else json.dumps(line), flush=True)
sys.exit(SCENARIO.get("exit", 0))
"""


def init_line() -> dict[str, Any]:
    return {"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "model": "fake"}


def text_delta(text: str) -> dict[str, Any]:
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        "parent_tool_use_id": None,
    }


def thinking_delta(text: str = "hmm") -> dict[str, Any]:
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": text},
        },
        "parent_tool_use_id": None,
    }


def message_delta(stop_reason: str) -> dict[str, Any]:
    return {
        "type": "stream_event",
        "event": {"type": "message_delta", "delta": {"stop_reason": stop_reason}},
        "parent_tool_use_id": None,
    }


def assistant(text: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
        "parent_tool_use_id": None,
    }


def result(
    *,
    stop_reason: str = "end_turn",
    is_error: bool = False,
    input_tokens: int = 300,
    output_tokens: int = 200,
    cache_read: int = 0,
    cache_write: int = 0,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": is_error,
        "stop_reason": stop_reason,
        "total_cost_usd": 1.23,  # a list-price estimate the provider must not use
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
        },
        **extra,
    }


def success_lines(chunks: list[str], **result_kwargs: Any) -> list[dict[str, Any]]:
    """A normal run: init, the text as deltas, the final stop and the result message."""
    return [
        init_line(),
        thinking_delta(),
        *[text_delta(chunk) for chunk in chunks],
        message_delta("end_turn"),
        result(**result_kwargs),
    ]


@dataclass
class FakeClaude:
    path: Path
    record: Path

    def runs(self) -> list[dict[str, Any]]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def model_runs(self) -> list[dict[str, Any]]:
        return [run for run in self.runs() if run["argv"] != ["--version"]]


def make_fake_claude(
    directory: Path,
    lines: list[Any] | None = None,
    *,
    steps: list[dict[str, Any]] | None = None,
    exit_code: int = 0,
    stderr: str = "",
    grandchild: bool = False,
    version_exit: int = 0,
    name: str = "claude",
) -> FakeClaude:
    """``lines`` are printed at once; ``steps`` (``{"line": ...}`` and ``{"sleep": seconds}``)
    give control over timing instead."""
    if steps is None:
        steps = [{"line": line} for line in lines or []]
    scenario = {
        "steps": steps,
        "exit": exit_code,
        "stderr": stderr,
        "grandchild": grandchild,
        "version_exit": version_exit,
    }
    record = directory / f"{name}.record.jsonl"
    path = directory / name
    path.write_text(
        SCRIPT.format(python=sys.executable, scenario=json.dumps(scenario), record=str(record))
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return FakeClaude(path=path, record=record)
