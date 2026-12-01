from __future__ import annotations

import ast

import pytest
import yaml

from harness.planners.rules import plan_with_rules
from harness.render import (
    RenderError,
    Unit,
    build_expectations,
    build_test_run_commands,
    compute_job_cron,
    render_bundle,
)
from tests.test_planning import SALESFORCE, ZEROBUS


def _render(contract, catalog):
    plan = plan_with_rules(contract, catalog)
    return render_bundle([Unit(contract, plan)], catalog), plan


def _job_tasks(files, name):
    resources = yaml.safe_load(files[f"resources/{name}.yml"])["resources"]
    return resources, {t["task_key"]: t for t in resources["jobs"][f"{name}_job"]["tasks"]}


def test_orders_bundle_shape(make_contract, catalog):
    files, _ = _render(make_contract(), catalog)
    assert sorted(files) == [
        "databricks.yml",
        "resources/orders.yml",
        "src/orders/governance.py",
        "src/orders/pipeline.py",
        "src/orders/post_checks.py",
    ]
    for path, content in files.items():
        if path.endswith(".py"):
            ast.parse(content)

    resources, tasks = _job_tasks(files, "orders")
    assert list(tasks) == ["pipeline", "governance", "post_checks"]
    assert tasks["post_checks"]["depends_on"] == [{"task_key": "pipeline"}]
    job = resources["jobs"]["orders_job"]
    assert job["schedule"]["quartz_cron_expression"] == "0 0 * * * ?"
    assert resources["pipelines"]["orders_pipeline"]["continuous"] is False

    pipeline = files["src/orders/pipeline.py"]
    assert 'keyed_hash(F.col("customer_email").cast("string")).alias("customer_email")' in pipeline
    assert "stored_as_scd_type=2" in pipeline
    assert "@dp.expect_all_or_fail(EXPECTATIONS)" in pipeline
    assert 'readStream.format("cloudFiles")' in pipeline

    bundle = yaml.safe_load(files["databricks.yml"])
    assert bundle["targets"]["prod"]["variables"]["catalog"] == "catalog"
    assert sorted(bundle["targets"]["test"]["resources"]["schemas"]) == ["bronze", "silver"]


def test_zerobus_creates_bronze_table_before_pipeline(make_contract, catalog):
    files, _ = _render(make_contract({**ZEROBUS, "schedule": None, "freshness": "10s"}), catalog)
    resources, tasks = _job_tasks(files, "orders")
    assert list(tasks)[0] == "setup_bronze"
    assert "pipeline" not in tasks  # continuous pipeline runs on its own
    assert resources["pipelines"]["orders_pipeline"]["continuous"] is True
    test_target = yaml.safe_load(files["databricks.yml"])["targets"]["test"]
    assert test_target["resources"]["pipelines"] == {"orders_pipeline": {"continuous": False}}
    assert "pipelines" not in yaml.safe_load(files["databricks.yml"])["targets"]["prod"].get("resources", {})
    assert "CREATE TABLE IF NOT EXISTS" in files["src/orders/setup.py"]
    assert "cloudFiles" not in files["src/orders/pipeline.py"]


def test_lakeflow_connect_adds_ingestion_pipeline(make_contract, catalog):
    files, _ = _render(make_contract({**SALESFORCE, "schedule": None, "freshness": "30m"}), catalog)
    resources, tasks = _job_tasks(files, "orders")
    ingest = resources["pipelines"]["orders_ingest"]["ingestion_definition"]
    assert ingest["connection_name"] == "salesforce"
    assert ingest["objects"][0]["table"]["source_table"] == "Order"
    assert list(tasks)[:2] == ["ingest", "pipeline"]
    assert tasks["pipeline"]["depends_on"] == [{"task_key": "ingest"}]
    assert resources["jobs"]["orders_job"]["schedule"]["quartz_cron_expression"] == "0 0/15 * * * ?"
    assert 'option("readChangeFeed", "true")' in files["src/orders/pipeline.py"]


def test_redact_mask_and_no_pii_secret(make_contract, catalog):
    schema = [
        {"name": "order_id", "type": "string", "nullable": False},
        {"name": "phone", "type": "string", "pii": True, "mask": "redact"},
        {"name": "amount", "type": "decimal(18,2)"},
        {"name": "status", "type": "string"},
        {"name": "updated_at", "type": "timestamp"},
    ]
    files, _ = _render(make_contract({"schema": schema, "quality": [{"unique_current": ["order_id"]}]}), catalog)
    assert 'F.lit(None).cast("STRING").alias("phone")' in files["src/orders/pipeline.py"]
    assert "_PII_HASH_KEY" not in files["src/orders/pipeline.py"]
    assert "pii_secret_scope" not in files["resources/orders.yml"]


def test_expectations_quote_values(make_contract):
    contract = make_contract(
        {
            "schema": [
                {"name": "order_id", "type": "string", "nullable": False},
                {"name": "status", "type": "string", "nullable": False, "allowed": ["it's", "ok"]},
                {"name": "updated_at", "type": "timestamp"},
            ],
            "quality": None,
        }
    )
    assert build_expectations(contract) == [
        ("order_id_not_null", "`order_id` IS NOT NULL"),
        ("status_not_null", "`status` IS NOT NULL"),
        ("status_allowed", "`status` IN ('it''s', 'ok')"),
    ]


@pytest.mark.parametrize(
    ("patch", "cron"),
    [
        ({}, "0 0 * * * ?"),
        ({"schedule": None, "freshness": "1h"}, "0 0/30 * * * ?"),
        ({"schedule": None, "freshness": "7m"}, "0 0/5 * * * ?"),
        ({"schedule": None, "freshness": None}, "0 0 0 * * ?"),
    ],
)
def test_job_cron(make_contract, patch, cron):
    assert compute_job_cron(make_contract(patch)) == cron


def test_invalid_plan_is_not_rendered(make_contract, catalog):
    contract = make_contract({"schedule": None, "freshness": "10s"})
    plan = plan_with_rules(contract, catalog)
    with pytest.raises(RenderError, match="plan is not valid"):
        render_bundle([Unit(contract, plan)], catalog)


PIPELINE_FULL_REFRESH = ["databricks", "bundle", "run", "--restart", "--full-refresh-all", "orders_pipeline"]
AFTER_TASKS = ["databricks", "bundle", "run", "orders_job", "--only", "governance,post_checks"]


@pytest.mark.parametrize(
    ("patch", "commands"),
    [
        pytest.param({}, [PIPELINE_FULL_REFRESH, AFTER_TASKS], id="triggered"),
        pytest.param({"schedule": None, "freshness": "1m"}, [PIPELINE_FULL_REFRESH, AFTER_TASKS], id="continuous"),
        pytest.param(
            {**ZEROBUS, "schedule": None, "freshness": "10s"},
            [
                ["databricks", "bundle", "run", "orders_job", "--only", "setup_bronze"],
                PIPELINE_FULL_REFRESH,
                AFTER_TASKS,
            ],
            id="zerobus-setup-first",
        ),
        pytest.param(
            {**SALESFORCE, "schedule": None, "freshness": "30m"},
            [["databricks", "bundle", "run", "orders_job", "--only", "ingest"], PIPELINE_FULL_REFRESH, AFTER_TASKS],
            id="connect-ingest-first",
        ),
    ],
)
def test_test_run_commands(make_contract, catalog, patch, commands):
    contract = make_contract(patch)
    assert build_test_run_commands(Unit(contract, plan_with_rules(contract, catalog)), catalog) == commands
