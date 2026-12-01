"""The harness adapts block choice to contract constraints, and only ever picks feasible blocks."""

from __future__ import annotations

import pytest

from harness.catalog import STAGES, CatalogError, build_requirements
from harness.plan import Plan, PlanBuilder, PlanError, read_lock, write_lock
from harness.planners.rules import plan_with_rules
from harness.validators import plan_warnings, validate_plan

ZEROBUS = {"source": {"kind": "event_push", "location": None, "format": "json"}}
SALESFORCE = {"source": {"kind": "saas", "system": "salesforce", "object": "Order", "location": None, "format": None}}


def test_catalog_has_every_stage(catalog):
    assert len(catalog.blocks) == 11
    for stage in STAGES:
        assert catalog.by_stage(stage), stage


def test_orders_plan_uses_defaults(make_contract, catalog):
    plan = plan_with_rules(make_contract(), catalog)
    assert {s: sel.block for s, sel in plan.selections.items()} == {
        "ingest": "ingest_autoloader",
        "transform": "transform_auto_cdc_scd2",
        "privacy": "privacy_masking",
        "quality": "quality_expectations",
        "post_check": "post_check_unique_current",
        "orchestrate": "orchestrate_triggered_job",
    }
    assert validate_plan(make_contract(), catalog, plan) == []


@pytest.mark.parametrize(
    ("patch", "ingest", "transform", "orchestrate"),
    [
        pytest.param({}, "ingest_autoloader", "transform_auto_cdc_scd2", "orchestrate_triggered_job", id="baseline"),
        pytest.param(
            {"schedule": None, "freshness": "1m"},
            "ingest_autoloader",
            "transform_auto_cdc_scd2",
            "orchestrate_continuous",
            id="minute-freshness-goes-continuous",
        ),
        pytest.param(
            {**ZEROBUS, "schedule": None, "freshness": "10s"},
            "ingest_zerobus",
            "transform_auto_cdc_scd2",
            "orchestrate_continuous",
            id="push-events-use-zerobus",
        ),
        pytest.param(
            {**SALESFORCE, "schedule": None, "freshness": "30m"},
            "ingest_lakeflow_connect",
            "transform_auto_cdc_scd2",
            "orchestrate_triggered_job",
            id="salesforce-uses-lakeflow-connect",
        ),
        pytest.param(
            {"target": {"scd": "type_1"}, "quality": [{"not_null": ["order_id"]}]},
            "ingest_autoloader",
            "transform_auto_cdc_scd1",
            "orchestrate_triggered_job",
            id="scd1",
        ),
    ],
)
def test_block_choice_adapts_to_constraints(make_contract, catalog, patch, ingest, transform, orchestrate):
    contract = make_contract(patch)
    plan = plan_with_rules(contract, catalog)
    assert plan.selections["ingest"].block == ingest
    assert plan.selections["transform"].block == transform
    assert plan.selections["orchestrate"].block == orchestrate
    assert validate_plan(contract, catalog, plan) == []


def test_unreachable_freshness_is_reported_not_guessed(make_contract, catalog):
    contract = make_contract({"schedule": None, "freshness": "10s"})  # files cannot do 10s
    plan = plan_with_rules(contract, catalog)
    assert "ingest" not in plan.selections
    [item] = plan.infeasible
    assert item.stage == "ingest"
    assert "ingest_autoloader" in item.explanation
    assert any(p.startswith("infeasible:") for p in validate_plan(contract, catalog, plan))


def test_stages_follow_the_contract(make_contract):
    contract = make_contract(
        {
            "target": {"scd": "type_1"},
            "privacy": None,
            "quality": None,
            "schema": [
                {"name": "order_id", "type": "string"},
                {"name": "updated_at", "type": "timestamp"},
            ],
        }
    )
    assert list(build_requirements(contract)) == ["ingest", "transform", "orchestrate"]


def test_builder_rejects_infeasible_or_unknown_blocks(make_contract, catalog):
    builder = PlanBuilder(make_contract(), catalog, planner="test")
    with pytest.raises(PlanError, match="cannot be used for ingest"):
        builder.select("ingest", "ingest_zerobus", "push is faster")
    with pytest.raises(PlanError, match="not a block of this stage"):
        builder.select("ingest", "transform_append", "wrong stage")
    with pytest.raises(PlanError, match="reason is required"):
        builder.select("ingest", "ingest_autoloader", "  ")
    with pytest.raises(PlanError, match="has feasible blocks"):
        builder.mark_infeasible("ingest", "x", "y")


def test_non_default_choice_is_flagged_for_review(make_contract, catalog):
    contract = make_contract({"schedule": None, "freshness": "1h"})
    builder = PlanBuilder(contract, catalog, planner="test")
    for stage in builder.required_stages:
        builder.select(stage, builder.candidates(stage).default.name, "default")
    builder.select("orchestrate", "orchestrate_continuous", "owner wants near real time dashboards")
    assert validate_plan(contract, catalog, builder.plan) == []
    assert plan_warnings(builder.plan) == [
        "review: 'orchestrate' uses 'orchestrate_continuous' instead of the catalog default "
        "(owner wants near real time dashboards)"
    ]


def test_lock_roundtrip_and_staleness(tmp_path, make_contract, catalog):
    contract = make_contract()
    plan = plan_with_rules(contract, catalog)
    write_lock(tmp_path, contract, plan)
    loaded = read_lock(tmp_path, contract)
    assert loaded == plan
    assert loaded.is_current(contract, catalog)

    changed = make_contract({"freshness": "3h"})
    assert not loaded.is_current(changed, catalog)
    assert any("contract changed" in p for p in validate_plan(changed, catalog, loaded))


def test_tampered_lock_is_rejected(make_contract, catalog):
    contract = make_contract()
    plan = Plan.from_json(plan_with_rules(contract, catalog).to_json())
    plan.selections["ingest"].block = "ingest_zerobus"
    plan.selections["transform"].version = 99
    del plan.selections["quality"]
    problems = validate_plan(contract, catalog, plan)
    assert any("'ingest_zerobus' no longer fits" in p for p in problems)
    assert any("plan locked v99" in p for p in problems)
    assert any("stage 'quality' has no block" in p for p in problems)


def test_manifest_errors_are_caught(tmp_path):
    from harness.catalog import Catalog

    block = tmp_path / "bad_block"
    block.mkdir()
    (block / "manifest.yaml").write_text(
        "name: bad_block\nstage: ingest\nversion: 1\ndescription: x\nsupports: {latency: 1}\n"
    )
    with pytest.raises(CatalogError, match="unknown supports keys"):
        Catalog(tmp_path)


def test_block_names_are_in_stage_order_after_a_lock_roundtrip(make_contract, catalog):
    plan = plan_with_rules(make_contract(), catalog)
    assert (
        Plan.from_json(plan.to_json()).block_names()
        == plan.block_names()
        == [
            "ingest_autoloader",
            "transform_auto_cdc_scd2",
            "privacy_masking",
            "quality_expectations",
            "post_check_unique_current",
            "orchestrate_triggered_job",
        ]
    )
