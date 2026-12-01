"""Deterministic synthetic data generated from a contract, for test-environment runs.

Every key gets one or more change events with increasing ``sequence_by`` values, so SCD and CDC
behaviour is exercised; allowed values and nullability follow the contract.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.contract import Column, Contract

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def _value(col: Column, rng: random.Random, key_index: int, event_index: int, required: bool) -> Any:
    if col.allowed:
        return rng.choice(col.allowed)
    if not required and rng.random() < 0.05:
        return None
    t = col.type
    if t == "string":
        if col.pii:
            return f"person{key_index}@example.com"
        return f"{col.name}-{key_index:05d}"
    if t in ("int", "bigint"):
        return rng.randint(0, 10_000)
    if t == "double":
        return round(rng.uniform(0, 1000), 4)
    if t == "boolean":
        return rng.random() < 0.5
    if t == "date":
        return (_EPOCH + timedelta(days=key_index % 365)).date().isoformat()
    if t == "timestamp":
        return (_EPOCH + timedelta(minutes=key_index, seconds=event_index)).isoformat()
    if t.startswith("decimal"):
        scale = int(t.rstrip(")").split(",")[1])
        return float(Decimal(rng.randint(0, 10**6)).scaleb(-scale))
    raise ValueError(f"no generator for type {t}")


def generate_rows(contract: Contract, keys: int = 50, seed: int = 7) -> list[dict[str, Any]]:
    rng = random.Random(f"{contract.name}:{seed}")
    pk = set(contract.target.primary_keys)
    seq = contract.target.sequence_by
    # Valid sample data: never null where the schema or a quality.not_null rule forbids it.
    required = set(contract.not_null_columns())
    rows = []
    for k in range(keys):
        events = rng.randint(1, 3) if contract.target.cdc else 1
        for e in range(events):
            row = {}
            for col in contract.columns:
                if col.name in pk:
                    row[col.name] = f"{col.name}-{k:05d}" if col.type == "string" else k
                elif col.name == seq:
                    row[col.name] = (_EPOCH + timedelta(minutes=k, seconds=e)).isoformat()
                else:
                    row[col.name] = _value(col, rng, k, e, required=col.name in required)
            rows.append(row)
    return rows


def write_sample(contract: Contract, out_dir: str | Path, keys: int = 50, seed: int = 7) -> Path:
    """Write JSON lines to ``<out_dir>/<contract>/part-00000.json`` (the layout the test target reads)."""
    path = Path(out_dir) / contract.name / "part-00000.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = generate_rows(contract, keys=keys, seed=seed)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    return path
