"""The eval harness against the real ASGI app, in process, on a handful of synthetic documents.

The expected numbers are computed by hand from ``eval_helpers.DOCS`` and ``QUERIES``. The core's
ranking of those documents is asserted first (``test_the_core_ranks_the_synthetic_site...``),
so a retrieval change that reorders them fails there with a clear message instead of as a
mysterious metric difference.

English, with the ranking the core gives (all five English documents come back, best first):

* Q-001 "change a reservation": expects chg:en (3), fare:en (1), gone:en (2, not indexed).
  Ranked chg, fare, ...: relevant at rank 1, RR 1. Graded recall: chg 3 + fare 1 of 6 = 4/6.
* Q-002 "baggage allowance": expects bag:en (3), ranked 1: RR 1, graded recall 1.
* Q-003 "change a reservation": expects fare:en (2), ranked 2: RR 1/2, graded recall 1.
* Q-004 "pets allowed": expects pet:en (1): found at rank 1 but grade 1 is not relevant: RR 0,
  recall miss, graded recall 1.
  recall@5 = 3/4, MRR@10 = (1 + 1 + 1/2 + 0) / 4 = 0.625, graded recall = (4/6 + 1 + 1 + 1) / 4.
* Citations (the test LLM cites the top hit): Q-001 chg (graded 3) ok, Q-002 bag ok, Q-003 chg is
  not expected (fare is) wrong, Q-004 pet (grade 1) ok: 3 of 4.
* Refuse rows: Q-005 "weather ..." the LLM declines: correct. Q-006 "baggage lottery numbers" it
  answers with a citation: wrong. Refusal correctness 1/2. No answer row is declined, so
  over-refusal is 0.
* Cost: every LLM call reports 1000 in, 200 out: $0.008 at the default rates.

French: Q-007 chg:fr (3) ranked 1, Q-008 expects gone:fr (not indexed): recall 1/2, MRR 1/2,
graded recall (1 + 0) / 2, citations: chg:fr ok, bag:fr (top hit of Q-008) wrong: 1/2.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from aisearch.config import Settings
from aisearch.evals import cli
from aisearch.evals import targets as targeting
from aisearch.evals.client import CoreClient
from aisearch.evals.metrics import percentile
from aisearch.evals.report import build_report, render_summary
from aisearch.evals.runner import run_eval
from aisearch.evals.schema import Query
from tests import eval_helpers as h
from tests.conftest import TenantKeys, bearer

PARAMS = {"core_url": "http://test", "queries_file": "selftest", "skipped_examples": 0}


@pytest.fixture
def llm_class() -> type[h.SelfTestLLM]:
    return h.SelfTestLLM


@pytest.fixture
def settings(make_settings: Callable[..., Settings], llm_class: type[h.SelfTestLLM]) -> Settings:
    h.register_llm(llm_class)
    return h.selftest_settings(make_settings)


@pytest.fixture
async def site(client: httpx.AsyncClient, tenant: TenantKeys) -> CoreClient:
    await h.index_documents(client, tenant.secret)
    return CoreClient(client, tenant.secret, end_user_ip=lambda i: f"198.51.100.{1 + i}")


def queries() -> list[Query]:
    return [Query.from_record(r) for r in h.QUERIES]


async def report_of(site: CoreClient, *, answers: bool = True, repeats: int = 1) -> dict[str, Any]:
    run = await run_eval(site, queries(), answers=answers, repeats=repeats)
    return build_report(run, queries(), answers=answers, include_examples=False, **PARAMS)


def value(report: dict[str, Any], locale: str, name: str) -> float | None:
    scope = report["overall"] if locale == "overall" else report["locales"][locale]
    return scope["metrics"][name]["value"]


async def test_the_core_ranks_the_synthetic_site_as_assumed(
    client: httpx.AsyncClient, tenant: TenantKeys, site: CoreClient
) -> None:
    async def ranked(query: str, locale: str) -> list[str]:
        response = await client.post(
            "/v1/search",
            json={"query": query, "locale": locale, "limit": 10},
            headers=bearer(tenant.secret),
        )
        return [hit["id"] for hit in response.json()["hits"]]

    assert (await ranked("change a reservation", "en"))[:2] == ["chg:en", "fare:en"]
    assert (await ranked("baggage allowance", "en"))[0] == "bag:en"
    assert (await ranked("pets allowed", "en"))[0] == "pet:en"
    assert len(await ranked("pets allowed", "en")) == 5  # all of them: recall@5 sees them all
    assert (await ranked("modifier une reservation", "fr"))[0] == "chg:fr"
    assert (await ranked("bagages enregistres", "fr"))[0] == "bag:fr"


async def test_metrics_match_the_hand_computed_values(site: CoreClient) -> None:
    report = await report_of(site)

    assert report["dataset"]["by_source"] == {"synthetic": 8}
    assert report["locales"]["en"]["rows"] == {"answer": 4, "refuse": 2}
    assert report["locales"]["fr"]["rows"] == {"answer": 2}

    expected = {
        "en": {
            "recall_at_5": 3 / 4,
            "mrr_at_10": (1 + 1 + 0.5 + 0) / 4,
            "graded_recall_at_5": (4 / 6 + 1 + 1 + 1) / 4,
            "citation_accuracy": 3 / 4,
            "refusal_correctness": 1 / 2,
            "over_refusal_rate": 0.0,
            "cost_per_answer_usd": 0.008,
            "cost_per_answer_p95_usd": 0.008,
        },
        "fr": {
            "recall_at_5": 1 / 2,
            "mrr_at_10": 1 / 2,
            "graded_recall_at_5": 1 / 2,
            "citation_accuracy": 1 / 2,
            "over_refusal_rate": 0.0,
            "cost_per_answer_usd": 0.008,
        },
        "overall": {  # informational: pooled over the 6 answer rows (4 en, 2 fr)
            "recall_at_5": 4 / 6,
            "mrr_at_10": (2.5 + 1) / 6,
            "citation_accuracy": 4 / 6,
        },
    }
    for locale, metrics in expected.items():
        for name, want in metrics.items():
            assert value(report, locale, name) == pytest.approx(want), (locale, name)

    fr_refusal = report["locales"]["fr"]["metrics"]["refusal_correctness"]
    assert not fr_refusal["measured"] and "refuse row" in fr_refusal["reason"]
    assert report["locales"]["en"]["metrics"]["citation_accuracy"]["n"] == 4
    assert report["hard_rules"]["citations_outside_retrieved"] == 0
    assert report["hard_rules"]["request_errors"] == 0
    assert report["core_health"]["llm"] == "up"
    assert report["answer_outcomes"] == {"none": 8}


async def test_p95_latencies_are_the_nearest_rank_of_the_recorded_samples(site: CoreClient) -> None:
    report = await report_of(site)
    en_rows = [r for r in report["rows"] if r["locale"] == "en"]
    searches = [r["search"]["latency_s"] for r in en_rows]
    totals = [r["answer"]["total_s"] for r in en_rows]
    firsts = [r["answer"]["first_token_s"] for r in en_rows if r["answer"]["first_token_s"]]
    metrics = report["locales"]["en"]["metrics"]
    assert metrics["search_p95_seconds"]["value"] == pytest.approx(
        percentile(searches, 95), abs=1e-3
    )
    assert metrics["answer_total_p95_seconds"]["value"] == pytest.approx(
        percentile(totals, 95), abs=1e-3
    )
    assert metrics["answer_first_token_p95_seconds"]["value"] == pytest.approx(
        percentile(firsts, 95), abs=1e-3
    )
    assert metrics["answer_first_token_p95_seconds"]["n"] == 6  # the declined row never streamed


async def test_repeats_report_the_mean_and_the_spread(site: CoreClient) -> None:
    report = await report_of(site, repeats=3)
    assert report["options"]["repeats"] == 3 and len(report["rows"]) == 8 * 3
    recall = report["locales"]["en"]["metrics"]["recall_at_5"]
    assert recall["runs"] == 3 and recall["min"] == recall["max"] == recall["value"] == 0.75


async def test_without_answers_the_answer_metrics_are_not_measured(site: CoreClient) -> None:
    report = await report_of(site, answers=False)
    metrics = report["locales"]["en"]["metrics"]
    assert metrics["recall_at_5"]["measured"] and metrics["search_p95_seconds"]["measured"]
    for name in (
        "citation_accuracy",
        "refusal_correctness",
        "over_refusal_rate",
        "answer_first_token_p95_seconds",
        "answer_total_p95_seconds",
        "cost_per_answer_usd",
    ):
        assert metrics[name] == {
            "unit": metrics[name]["unit"],
            "measured": False,
            "value": None,
            "min": None,
            "max": None,
            "runs": 0,
            "n": 0,
            "reason": "run without --answers",
        }
    assert report["answer_outcomes"] is None
    assert all("answer" not in row for row in report["rows"])


@pytest.mark.parametrize("llm_class", [h.UnavailableLLM])
async def test_a_run_where_the_llm_did_not_run_reports_not_measured_and_the_gate_passes(
    site: CoreClient,
) -> None:
    report = await report_of(site)

    # Every answer is the plain results with done.degraded: the LLM never ran.
    assert report["answer_outcomes"] == {"llm_unavailable": 8}
    metrics = report["locales"]["en"]["metrics"]
    assert metrics["recall_at_5"]["value"] == 0.75  # retrieval does not depend on the LLM
    for name in (
        "citation_accuracy",
        "refusal_correctness",
        "over_refusal_rate",
        "answer_first_token_p95_seconds",
        "answer_total_p95_seconds",
        "cost_per_answer_usd",
        "cost_per_answer_p95_usd",
    ):
        assert not metrics[name]["measured"], name
        assert (
            "LLM did not run" in metrics[name]["reason"] or "reachable" in metrics[name]["reason"]
        )

    targets = {
        "status": "proposal",
        "hard_rules": {},
        "locales": {
            "en": {
                "recall_at_5": {"min": 0.7},
                "citation_accuracy": {"min": 0.95},
                "refusal_correctness": {"min": 0.9},
                "answer_total_p95_seconds": {"max": 12},
            }
        },
    }
    section = targeting.evaluate(report, targets)
    assert section["passed"]
    assert section["not_measured"] == [
        "en.citation_accuracy",
        "en.refusal_correctness",
        "en.answer_total_p95_seconds",
    ]
    assert "not measured" in render_summary(report | {"targets": section})


async def test_a_failing_search_counts_as_a_miss_and_is_listed_as_an_error(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    await h.index_documents(client, tenant.secret)
    broken = CoreClient(client, "aisk_not_a_key", end_user_ip=lambda i: f"198.51.100.{1 + i}")
    report = await report_of(broken, answers=False)
    assert value(report, "en", "recall_at_5") == 0.0
    assert report["hard_rules"]["request_errors"] == 8
    assert report["errors"][0]["error"].startswith("HTTP 401")


async def test_degraded_hard_rule_and_summary_render(site: CoreClient) -> None:
    report = await report_of(site)
    text = render_summary(report)
    assert "EN  rows: {'answer': 4, 'refuse': 2}" in text
    assert "note: queries are synthetic" in text
    assert "recall_at_5" in text and "0.750" in text and "$0.00800" in text


# --- the command line, in process ---


@pytest.fixture
def cli_env(
    app: FastAPI, tenant: TenantKeys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[..., Any]:
    """Runs ``python -m aisearch.evals`` commands against the in-process app."""
    transport = httpx.ASGITransport(app=app, client=("203.0.113.50", 4321))

    async def seed() -> None:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as seeding:
            await h.index_documents(seeding, tenant.secret)

    asyncio.run(seed())
    monkeypatch.setattr(
        cli,
        "_open_http",
        lambda url, timeout: httpx.AsyncClient(transport=transport, base_url="http://test"),
    )
    monkeypatch.setenv("AISEARCH_SITE_KEY", tenant.secret)
    queries = h.write_queries(tmp_path / "queries.jsonl", h.QUERIES)

    def invoke(*args: str, queries_file: Path = queries) -> Any:
        return CliRunner().invoke(
            cli.app,
            ["run", "--core-url", "http://127.0.0.1:8000", "--queries", str(queries_file), *args],
        )

    return invoke


def write_targets(path: Path, recall_en: float) -> Path:
    path.write_text(
        json.dumps(
            {
                "status": "proposal",
                "hard_rules": {"citations_outside_retrieved": 0, "request_errors": 0},
                "locales": {
                    "en": {"recall_at_5": {"min": recall_en}, "mrr_at_10": {"min": 0.6}},
                    "fr": {"recall_at_5": {"min": 0.5}, "cost_per_answer_usd": {"max": None}},
                },
            }
        )
    )
    return path


def test_cli_gate_exits_one_on_a_miss_and_writes_the_report_and_junit(
    cli_env: Callable[..., Any], tmp_path: Path
) -> None:
    out, junit = tmp_path / "out" / "report.json", tmp_path / "junit.xml"
    result = cli_env(
        "--answers", "--gate", "--out", str(out), "--junit", str(junit),
        "--targets", str(write_targets(tmp_path / "t.json", recall_en=0.8)),
    )  # fmt: skip
    assert result.exit_code == 1, result.output
    report = json.loads(out.read_text())
    assert report["gate_enabled"] is True and report["targets"]["passed"] is False
    assert report["targets"]["failed"] == ["en.recall_at_5 = 0.75, target >= 0.8"]
    assert report["targets"]["no_target"] == ["fr.cost_per_answer_usd"]
    assert "FAIL en.recall_at_5" in result.output and "EN  rows" in result.output
    assert 'failures="1"' in junit.read_text()
    assert "aisk_" not in out.read_text() and "aisk_" not in result.output


def test_cli_gate_exits_zero_when_every_measured_metric_meets_its_target(
    cli_env: Callable[..., Any], tmp_path: Path
) -> None:
    out = tmp_path / "report.json"
    targets = write_targets(tmp_path / "t.json", recall_en=0.75)
    result = cli_env("--gate", "--out", str(out), "--targets", str(targets))
    assert result.exit_code == 0, result.output
    report = json.loads(out.read_text())
    assert report["targets"]["passed"] is True and report["options"]["answers"] is False
    assert report["targets"]["file"] == str(targets)


def test_cli_without_gate_reports_a_miss_but_exits_zero(
    cli_env: Callable[..., Any], tmp_path: Path
) -> None:
    targets = write_targets(tmp_path / "t.json", recall_en=0.99)
    result = cli_env("--out", str(tmp_path / "r.json"), "--targets", str(targets))
    assert result.exit_code == 0 and "FAIL en.recall_at_5" in result.output


def test_cli_refuses_bad_input_with_exit_two(
    cli_env: Callable[..., Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = ["--out", str(tmp_path / "r.json")]
    example = h.write_queries(
        tmp_path / "examples.jsonl",
        [
            {
                "qid": "EXAMPLE-001",
                "query": "EXAMPLE x",
                "locale": "en",
                "expected_behavior": "answer",
                "expected": [{"doc": "a:en", "grade": 3}],
                "source": "example",
                "example": True,
            }
        ],
    )
    skipped = cli_env(*out, queries_file=example)
    assert skipped.exit_code == 2 and "no row to evaluate" in skipped.output
    assert cli_env(*out, "--include-examples", queries_file=example).exit_code == 0
    gated = cli_env(*out, "--gate", "--include-examples", queries_file=example)
    assert gated.exit_code == 2 and "--gate cannot be combined" in gated.output

    invalid = tmp_path / "bad.jsonl"
    invalid.write_text('{"qid": "Q-001"}\n')
    bad = cli_env(*out, queries_file=invalid)
    assert bad.exit_code == 2 and "line 1" in bad.output

    (tmp_path / "r.json").unlink()  # written by the --include-examples run above
    monkeypatch.delenv("AISEARCH_SITE_KEY")
    missing = cli_env(*out)
    assert missing.exit_code == 2 and "AISEARCH_SITE_KEY is not set" in missing.output
    assert not (tmp_path / "r.json").exists()  # nothing is reported for a run that did not happen

    monkeypatch.setenv("AISEARCH_SITE_KEY", "aisk_x")
    args = ["--core-url", "http://qa.example.test", "--queries", str(example), *out]
    clear = CliRunner().invoke(cli.app, ["run", *args, "--include-examples"])
    assert clear.exit_code == 2 and "plain http" in clear.output


def test_cli_validate_command() -> None:
    result = CliRunner().invoke(cli.app, ["validate"])
    assert result.exit_code == 0 and "0 real" in result.output
