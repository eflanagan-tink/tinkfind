"""The targets file (``docs/targets.json``) and the gate.

A target is ``{"min": x}`` (the metric must be at least x) or ``{"max": x}`` (at most x), per locale
and metric, with ``null`` for a target nobody has set. The gate fails on a measured metric that
misses its target and on a broken hard rule; a metric that was not measured is listed, never a
failure, and a metric without a target is listed as such.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from aisearch.evals.report import METRICS


class TargetsError(Exception):
    pass


def load_targets(path: Path) -> dict[str, Any]:
    """Read and check the shape of a targets file. Raises :class:`TargetsError`."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TargetsError(f"cannot read targets {path}: {exc}") from exc
    locales = data.get("locales")
    if not isinstance(locales, dict) or not locales:
        raise TargetsError("targets: 'locales' must be an object of locale to metric targets")
    for locale, metrics in locales.items():
        for name, spec in metrics.items():
            if name not in METRICS:
                raise TargetsError(f"targets: unknown metric {name!r} for {locale}")
            bounds = [k for k in ("min", "max") if k in spec]
            if len(bounds) != 1:
                raise TargetsError(f"targets: {locale}.{name} needs exactly one of min or max")
            value = spec[bounds[0]]
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int | float)
            ):
                raise TargetsError(f"targets: {locale}.{name}.{bounds[0]} must be a number or null")
    data.setdefault("status", "unknown")
    data.setdefault("hard_rules", {})
    return data


def _target_text(spec: dict[str, Any], unit: str) -> str:
    op = "min" if "min" in spec else "max"
    value = spec[op]
    if value is None:
        return "none set"
    shown = (
        f"{value:g} s" if unit == "seconds" else f"${value:g}" if unit == "usd" else f"{value:g}"
    )
    return f">= {shown}" if op == "min" else f"<= {shown}"


def evaluate(report: dict[str, Any], targets: dict[str, Any]) -> dict[str, Any]:
    """Compare the per-locale means with the targets. Returns the ``targets`` section of the
    report: every check, and the lists the gate and the summary use. The overall numbers are
    informational and never gated."""
    checks: list[dict[str, Any]] = []
    for locale, metrics in targets["locales"].items():
        scope = report["locales"].get(locale)
        for name, spec in metrics.items():
            op = "min" if "min" in spec else "max"
            wanted = spec[op]
            unit = METRICS[name]
            check: dict[str, Any] = {
                "locale": locale,
                "metric": name,
                "op": op,
                "target": wanted,
                "target_text": _target_text(spec, unit),
                "target_status": spec.get("status"),
                "value": None,
            }
            metric = scope["metrics"][name] if scope else None
            if wanted is None:
                check["status"] = "no_target"
            elif metric is None or not metric["measured"]:
                check["status"] = "not_measured"
                check["reason"] = "no rows for this locale" if metric is None else metric["reason"]
            else:
                value = metric["value"]
                check["value"] = value
                good = value >= wanted if op == "min" else value <= wanted
                check["status"] = "pass" if good else "fail"
            checks.append(check)

    rules = report["hard_rules"]
    limits = targets["hard_rules"]
    rule_checks: list[dict[str, Any]] = []
    answers_ran = report["options"]["answers"]
    for name, count, applies in (
        ("citations_outside_retrieved", rules["citations_outside_retrieved"], answers_ran),
        ("request_errors", rules["request_errors"], True),
    ):
        maximum = limits.get(name, 0)
        status = "not_measured" if not applies else "pass" if count <= maximum else "fail"
        rule_checks.append({"rule": name, "count": count, "max": maximum, "status": status})

    def label(c: dict[str, Any]) -> str:
        return f"{c['locale']}.{c['metric']}"

    failed = [
        f"{label(c)} = {c['value']:.4g}, target {c['target_text']}"
        for c in checks
        if c["status"] == "fail"
    ] + [
        f"hard rule {r['rule']}: {r['count']} (max {r['max']})"
        for r in rule_checks
        if r["status"] == "fail"
    ]
    return {
        "status": targets["status"],
        "checks": checks,
        "hard_rule_checks": rule_checks,
        "failed": failed,
        "not_measured": [label(c) for c in checks if c["status"] == "not_measured"]
        + [r["rule"] for r in rule_checks if r["status"] == "not_measured"],
        "no_target": [label(c) for c in checks if c["status"] == "no_target"],
        "passed": not failed,
    }


def junit_xml(section: dict[str, Any]) -> str:
    """JUnit XML for the Jenkins test report: one case per check and per hard rule. Failed checks
    fail, checks that were not measured or have no target are skipped."""
    cases: list[tuple[str, str, str, str]] = []  # classname, name, status, message
    for c in section["checks"]:
        message = (
            f"{c['value']:.4g}, target {c['target_text']}"
            if c["status"] == "fail"
            else c.get("reason") or c["status"]
        )
        cases.append((c["locale"], c["metric"], c["status"], message))
    for r in section["hard_rule_checks"]:
        cases.append(("hard_rules", r["rule"], r["status"], f"{r['count']} (max {r['max']})"))
    suite = ET.Element(
        "testsuite",
        name="aisearch-evals",
        tests=str(len(cases)),
        failures=str(sum(c[2] == "fail" for c in cases)),
        skipped=str(sum(c[2] in ("not_measured", "no_target") for c in cases)),
    )
    for classname, name, status, message in cases:
        case = ET.SubElement(suite, "testcase", classname=classname, name=name)
        if status == "fail":
            ET.SubElement(case, "failure", message=message)
        elif status in ("not_measured", "no_target"):
            ET.SubElement(case, "skipped", message=message)
    return ET.tostring(suite, encoding="unicode", xml_declaration=False)
