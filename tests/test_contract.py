from __future__ import annotations

import pytest
import yaml

from harness.contract import ContractError, load_contract, parse_duration, parse_schedule
from tests.conftest import FIXTURES

PII_COLUMN_WITHOUT_MASK = [
    {"name": "order_id", "type": "string", "nullable": False},
    {"name": "customer_email", "type": "string", "pii": True},
    {"name": "updated_at", "type": "timestamp"},
]


def test_orders_contract_normalizes():
    c = load_contract(FIXTURES / "contracts" / "orders.yaml")
    assert c.name == "orders"
    assert c.source.kind == "files"  # inferred from the s3:// location
    assert c.target.scd_type == 2
    assert c.target.primary_keys == ("order_id",)
    assert c.quartz_cron == "0 0 * * * ?"
    assert c.freshness_seconds == 7200
    assert [col.name for col in c.pii_columns] == ["customer_email"]
    assert c.masks == {"keyed_hash"}
    assert c.quality_rules == {"not_null", "allowed"}
    assert c.post_check_rules == {"unique_current"}
    assert c.not_null_columns() == ["amount", "order_id", "updated_at"]


def test_freshness_defaults_to_schedule_interval(make_contract):
    c = make_contract({"freshness": None})
    assert c.freshness_seconds == 3600


@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        ({"schema": PII_COLUMN_WITHOUT_MASK, "quality": None}, "pii columns must declare a mask"),
        ({"target": {"primary_keys": ["missing"]}}, "column 'missing' is not in schema"),
        ({"target": {"scd": "type_1"}}, "unique_current only applies to scd type_2"),
        ({"target": {"scd": "none"}, "quality": None}, "cdc is true but scd is 'none'"),
        ({"schedule": "@daily", "freshness": "1h"}, "runs less often than freshness"),
        ({"privacy": None}, "contract has pii columns"),
        ({"source": {"location": None, "kind": "files"}}, "kind 'files' needs 'location' and 'format'"),
        ({"source": {"location": "ftp://nope", "format": "json"}}, "set 'kind' or a 'location'"),
        ({"source": {"kind": "saas", "location": None, "format": None}}, "needs 'system' and 'object'"),
        ({"freshness": "soon"}, "does not match"),
        ({"schedule": "every tuesday"}, "unsupported schedule"),
        ({"target": {"table": "orders"}}, "does not match"),
        ({"unknown_key": 1}, "Additional properties are not allowed"),
    ],
)
def test_invalid_contracts_report_the_problem(tmp_path, make_raw, patch, expected):
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(make_raw(patch)))
    with pytest.raises(ContractError) as excinfo:
        load_contract(path)
    assert any(expected in p for p in excinfo.value.problems), excinfo.value.problems


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("@hourly", ("0 0 * * * ?", 3600)),
        ("@daily", ("0 0 0 * * ?", 86400)),
        ("@every 15m", ("0 0/15 * * * ?", 900)),
        ("@every 2h", ("0 0 0/2 * * ?", 7200)),
        ("0 30 6 * * ?", ("0 30 6 * * ?", None)),
    ],
)
def test_parse_schedule(value, expected):
    assert parse_schedule(value) == expected


@pytest.mark.parametrize("value", ["@every 90s", "@every 7m 1s", "*/5 * * * *"])
def test_parse_schedule_rejects(value):
    with pytest.raises(ValueError):
        parse_schedule(value)


@pytest.mark.parametrize(("value", "seconds"), [("30s", 30), ("15m", 900), ("2h", 7200), ("1d", 86400)])
def test_parse_duration(value, seconds):
    assert parse_duration(value) == seconds
