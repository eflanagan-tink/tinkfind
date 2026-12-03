"""Eval harness units: metric functions with hand-computed cases, the query-file validator, the
SSE reader, 429 handling and the targets gate. No core is needed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from aisearch.evals import metrics as m
from aisearch.evals import targets as targeting
from aisearch.evals.client import CoreClient
from aisearch.evals.metrics import DocRef
from aisearch.evals.schema import QueryFileError, load_queries
from tests.eval_helpers import QUERIES, row, write_queries

REPO = Path(__file__).resolve().parents[2]
SCHEMA = REPO / "eval" / "queries.schema.json"


def ref(name: str) -> DocRef:
    return DocRef(f"{name}:en", f"https://x.test/en/{name}")


A, B, C, D, E, F = (ref(n) for n in "abcdef")

# --- relevance ---


def test_normalize_doc_makes_url_forms_comparable_and_leaves_ids_alone() -> None:
    assert m.normalize_doc("HTTPS://Example.TEST/en/x/#top") == "https://example.test/en/x"
    assert m.normalize_doc("https://example.test/en/x") == m.normalize_doc(
        "https://example.test/en/x/"
    )
    assert m.normalize_doc("https://example.test/en/x?a=1") != m.normalize_doc(
        "https://example.test/en/x"
    )
    assert m.normalize_doc("Chg.1:en") == "Chg.1:en"


def test_recall_hit_needs_grade_two_or_three_in_the_top_five() -> None:
    expected = m.expected_keys({"a:en": 1, "c:en": 2, "https://x.test/en/e": 3})
    assert m.recall_hit([A, B, C], expected) is True  # c has grade 2
    assert m.recall_hit([A, B, D], expected) is False  # a is only "related"
    assert m.recall_hit([B, D, F, A, E], expected) is True  # e, matched by URL, is rank 5
    assert m.recall_hit([B, D, F, A, A, E], expected) is False  # e would be rank 6


def test_reciprocal_rank_is_one_over_the_first_relevant_rank() -> None:
    expected = m.expected_keys({"c:en": 3, "d:en": 2})
    assert m.reciprocal_rank([C, A], expected) == 1.0
    assert m.reciprocal_rank([A, B, D, C], expected) == pytest.approx(1 / 3)
    assert m.reciprocal_rank([A, B], expected) == 0.0
    long = [ref(f"x{i}") for i in range(10)] + [C]  # first relevant at rank 11
    assert m.reciprocal_rank(long, expected, k=10) == 0.0
    assert m.reciprocal_rank(long, expected, k=11) == pytest.approx(1 / 11)


def test_grade_one_counts_for_neither_recall_nor_mrr() -> None:
    expected = m.expected_keys({"a:en": 1})
    assert not m.recall_hit([A], expected)
    assert m.reciprocal_rank([A], expected) == 0.0


def test_graded_recall_is_found_grades_over_all_grades() -> None:
    expected = m.expected_keys({"a:en": 3, "c:en": 2, "d:en": 1})  # total 6
    assert m.graded_recall([A, B, D], expected, k=5) == pytest.approx(4 / 6)
    assert m.graded_recall([B, E, F, A, D, C], expected, k=5) == pytest.approx(4 / 6)  # c is 6th
    assert m.graded_recall([B], expected) == 0.0
    assert m.graded_recall([A], m.expected_keys({"a:en": 0})) is None  # nothing to recall


def test_a_hit_matches_an_expected_id_or_its_url() -> None:
    expected = m.expected_keys({"https://x.test/en/a/": 3})
    assert m.grade_of(A, expected) == 3
    assert m.grade_of(B, expected) == 0


# --- percentile ---


def test_percentile_is_nearest_rank() -> None:
    assert m.percentile(list(range(1, 21)), 95) == 19  # ceil(0.95 * 20) = 19th value
    assert m.percentile([30, 10, 20], 95) == 30  # ceil(2.85) = 3
    assert m.percentile([4, 1, 3, 2], 50) == 2
    assert m.percentile([5], 95) == 5
    assert m.percentile([], 95) is None


# --- citations and answers ---


def test_citation_must_be_retrieved_and_expected_with_grade_one_or_more() -> None:
    retrieved = [A, B, C]
    expected = m.expected_keys({"a:en": 3, "c:en": 1, "https://x.test/en/f": 2})
    # a: retrieved and graded; b: retrieved, not expected; z: not retrieved (hard failure);
    # f: expected by URL but not retrieved (also a hard failure); a again counts once.
    z = ref("z")
    score = m.score_citations([A, B, z, F, A], retrieved, expected)
    assert (score.total, score.accurate) == (4, 1)
    assert score.outside_retrieved == (z.url, F.url)
    assert m.score_citations([C], retrieved, expected).accurate == 1  # grade 1 is acceptable


def test_a_citation_is_matched_to_the_retrieved_set_by_url_too() -> None:
    other_id = DocRef("renamed:en", A.url)
    score = m.score_citations([other_id], [A], m.expected_keys({A.url: 2}))
    assert (score.total, score.accurate, score.outside_retrieved) == (1, 1, ())


@pytest.mark.parametrize(
    ("degraded", "reason", "citations", "expected"),
    [
        (False, None, 2, "answered"),
        (False, None, 0, "declined"),  # the "no answer" sentence, or no hits at all
        (True, "llm_unavailable", 0, "llm_not_run"),
        (True, "budget_exceeded", 0, "llm_not_run"),
        (True, "llm_timeout", 0, "fallback"),
        (True, "output_rejected", 0, "fallback"),
    ],
)
def test_classify_answer(degraded: bool, reason: str | None, citations: int, expected: str) -> None:
    assert m.classify_answer(degraded=degraded, reason=reason, citations=citations) == expected


# --- the query file ---


def test_the_committed_example_file_is_valid() -> None:
    rows = load_queries(REPO / "eval" / "queries.jsonl", SCHEMA)
    assert rows and all(q.example for q in rows)


def test_a_valid_file_loads_with_the_best_grade_per_document(tmp_path: Path) -> None:
    duplicate = row("Q-050", "x", "en", {"a:en": 1}) | {
        "expected": [{"doc": "a:en", "grade": 1}, {"doc": "a:en", "grade": 3}]
    }
    loaded = load_queries(write_queries(tmp_path / "q.jsonl", [*QUERIES, duplicate]), SCHEMA)
    assert len(loaded) == len(QUERIES) + 1
    assert loaded[-1].expected == {"a:en": 3}


@pytest.mark.parametrize(
    ("record", "fragment"),
    [
        (row("Q-001", "x", "en", {"a:en": 3}) | {"locale": "de"}, "/locale"),
        (row("Q-001", "x", "en", {"a:en": 4}), "grade"),
        (row("Q-001", "x", "en", {"a:en": 3}) | {"expected_behavior": "refuse"}, "/expected"),
        (row("Q-001", "x", "en", {}) | {"expected_behavior": "answer"}, "/expected"),
        (row("EXAMPLE-001", "x", "en", {"a:en": 3}), "qid"),
        (row("Q-001", "x", "en", {"a:en": 3}) | {"example": True}, "source"),
        (row("Q-001", "x", "en", {"not an id": 3}), "doc"),
        (row("Q-001", "x", "en", {"a:en": 3}) | {"surprise": 1}, "not allowed"),
    ],
)
def test_invalid_rows_are_rejected_with_the_line(
    tmp_path: Path, record: dict, fragment: str
) -> None:
    path = write_queries(tmp_path / "q.jsonl", [record])
    with pytest.raises(QueryFileError) as raised:
        load_queries(path, SCHEMA)
    assert any(error.startswith("line 1:") and fragment in error for error in raised.value.errors)


def test_missing_real_row_fields_a_bad_json_line_and_a_repeated_qid(tmp_path: Path) -> None:
    incomplete = {k: v for k, v in QUERIES[0].items() if k not in ("pii_review", "labelled_by")}
    path = tmp_path / "q.jsonl"
    path.write_text(
        json.dumps(incomplete)
        + "\n{not json\n"
        + json.dumps(QUERIES[1])
        + "\n"
        + json.dumps(QUERIES[1])
        + "\n"
    )
    with pytest.raises(QueryFileError) as raised:
        load_queries(path, SCHEMA)
    text = "\n".join(raised.value.errors)
    assert "line 1" in text and "pii_review" in text and "labelled_by" in text
    assert "line 2: not JSON" in text
    assert "line 4: qid Q-002 repeats line 3" in text


# --- the client ---


def stream_client(handler: Any) -> CoreClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://core.test")
    return CoreClient(http, "aisk_secret", end_user_ip=lambda i: f"198.51.100.{i + 1}")


SSE = (
    'event: results\ndata: {"degraded":false,"hits":[{"id":"a:en","url":"https://x.test/en/a"}]}\n\n'
    ": keepalive\n\n"
    'event: group\ndata: {"position":1,"title":"t","hit_ids":["a:en"]}\n\n'
    'event: summary.delta\ndata: {"text":"Hi [1]."}\n\n'
    'event: citation\ndata: {"marker":1,"id":"a:en","url":"https://x.test/en/a","title":"A"}\n\n'
    'event: done\ndata: {"degraded":false,"reason":null}\n\n'
)


async def test_answer_stream_is_parsed_and_the_key_goes_in_the_bearer_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=SSE, headers={"content-type": "text/event-stream"})

    outcome = await stream_client(handler).answer("q", "en", 3)
    assert outcome.ok and not outcome.degraded
    assert [h.id for h in outcome.hits] == ["a:en"] and [c.id for c in outcome.citations] == [
        "a:en"
    ]
    assert (outcome.groups, outcome.summary_deltas) == (1, 1)
    assert outcome.first_token_s is not None and outcome.first_token_s <= outcome.total_s
    assert seen[0].headers["authorization"] == "Bearer aisk_secret"
    assert seen[0].headers["x-end-user-ip"] == "198.51.100.4"


async def test_stream_without_done_and_error_event_are_failures() -> None:
    cut = SSE.split("event: done")[0]
    failed = await stream_client(lambda r: httpx.Response(200, text=cut)).answer("q", "en", 0)
    assert not failed.ok and failed.error == "stream ended without done"
    err = 'event: error\ndata: {"type":"urn:x:internal-error","status":500}\n\n'
    errored = await stream_client(lambda r: httpx.Response(200, text=err)).answer("q", "en", 0)
    assert not errored.ok and "internal-error" in (errored.error or "")


async def test_a_429_is_retried_after_retry_after_and_then_gives_up() -> None:
    calls = 0
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(429, headers={"Retry-After": "7"}, json={"type": "urn:x:rate"})
        return httpx.Response(200, json={"hits": [{"id": "a:en", "url": "https://x.test/en/a"}]})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://core.test")
    client = CoreClient(http, "k", sleep=fake_sleep, max_retry_wait=5)
    outcome = await client.search("q", "en", 0)
    assert outcome.ok and calls == 3 and sleeps == [5, 5]  # capped at max_retry_wait

    always = CoreClient(
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, json={"type": "urn:x:rate"})
            ),
            base_url="http://core.test",
        ),
        "k",
        sleep=fake_sleep,
        max_retries=2,
    )
    refused = await always.search("q", "en", 0)
    assert not refused.ok and refused.error == "HTTP 429 urn:x:rate"


async def test_cost_total_sums_the_counter_and_is_none_when_metrics_are_unreadable() -> None:
    body = (
        "# TYPE aisearch_llm_cost_usd counter\n"
        'aisearch_llm_cost_usd_total{tenant="a"} 0.25\n'
        'aisearch_llm_cost_usd_total{tenant="b"} 0.5\n'
        'aisearch_llm_tokens_total{tenant="a",kind="input"} 99\n'
    )
    assert await stream_client(lambda r: httpx.Response(200, text=body)).cost_total() == 0.75
    assert await stream_client(lambda r: httpx.Response(200, text="")).cost_total() == 0.0
    assert await stream_client(lambda r: httpx.Response(403)).cost_total() is None


# --- targets and gate ---


def metric(value: float | None, unit: str = "ratio", reason: str | None = None) -> dict[str, Any]:
    return {"unit": unit, "measured": value is not None, "value": value, "reason": reason}


def fake_report(**metrics: float | None) -> dict[str, Any]:
    full = {name: metric(None, reason="x") for name in targeting.METRICS}
    full |= {name: metric(value) for name, value in metrics.items()}
    return {
        "locales": {"fr": {"metrics": full}},
        "hard_rules": {"citations_outside_retrieved": 0, "request_errors": 0},
        "options": {"answers": True},
    }


def test_the_committed_targets_are_the_proposals_of_docs_targets_md() -> None:
    data = targeting.load_targets(REPO / "docs" / "targets.json")
    assert data["status"] == "proposal"
    fr, en = data["locales"]["fr"], data["locales"]["en"]
    assert (fr["recall_at_5"]["min"], en["recall_at_5"]["min"]) == (0.80, 0.85)
    assert (fr["mrr_at_10"]["min"], en["mrr_at_10"]["min"]) == (0.60, 0.65)
    assert fr["citation_accuracy"]["min"] == en["citation_accuracy"]["min"] == 0.95
    assert fr["refusal_correctness"]["min"] == 0.90
    assert fr["search_p95_seconds"]["max"] == 1.0
    assert fr["answer_first_token_p95_seconds"]["max"] == 3.0
    assert fr["answer_total_p95_seconds"]["max"] == 12.0
    assert fr["cost_per_answer_usd"]["max"] is None  # no median exists yet


def test_gate_fails_on_a_measured_miss_and_lists_what_it_did_not_measure() -> None:
    targets = {
        "status": "proposal",
        "hard_rules": {},
        "locales": {
            "fr": {
                "recall_at_5": {"min": 0.8},
                "mrr_at_10": {"min": 0.6},
                "search_p95_seconds": {"max": 1.0},
                "citation_accuracy": {"min": 0.95},
                "cost_per_answer_usd": {"max": None},
            },
            "en": {"recall_at_5": {"min": 0.85}},
        },
    }
    section = targeting.evaluate(
        fake_report(recall_at_5=0.79, mrr_at_10=0.6, search_p95_seconds=1.2), targets
    )
    status = {(c["locale"], c["metric"]): c["status"] for c in section["checks"]}
    assert status == {
        ("fr", "recall_at_5"): "fail",
        ("fr", "mrr_at_10"): "pass",  # equal to the target passes
        ("fr", "search_p95_seconds"): "fail",
        ("fr", "citation_accuracy"): "not_measured",
        ("fr", "cost_per_answer_usd"): "no_target",
        ("en", "recall_at_5"): "not_measured",  # no rows for this locale
    }
    assert not section["passed"] and len(section["failed"]) == 2
    assert section["not_measured"] == ["fr.citation_accuracy", "en.recall_at_5"]
    assert section["no_target"] == ["fr.cost_per_answer_usd"]


def test_gate_passes_when_everything_measured_meets_its_target_and_junit_lists_skips() -> None:
    targets = {
        "status": "proposal",
        "hard_rules": {},
        "locales": {"fr": {"recall_at_5": {"min": 0.8}, "citation_accuracy": {"min": 0.95}}},
    }
    section = targeting.evaluate(fake_report(recall_at_5=0.9), targets)
    assert section["passed"] and section["not_measured"] == ["fr.citation_accuracy"]
    xml = targeting.junit_xml(section)
    assert 'tests="4"' in xml and 'failures="0"' in xml and 'skipped="1"' in xml


def test_a_hard_rule_breach_fails_the_gate_whatever_the_percentages() -> None:
    report = fake_report(citation_accuracy=1.0)
    report["hard_rules"]["citations_outside_retrieved"] = 1
    targets = {
        "status": "proposal",
        "hard_rules": {},
        "locales": {"fr": {"citation_accuracy": {"min": 0.95}}},
    }
    section = targeting.evaluate(report, targets)
    assert not section["passed"]
    assert section["failed"] == ["hard rule citations_outside_retrieved: 1 (max 0)"]
    assert 'failures="1"' in targeting.junit_xml(section)
    report["options"]["answers"] = False  # no answers were run: the rule was not measured
    assert targeting.evaluate(report, targets)["passed"]


def test_targets_file_shape_is_checked(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    for bad in (
        {"locales": {}},
        {"locales": {"fr": {"nonsense": {"min": 1}}}},
        {"locales": {"fr": {"recall_at_5": {"min": 1, "max": 2}}}},
        {"locales": {"fr": {"recall_at_5": {"min": "high"}}}},
    ):
        path.write_text(json.dumps(bad))
        with pytest.raises(targeting.TargetsError):
            targeting.load_targets(path)
