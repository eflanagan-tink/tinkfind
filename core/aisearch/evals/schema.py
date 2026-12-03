"""Load and validate the eval query file.

The repository has no JSON Schema library in its pinned set, and ``eval/queries.schema.json`` uses
a small, fixed subset of draft 2020-12. This module validates against that file itself (so the
schema stays the single source of truth) with a validator for exactly that subset. A keyword it does
not know raises, so a schema change that adds one cannot silently stop being enforced.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

_ANNOTATIONS = {"$schema", "$id", "title", "description"}
_KEYWORDS = _ANNOTATIONS | {
    "type", "enum", "const", "pattern", "format", "minLength", "maxLength", "minimum", "maximum",
    "minItems", "maxItems", "required", "properties", "additionalProperties", "items", "oneOf",
    "allOf", "if", "then", "else",
}  # fmt: skip


class QueryFileError(Exception):
    """The query file is unreadable or invalid. ``errors`` lists every problem found."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("\n".join(errors))
        self.errors = errors


def _is_type(value: Any, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    raise ValueError(f"unsupported schema type {name!r}")


def validate(instance: Any, schema: dict[str, Any], path: str = "") -> list[str]:
    """Errors of ``instance`` against ``schema``, each prefixed with the JSON path."""
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise ValueError(f"unsupported schema keyword(s) {sorted(unknown)} at {path or '/'}")
    where = path or "/"
    errors: list[str] = []
    if "type" in schema and not _is_type(instance, schema["type"]):
        return [f"{where}: expected {schema['type']}"]
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{where}: must be one of {schema['enum']}")
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{where}: must be {schema['const']!r}")
    if isinstance(instance, str):
        errors += _validate_string(instance, schema, where)
    if isinstance(instance, int) and not isinstance(instance, bool):
        if instance < schema.get("minimum", instance):
            errors.append(f"{where}: below {schema['minimum']}")
        if instance > schema.get("maximum", instance):
            errors.append(f"{where}: above {schema['maximum']}")
    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            errors.append(f"{where}: needs at least {schema['minItems']} item(s)")
        if len(instance) > schema.get("maxItems", len(instance)):
            errors.append(f"{where}: allows at most {schema['maxItems']} item(s)")
        if "items" in schema:
            for index, item in enumerate(instance):
                errors += validate(item, schema["items"], f"{path}/{index}")
    if isinstance(instance, dict):
        errors += [
            f"{where}: missing {k!r}" for k in schema.get("required", []) if k not in instance
        ]
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            errors += [f"{path}/{k}: not allowed" for k in instance if k not in properties]
        for key, subschema in properties.items():
            if key in instance:
                errors += validate(instance[key], subschema, f"{path}/{key}")
    if "oneOf" in schema:
        matches = sum(not validate(instance, option, path) for option in schema["oneOf"])
        if matches != 1:
            errors.append(f"{where}: must match exactly one alternative (matched {matches})")
    for option in schema.get("allOf", []):
        errors += validate(instance, option, path)
    if "if" in schema:
        branch = "else" if validate(instance, schema["if"], path) else "then"
        if branch in schema:
            errors += validate(instance, schema[branch], path)
    return errors


def _validate_string(value: str, schema: dict[str, Any], where: str) -> list[str]:
    errors: list[str] = []
    if "pattern" in schema and not re.search(schema["pattern"], value):
        errors.append(f"{where}: does not match {schema['pattern']}")
    if len(value) < schema.get("minLength", 0):
        errors.append(f"{where}: shorter than {schema['minLength']}")
    if len(value) > schema.get("maxLength", len(value)):
        errors.append(f"{where}: longer than {schema['maxLength']}")
    if schema.get("format") == "date":
        try:
            date.fromisoformat(value)
        except ValueError:
            errors.append(f"{where}: not a date (YYYY-MM-DD)")
    elif "format" in schema:
        raise ValueError(f"unsupported schema format {schema['format']!r}")
    return errors


@dataclass(frozen=True)
class Query:
    """One eval row, reduced to what the scorer needs. ``expected`` maps doc to its best grade."""

    qid: str
    query: str
    locale: str
    expected_behavior: str
    expected: dict[str, int]
    intent: str | None
    source: str | None
    example: bool

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Query:
        grades: dict[str, int] = {}
        for item in record["expected"]:
            grades[item["doc"]] = max(item["grade"], grades.get(item["doc"], 0))
        return cls(
            qid=record["qid"],
            query=record["query"],
            locale=record["locale"],
            expected_behavior=record["expected_behavior"],
            expected=grades,
            intent=record.get("intent"),
            source=record.get("source"),
            example=bool(record.get("example", False)),
        )


def load_queries(queries_path: Path, schema_path: Path) -> list[Query]:
    """Every row of the JSONL file, validated against the schema. Raises :class:`QueryFileError`
    with all problems (by line) when the file or the schema cannot be used."""
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        lines = queries_path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError) as exc:
        raise QueryFileError([f"cannot read {exc.__class__.__name__}: {exc}"]) from exc
    errors: list[str] = []
    queries: list[Query] = []
    seen: dict[str, int] = {}
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            errors.append(f"line {number}: not JSON ({exc})")
            continue
        problems = validate(record, schema)
        if problems:
            errors += [f"line {number}: {problem}" for problem in problems]
            continue
        if record["qid"] in seen:
            errors.append(f"line {number}: qid {record['qid']} repeats line {seen[record['qid']]}")
            continue
        seen[record["qid"]] = number
        queries.append(Query.from_record(record))
    if errors:
        raise QueryFileError(errors)
    return queries
