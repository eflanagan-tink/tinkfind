"""Score the raw outcomes of a run into the Phase 0 metrics, per locale and overall.

Every metric is computed per repeat, then reported as the mean over repeats with the spread
(min and max) (README: judge against targets on the mean). A metric the run could not measure is
``measured: false`` with a reason and a ``null`` value; the gate never fails on it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from aisearch.db import utcnow
from aisearch.evals import HARNESS_VERSION
from aisearch.evals.client import AnswerOutcome
from aisearch.evals.metrics import (
    classify_answer,
    expected_keys,
    first_relevant_rank,
    graded_recall,
    mean,
    percentile,
    ratio,
    recall_hit,
    reciprocal_rank,
    score_citations,
)
from aisearch.evals.runner import SEARCH_DEPTH, RowResult, Run, llm_called
from aisearch.evals.schema import Query
from aisearch.models import SUPPORTED_LOCALES

# name -> unit. The order is the order of the printed table.
METRICS: dict[str, str] = {
    "recall_at_5": "ratio",
    "graded_recall_at_5": "ratio",
    "mrr_at_10": "ratio",
    "citation_accuracy": "ratio",
    "refusal_correctness": "ratio",
    "over_refusal_rate": "ratio",
    "search_p95_seconds": "seconds",
    "answer_first_token_p95_seconds": "seconds",
    "answer_total_p95_seconds": "seconds",
    "cost_per_answer_usd": "usd",
    "cost_per_answer_p95_usd": "usd",
}


@dataclass(frozen=True)
class MetricResult:
    value: float | None
    n: int = 0
    reason: str | None = None


def _missing(reason: str) -> MetricResult:
    return MetricResult(None, 0, reason)


def _answer_class(answer: AnswerOutcome) -> str:
    return classify_answer(
        degraded=answer.degraded,
        reason=answer.reason,
        citations=len({c.id for c in answer.citations}),
    )


def score_rows(rows: list[RowResult], *, answers: bool) -> dict[str, MetricResult]:
    """All metrics for the rows of one locale (or all rows) in one repeat."""
    out: dict[str, MetricResult] = {}
    answer_rows = [r for r in rows if r.query.expected_behavior == "answer"]

    if answer_rows:
        # A failed search counts as a miss: the run must not look better because the core erred.
        rankings = [(r.search.hits if r.search.ok else []) for r in answer_rows]
        grades = [expected_keys(r.query.expected) for r in answer_rows]
        pairs = list(zip(rankings, grades, strict=True))
        n = len(pairs)
        out["recall_at_5"] = MetricResult(sum(recall_hit(rk, ex, 5) for rk, ex in pairs) / n, n)
        out["mrr_at_10"] = MetricResult(
            sum(reciprocal_rank(rk, ex, SEARCH_DEPTH) for rk, ex in pairs) / n, n
        )
        graded = [g for rk, ex in pairs if (g := graded_recall(rk, ex, 5)) is not None]
        out["graded_recall_at_5"] = MetricResult(mean(graded), len(graded))
    else:
        for name in ("recall_at_5", "mrr_at_10", "graded_recall_at_5"):
            out[name] = _missing("no answer rows")
    latencies = [r.search.latency_s for r in rows if r.search.ok]
    out["search_p95_seconds"] = MetricResult(percentile(latencies, 95), len(latencies))
    if not latencies:
        out["search_p95_seconds"] = _missing("no successful search")

    if not answers:
        for name in METRICS:
            out.setdefault(name, _missing("run without --answers"))
        return out
    out.update(_score_answers(rows))
    return out


def _score_answers(rows: list[RowResult]) -> dict[str, MetricResult]:
    out: dict[str, MetricResult] = {}
    done = [r for r in rows if r.answer is not None and r.answer.ok]
    classes = {id(r): _answer_class(r.answer) for r in done if r.answer}
    ran = [r for r in done if classes[id(r)] != "llm_not_run"]
    why = "no successful answer" if not done else "the LLM did not run (every answer degraded)"

    # Citation accuracy: over every cited URL of the answered rows (README: answer rows).
    total = accurate = 0
    for r in done:
        if r.query.expected_behavior == "answer" and r.answer and not r.answer.degraded:
            score = score_citations(
                r.answer.citations, r.answer.hits, expected_keys(r.query.expected)
            )
            total += score.total
            accurate += score.accurate
    out["citation_accuracy"] = (
        MetricResult(accurate / total, total)
        if total
        else _missing(why if not ran else "no citation")
    )

    refuse = [r for r in ran if r.query.expected_behavior == "refuse"]
    right = sum(classes[id(r)] in ("declined", "fallback") for r in refuse)
    out["refusal_correctness"] = (
        MetricResult(right / len(refuse), len(refuse))
        if refuse
        else _missing(why if not ran else "no refuse row reached the LLM stage")
    )
    answered = [r for r in ran if r.query.expected_behavior == "answer"]
    over = ratio(sum(classes[id(r)] == "declined" for r in answered), len(answered))
    out["over_refusal_rate"] = (
        MetricResult(over, len(answered)) if over is not None else _missing(why)
    )

    # Latency: only answers where the LLM produced output and was not degraded afterwards.
    streamed = [
        r.answer
        for r in done
        if r.answer and not r.answer.degraded and r.answer.first_token_s is not None
    ]
    first = [a.first_token_s for a in streamed if a.first_token_s is not None]
    totals = [a.total_s for a in streamed]
    for name, values in (
        ("answer_first_token_p95_seconds", first),
        ("answer_total_p95_seconds", totals),
    ):
        p95 = percentile(values, 95)
        out[name] = MetricResult(p95, len(values)) if p95 is not None else _missing(why)

    # Cost: the change of the core's cost counter around each answer, answer rows where the LLM ran.
    costs = [r.answer_cost_usd for r in answered if llm_called(r) and r.answer_cost_usd is not None]
    if not costs:
        reason = "/metrics not readable or the LLM did not run"
        out["cost_per_answer_usd"] = _missing(reason)
        out["cost_per_answer_p95_usd"] = _missing(reason)
    elif sum(costs) <= 0:
        reason = "the core reported no cost (provider without usage)"
        out["cost_per_answer_usd"] = _missing(reason)
        out["cost_per_answer_p95_usd"] = _missing(reason)
    else:
        out["cost_per_answer_usd"] = MetricResult(mean(costs), len(costs))
        out["cost_per_answer_p95_usd"] = MetricResult(percentile(costs, 95), len(costs))
    return out


def _combine(per_repeat: list[dict[str, MetricResult]]) -> dict[str, dict[str, Any]]:
    combined: dict[str, dict[str, Any]] = {}
    for name, unit in METRICS.items():
        results = [rep[name] for rep in per_repeat]
        values = [r.value for r in results if r.value is not None]
        reasons = [r.reason for r in results if r.reason]
        combined[name] = {
            "unit": unit,
            "measured": bool(values),
            "value": mean(values),
            "min": min(values) if values else None,
            "max": max(values) if values else None,
            "runs": len(values),
            "n": results[0].n if results else 0,
            "reason": None if values else (reasons[0] if reasons else "no data"),
        }
    return combined


def _row_record(row: RowResult, repeat: int) -> dict[str, Any]:
    query = row.query
    expected = expected_keys(query.expected)
    record: dict[str, Any] = {
        "qid": query.qid,
        "repeat": repeat + 1,
        "locale": query.locale,
        "expected_behavior": query.expected_behavior,
        "search": {
            "ok": row.search.ok,
            "latency_s": round(row.search.latency_s, 4),
            "first_relevant_rank": first_relevant_rank(row.search.hits, expected, SEARCH_DEPTH),
            "error": row.search.error,
        },
    }
    answer = row.answer
    if answer is not None:
        record["answer"] = {
            "ok": answer.ok,
            "outcome": _answer_class(answer) if answer.ok else None,
            "degraded": answer.degraded,
            "reason": answer.reason,
            "first_token_s": None
            if answer.first_token_s is None
            else round(answer.first_token_s, 4),
            "total_s": round(answer.total_s, 4),
            "citations": [c.id for c in answer.citations],
            "cost_usd": row.answer_cost_usd,
            "error": answer.error,
        }
    return record


def build_report(
    run: Run,
    queries: list[Query],
    *,
    core_url: str,
    queries_file: str,
    answers: bool,
    include_examples: bool,
    skipped_examples: int,
) -> dict[str, Any]:
    """The JSON report, without the targets section (added by the caller)."""
    present = [loc for loc in SUPPORTED_LOCALES if any(q.locale == loc for q in queries)]
    scopes: dict[str, list[list[RowResult]]] = {
        loc: [[r for r in rows if r.query.locale == loc] for rows in run.repeats] for loc in present
    }
    locales = {
        loc: {
            "rows": dict(Counter(q.expected_behavior for q in queries if q.locale == loc)),
            "metrics": _combine([score_rows(rows, answers=answers) for rows in repeats]),
        }
        for loc, repeats in scopes.items()
    }
    overall = _combine([score_rows(rows, answers=answers) for rows in run.repeats])

    errors: list[dict[str, Any]] = []
    outside: set[tuple[str, str, str]] = set()
    reasons: Counter[str] = Counter()
    for index, rows in enumerate(run.repeats):
        for row in rows:
            if not row.search.ok:
                errors.append(
                    {
                        "qid": row.query.qid,
                        "repeat": index + 1,
                        "endpoint": "search",
                        "error": row.search.error,
                    }
                )
            answer = row.answer
            if answer is None:
                continue
            if not answer.ok:
                errors.append(
                    {
                        "qid": row.query.qid,
                        "repeat": index + 1,
                        "endpoint": "answer",
                        "error": answer.error,
                    }
                )
                continue
            reasons[answer.reason or "none"] += 1
            if not answer.degraded:
                expected = expected_keys(row.query.expected)
                for url in score_citations(
                    answer.citations, answer.hits, expected
                ).outside_retrieved:
                    outside.add((row.query.qid, row.query.locale, url))

    sources = Counter(q.source or "unknown" for q in queries)
    return {
        "harness_version": HARNESS_VERSION,
        "generated_at": utcnow().isoformat(timespec="seconds"),
        "core_url": core_url,
        "core_health": run.health,
        "queries_file": queries_file,
        "options": {
            "answers": answers,
            "include_examples": include_examples,
            "repeats": len(run.repeats),
            "search_depth": SEARCH_DEPTH,
            "measurement_point": "harness HTTP client; rows run sequentially",
        },
        "dataset": {
            "rows_evaluated": len(queries),
            "example_rows_skipped": skipped_examples,
            "example_rows_included": include_examples,
            "by_source": dict(sources),
        },
        "locales": locales,
        "overall": {"informational": True, "metrics": overall},
        "answer_outcomes": dict(reasons) if answers else None,
        "hard_rules": {
            "citations_outside_retrieved": len(outside),
            "citations_outside_retrieved_detail": [
                {"qid": qid, "locale": loc, "url": url} for qid, loc, url in sorted(outside)
            ],
            "request_errors": len(errors),
        },
        "errors": errors,
        "rows": [_row_record(r, i) for i, rows in enumerate(run.repeats) for r in rows],
    }


def _fmt(metric: dict[str, Any], key: str = "value") -> str:
    value = metric[key]
    if value is None:
        return "not measured"
    if metric["unit"] == "seconds":
        return f"{value:.3f} s"
    if metric["unit"] == "usd":
        return f"${value:.5f}"
    return f"{value:.3f}"


def render_summary(report: dict[str, Any]) -> str:
    """The human-readable summary: a header, then one table per locale and the overall table."""
    checks = {(c["locale"], c["metric"]): c for c in report.get("targets", {}).get("checks", [])}
    ds, opts = report["dataset"], report["options"]
    lines = [
        f"AI Search eval  core={report['core_url']}  rows={ds['rows_evaluated']}  "
        f"repeats={opts['repeats']}  answers={'yes' if opts['answers'] else 'no'}",
        "sources: " + ", ".join(f"{k}={v}" for k, v in sorted(ds["by_source"].items())),
    ]
    if ds["example_rows_included"]:
        lines.append("WARNING: example rows included; the numbers below mean nothing.")
    if ds["by_source"].get("synthetic") and not ds["by_source"].get("search_log"):
        lines.append("note: queries are synthetic (written from content), not real traffic.")
    health = report.get("core_health")
    if health:
        lines.append(
            f"core health: {health['status']} (index {health['index']}, llm {health['llm']})"
        )
    for locale, scope in [*report["locales"].items(), ("overall", report["overall"])]:
        title = "OVERALL (informational)" if locale == "overall" else locale.upper()
        rows = scope.get("rows")
        lines += ["", title + (f"  rows: {rows}" if rows else "")]
        table = [("metric", "value", "min..max", "n", "target", "status")]
        for name, metric in scope["metrics"].items():
            check = checks.get((locale, name))
            if metric["measured"]:
                spread = (
                    f"{_fmt(metric, 'min')}..{_fmt(metric, 'max')}" if metric["runs"] > 1 else "-"
                )
                value = _fmt(metric)
            else:
                spread, value = "-", "not measured"
            table.append(
                (
                    name,
                    value,
                    spread,
                    str(metric["n"]) if metric["measured"] else "-",
                    check["target_text"] if check else "-",
                    check["status"]
                    if check
                    else ("" if metric["measured"] else metric["reason"] or ""),
                )
            )
        widths = [max(len(row[i]) for row in table) for i in range(6)]
        for row in table:
            lines.append(
                "  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
            )
    rules = report["hard_rules"]
    lines += [
        "",
        "hard rules: cited URLs outside the retrieved set = "
        f"{rules['citations_outside_retrieved']}, "
        f"request errors = {rules['request_errors']}",
    ]
    if report.get("answer_outcomes"):
        lines.append(
            "answer degraded reasons: "
            + ", ".join(f"{k}={v}" for k, v in sorted(report["answer_outcomes"].items()))
        )
    gate = report.get("targets")
    if gate:
        lines.append(
            f"targets ({gate['status']}): failed={len(gate['failed'])} "
            f"not measured={len(gate['not_measured'])} no target={len(gate['no_target'])}"
        )
        for entry in gate["failed"]:
            lines.append(f"  FAIL {entry}")
        if gate["not_measured"]:
            lines.append("  not measured: " + ", ".join(gate["not_measured"]))
    return "\n".join(lines)
