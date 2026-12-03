"""``ops/`` (Grafana dashboard, alert rules) must parse and may only use metrics the core exports.
Grafana and Prometheus are not run here, so this is what keeps a renamed metric or label from
turning a panel into an empty one or an alert into one that can never fire."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from aisearch.metrics import Metrics

OPS = Path(__file__).resolve().parents[2] / "ops"
SELECTOR = re.compile(r"\b(aisearch_[a-z0-9_]+)(?:\{([^}]*)\})?")
LABEL = re.compile(r'([A-Za-z_]\w*)\s*(?:=~|!~|!=|=)\s*"')
RECORDED = re.compile(r"\baisearch:[a-z0-9_:]+")


def exported() -> dict[str, set[str]]:
    """Every series name the registry can expose, with the label names of its samples."""
    metrics = Metrics()
    metrics.observe("GET", "/x", 200, 0.1)
    metrics.record_query("search", "fr", 0)
    metrics.set_dependency("index", True)
    metrics.record_answer(
        tenant="t",
        degraded_reason=None,
        tokens_in=1,
        tokens_out=1,
        cache_read_tokens=1,
        cache_write_tokens=1,
        cost_usd=0.1,
        first_token_seconds=0.1,
    )
    series: dict[str, set[str]] = {}
    for family in metrics.registry.collect():
        for sample in family.samples:
            series.setdefault(sample.name, set()).update(sample.labels)
    return series


def load_dashboard() -> dict:
    return json.loads((OPS / "grafana" / "aisearch-dashboard.json").read_text())


def load_rules() -> dict:
    return yaml.safe_load((OPS / "alerts" / "aisearch-rules.yml").read_text())


def check_expr(expr: str, series: dict[str, set[str]], recorded: set[str]) -> None:
    assert expr.count("(") == expr.count(")"), expr
    for name in RECORDED.findall(expr):
        assert name in recorded, f"{name} is not a recording rule"
    for name, selector in SELECTOR.findall(expr):
        assert name in series, f"{name} is not exported by /metrics"
        for label in LABEL.findall(selector):
            assert label in series[name], f"{name} has no label {label}"


def test_dashboard_parses_and_uses_a_datasource_variable() -> None:
    dashboard = load_dashboard()
    variables = {v["name"]: v for v in dashboard["templating"]["list"]}
    assert variables["datasource"]["type"] == "datasource"
    assert variables["datasource"]["query"] == "prometheus"
    ids = [p["id"] for p in dashboard["panels"]]
    assert len(ids) == len(set(ids))
    for panel in dashboard["panels"]:
        if panel["type"] == "row":
            continue
        assert panel["datasource"]["uid"] == "${datasource}"
        assert panel["targets"], panel["title"]
        for target in panel["targets"]:
            assert target["datasource"]["uid"] == "${datasource}"


def test_dashboard_queries_use_only_exported_metrics_and_labels() -> None:
    series = exported()
    dashboard = load_dashboard()
    exprs = [t["expr"] for p in dashboard["panels"] for t in p.get("targets", [])]
    exprs += [v["definition"] for v in dashboard["templating"]["list"] if "definition" in v]
    assert len(exprs) >= 15
    for expr in exprs:
        check_expr(expr, series, recorded=set())


def test_alert_rules_parse_and_use_only_exported_metrics_and_labels() -> None:
    series = exported()
    groups = load_rules()["groups"]
    recorded = {r["record"] for g in groups for r in g["rules"] if "record" in r}
    alerts = [r for g in groups for r in g["rules"] if "alert" in r]
    for rule in (r for g in groups for r in g["rules"]):
        check_expr(rule["expr"], series, recorded)
    for alert in alerts:
        assert alert["labels"]["severity"] in {"warning", "critical"}
        assert alert["annotations"]["summary"]
        assert "for" in alert, alert["alert"]
    names = {a["alert"] for a in alerts}
    assert len(names) == len(alerts)
    assert {
        "AISearchCostBurnHigh",
        "AISearchErrorRateHigh",
        "AISearchSearchLatencyP95High",
        "AISearchElasticsearchDown",
        "AISearchLLMUnavailable",
    } <= names


@pytest.mark.parametrize("name", ["AISearchCostBurnHigh", "AISearchCostBurnTotalHigh"])
def test_cost_alert_is_twice_the_seven_day_hourly_average_over_one_hour(name: str) -> None:
    rule = next(r for g in load_rules()["groups"] for r in g["rules"] if r.get("alert") == name)
    assert "2 * aisearch:llm_cost_usd:avg_hourly_7d" in rule["expr"]
    groups = load_rules()["groups"]
    recording = {r["record"]: r["expr"] for g in groups for r in g["rules"] if "record" in r}
    for expr in recording.values():
        assert "[1h]" in expr or ("[7d] offset 1h" in expr and "/ 168" in expr)
