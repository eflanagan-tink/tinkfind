"""``python -m aisearch.evals``: ``run`` the eval set against a core, ``validate`` the query file.

Exit codes of ``run``: 0 done (and, with ``--gate``, every measured metric met its target),
1 the gate failed, 2 bad input (schema, missing key, nothing to evaluate, unusable targets).
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
import typer

from aisearch.evals import report as reporting
from aisearch.evals import targets as targeting
from aisearch.evals.client import CoreClient
from aisearch.evals.runner import Run, run_eval
from aisearch.evals.schema import Query, QueryFileError, load_queries

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_QUERIES = REPO_ROOT / "eval" / "queries.jsonl"
DEFAULT_SCHEMA = REPO_ROOT / "eval" / "queries.schema.json"
DEFAULT_TARGETS = REPO_ROOT / "docs" / "targets.json"
LOOPBACK = {"localhost", "127.0.0.1", "::1"}

app = typer.Typer(add_completion=False, no_args_is_help=True, help="AI Search eval harness.")


def _fail(message: str, code: int = 2) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code)


def _load(queries: Path, schema: Path) -> list[Query]:
    try:
        return load_queries(queries, schema)
    except QueryFileError as exc:
        shown = exc.errors[:20]
        more = f"\n... and {len(exc.errors) - 20} more" if len(exc.errors) > 20 else ""
        raise _fail(f"{queries} does not match {schema}:\n" + "\n".join(shown) + more) from exc


@app.command()
def validate(
    queries: Annotated[Path, typer.Option(help="Query file (JSONL).")] = DEFAULT_QUERIES,
    schema: Annotated[Path, typer.Option(help="JSON Schema of one record.")] = DEFAULT_SCHEMA,
) -> None:
    """Check the query file against the schema and say how many rows it holds."""
    rows = _load(queries, schema)
    examples = sum(q.example for q in rows)
    typer.echo(f"ok: {len(rows)} row(s), {examples} example, {len(rows) - examples} real")


def _end_user_ip(pinned: str | None) -> Callable[[int], str]:
    """The visitor address sent with the secret key. By default each row gets one of 254 addresses
    in 198.51.100.0/24 (documentation range), so the per-visitor limits of the core do not throttle
    a run; the per-site limits still apply."""
    if pinned:
        return lambda _index: pinned
    return lambda index: f"198.51.100.{1 + index % 254}"


@app.command()
def run(
    core_url: Annotated[
        str, typer.Option(envvar="AISEARCH_CORE_URL", help="Base URL of the core under test.")
    ],
    out: Annotated[Path, typer.Option(help="Where to write the JSON report.")],
    site_key_env: Annotated[
        str, typer.Option(help="Name of the environment variable holding the site's secret key.")
    ] = "AISEARCH_SITE_KEY",
    queries: Annotated[Path, typer.Option(help="Query file (JSONL).")] = DEFAULT_QUERIES,
    schema: Annotated[Path, typer.Option(help="JSON Schema of one record.")] = DEFAULT_SCHEMA,
    include_examples: Annotated[
        bool, typer.Option(help="Also run rows marked example: true (plumbing check only).")
    ] = False,
    answers: Annotated[bool, typer.Option(help="Also call /v1/answer for every row.")] = False,
    repeats: Annotated[
        int, typer.Option(min=1, help="Runs of the whole set (README: 3+ for LLM runs).")
    ] = 1,
    targets: Annotated[Path, typer.Option(help="Targets file.")] = DEFAULT_TARGETS,
    gate: Annotated[
        bool, typer.Option(help="Exit 1 when a measured metric misses its target.")
    ] = False,
    junit: Annotated[Path | None, typer.Option(help="Also write JUnit XML here.")] = None,
    end_user_ip: Annotated[
        str | None, typer.Option(help="Send this X-End-User-IP for every row (default: rotate).")
    ] = None,
    timeout: Annotated[float, typer.Option(help="Seconds for one request.")] = 60.0,
    max_retry_wait: Annotated[float, typer.Option(help="Longest wait on a 429, seconds.")] = 65.0,
    allow_insecure_http: Annotated[
        bool, typer.Option(help="Allow http:// to a host that is not local.")
    ] = False,
) -> None:
    """Run the eval set against a running core and report the Phase 0 metrics."""
    rows = _load(queries, schema)
    if gate and include_examples:
        raise _fail("--gate cannot be combined with --include-examples (examples carry no data)")
    selected = [q for q in rows if include_examples or not q.example]
    skipped = len(rows) - len(selected)
    if not selected:
        raise _fail(
            f"no row to evaluate: {skipped} example row(s) skipped "
            "(pass --include-examples to exercise the plumbing)"
        )
    key = os.environ.get(site_key_env, "").strip()
    if not key:
        raise _fail(f"environment variable {site_key_env} is not set or empty")
    parts = urlsplit(core_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise _fail("--core-url must be an absolute http or https URL")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK and not allow_insecure_http:
        raise _fail(
            "plain http:// to a non-local core would send the key in clear (--allow-insecure-http)"
        )
    targets_data = None
    if gate or targets.exists():
        try:
            targets_data = targeting.load_targets(targets)
        except targeting.TargetsError as exc:
            raise _fail(str(exc)) from exc

    result = asyncio.run(
        _execute(core_url, key, selected, answers, repeats, timeout, max_retry_wait, end_user_ip)
    )
    final = reporting.build_report(
        result,
        selected,
        core_url=core_url,
        queries_file=str(queries),
        answers=answers,
        include_examples=include_examples,
        skipped_examples=skipped,
    )
    if targets_data is not None:
        final["targets"] = targeting.evaluate(final, targets_data)
        final["targets"]["file"] = str(targets)
    final["gate_enabled"] = gate

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(final, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if junit is not None and targets_data is not None:
        junit.parent.mkdir(parents=True, exist_ok=True)
        junit.write_text(targeting.junit_xml(final["targets"]) + "\n", encoding="utf-8")
    typer.echo(reporting.render_summary(final))
    typer.echo(f"\nreport: {out}")
    if gate and not final["targets"]["passed"]:
        raise typer.Exit(1)


def _open_http(core_url: str, request_timeout: float) -> httpx.AsyncClient:
    """The HTTP client for the core (tests replace this to talk to an in-process app)."""
    return httpx.AsyncClient(base_url=core_url.rstrip("/"), timeout=httpx.Timeout(request_timeout))


async def _execute(
    core_url: str,
    key: str,
    selected: list[Query],
    answers: bool,
    repeats: int,
    request_timeout: float,
    max_retry_wait: float,
    end_user_ip: str | None,
) -> Run:
    async with _open_http(core_url, request_timeout) as http:
        client = CoreClient(
            http,
            key,
            end_user_ip=_end_user_ip(end_user_ip),
            max_retry_wait=max_retry_wait,
        )
        return await run_eval(client, selected, answers=answers, repeats=repeats)
