"""The app serves the operations of the committed contract (docs/api/openapi.yaml)."""

from __future__ import annotations

from pathlib import Path

import yaml
from fastapi import FastAPI

CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "api" / "openapi.yaml"
METHODS = {"get", "put", "post", "delete", "patch"}


def operations(spec: dict) -> dict[str, tuple[str, str]]:
    return {
        op["operationId"]: (method.upper(), path)
        for path, item in spec["paths"].items()
        for method, op in item.items()
        if method in METHODS
    }


def test_all_eight_operations_of_the_contract_are_registered(app: FastAPI) -> None:
    contract = operations(yaml.safe_load(CONTRACT.read_text()))
    served = operations(app.openapi())
    assert len(contract) == 8
    assert served == contract


def test_the_admin_api_is_not_part_of_the_public_contract(app: FastAPI) -> None:
    assert not any(path.startswith("/admin") for path in app.openapi()["paths"])
