from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness.catalog import Catalog
from harness.config import BUILTIN_BLOCKS
from harness.contract import load_contract

ROOT = Path(__file__).resolve().parents[1]
# Tests use a frozen copy of the orders contract so contract writers can change the real one freely.
FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="session")
def catalog() -> Catalog:
    return Catalog(BUILTIN_BLOCKS)


@pytest.fixture(scope="session")
def orders_raw() -> dict[str, Any]:
    return yaml.safe_load((FIXTURES / "contracts" / "orders.yaml").read_text())


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


@pytest.fixture
def make_contract(tmp_path, orders_raw):
    """Write the orders contract with a patch applied (None deletes a key) and load it."""

    def factory(patch: dict[str, Any] | None = None, name: str = "orders"):
        raw = _merge(orders_raw, patch or {})
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(raw, sort_keys=False))
        return load_contract(path)

    return factory


@pytest.fixture
def make_raw(orders_raw):
    def factory(patch: dict[str, Any] | None = None) -> dict[str, Any]:
        return _merge(orders_raw, patch or {})

    return factory
