"""`harness init`, project settings, custom blocks, and the repository's own generated files."""

from __future__ import annotations

import shutil

import pytest
import yaml

from harness import __version__
from harness.catalog import Catalog, CatalogError
from harness.cli import main
from harness.config import BUILTIN_BLOCKS, ConfigError, load_config
from harness.init import INIT_TEMPLATES, init_project, package_spec
from harness.planners.rules import plan_with_rules
from harness.report import redact
from scripts.update_workflows import build_repo_workflows
from tests.conftest import ROOT

EXAMPLE = ROOT / "examples" / "orders"


def test_init_creates_a_consistent_project(tmp_path, capsys):
    project = tmp_path / "acme-data"
    assert main(["init", str(project)]) == 0
    for rel in (
        "harness.yaml",
        "contracts/orders.yaml",
        "SETUP.md",
        "README.md",
        ".gitignore",
        ".github/workflows/contract-pr.yml",
        ".github/workflows/pr-cleanup.yml",
        ".github/workflows/deploy-prod.yml",
        "plans/orders.plan.lock.json",
        "bundle/databricks.yml",
        "bundle/src/orders/pipeline.py",
    ):
        assert (project / rel).is_file(), rel

    # Consistent from the first commit: the frozen production path passes as-is.
    root = ["--root", str(project)]
    assert main([*root, "plan", "--frozen"]) == 0
    assert main([*root, "check"]) == 0
    assert main([*root, "render", "--check"]) == 0
    assert yaml.safe_load((project / "bundle/databricks.yml").read_text())["bundle"]["name"] == "acme-data"

    workflow = (project / ".github/workflows/contract-pr.yml").read_text()
    workflow_yaml = yaml.safe_load(workflow)
    assert f"uvx --from '{package_spec()}' harness validate" in workflow
    assert package_spec() == f"data-contract-harness[openai]=={__version__}"
    assert "vars.DATABRICKS_HOST != ''" in workflow_yaml["jobs"]["plan-deploy-test"]["if"]
    assert workflow_yaml[True]["pull_request"]["paths"] == ["contracts/**", "plans/**", "blocks/**", "harness.yaml"]
    setup = (project / "SETUP.md").read_text()
    assert "CREATE VOLUME IF NOT EXISTS harness_test.landing.files;" in setup
    assert "databricks secrets create-scope harness" in setup


def test_init_refuses_to_overwrite(tmp_path):
    init_project(tmp_path)
    assert main(["init", str(tmp_path)]) == 1
    assert main(["init", str(tmp_path), "--force"]) == 0


def test_settings_change_names_everywhere(tmp_path):
    init_project(tmp_path, project="acme")
    (tmp_path / "harness.yaml").write_text(
        "project: acme\ntest:\n  catalog: qa\n  landing_volume: /Volumes/qa/raw/drop\npii_secret_scope: vault\n"
    )
    init_project(tmp_path, project="acme", force=True)
    (tmp_path / "harness.yaml").write_text(
        "project: acme\ntest:\n  catalog: qa\n  landing_volume: /Volumes/qa/raw/drop\npii_secret_scope: vault\n"
    )
    assert main(["--root", str(tmp_path), "build"]) == 0
    bundle = yaml.safe_load((tmp_path / "bundle/databricks.yml").read_text())
    assert bundle["targets"]["test"]["variables"]["catalog"] == "qa"
    assert bundle["variables"]["pii_secret_scope"]["default"] == "vault"
    config = load_config(tmp_path)
    assert config.test_source_root(7) == "/Volumes/qa/raw/drop/pr_7"
    assert config.landing_volume_parts == ("qa", "raw", "drop")


def test_ci_env(tmp_path, capsys):
    init_project(tmp_path)
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "ci-env", "--pr", "12"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ["SCHEMA_PREFIX=pr_12_", "TEST_SOURCE_ROOT=/Volumes/harness_test/landing/files/pr_12"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("unknown: 1\n", "unknown keys"),
        ("project: 'has space'\n", "project must be a name"),
        ("test:\n  landing_volume: /tmp/x\n", "landing_volume must be"),
        ("test:\n  colour: blue\n", "test may only contain"),
        ("blocks: [missing]\n", "block directories not found"),
    ],
)
def test_invalid_settings(tmp_path, text, error):
    (tmp_path / "harness.yaml").write_text(text)
    with pytest.raises(ConfigError, match=error):
        load_config(tmp_path)


def test_project_blocks_extend_the_catalog(tmp_path, make_contract):
    own = tmp_path / "blocks" / "orchestrate_hourly_only"
    shutil.copytree(BUILTIN_BLOCKS / "orchestrate_triggered_job", own)
    manifest = own / "manifest.yaml"
    manifest.write_text(
        manifest.read_text().replace("name: orchestrate_triggered_job", "name: orchestrate_hourly_only")
    )
    catalog = Catalog([BUILTIN_BLOCKS, tmp_path / "blocks"])
    assert "orchestrate_hourly_only" in catalog.blocks
    assert {b.name for b in catalog.candidates("orchestrate", {"freshness_seconds": 7200}).feasible} >= {
        "orchestrate_hourly_only",
        "orchestrate_triggered_job",
    }
    plan_with_rules(make_contract(), catalog)  # still plans with the extended catalog

    clash = tmp_path / "clash" / "ingest_autoloader"
    shutil.copytree(BUILTIN_BLOCKS / "ingest_autoloader", clash)
    with pytest.raises(CatalogError, match="already defined"):
        Catalog([BUILTIN_BLOCKS, tmp_path / "clash"])


def test_report_redacts_workspace_details():
    text = (
        "Update URL: https://dbc-0138df44-7d79.cloud.databricks.com/#joblist/pipelines/1\n"
        "File /Workspace/Users/baf19126-2018-43e4-8873-32e8dd8f27de/.bundle/x.py\n"
        "Run URL: https://adb-123.4.azuredatabricks.net/jobs/1/runs/2?o=7474649810058154\n"
    )
    assert redact(text) == (
        "Update URL: https://<workspace>/#joblist/pipelines/1\n"
        "File /Workspace/Users/<user>/.bundle/x.py\n"
        "Run URL: https://<workspace>/jobs/1/runs/2?o=<org>\n"
    )


def test_repository_workflows_match_the_init_templates():
    for name, text in build_repo_workflows().items():
        assert (ROOT / ".github" / "workflows" / name).read_text() == text, (
            f"{name} drifted from harness/templates/init; run: uv run python scripts/update_workflows.py"
        )


def test_example_project_is_current():
    assert (EXAMPLE / "contracts/orders.yaml").read_text() == (INIT_TEMPLATES / "contracts/orders.yaml").read_text()
    root = ["--root", str(EXAMPLE)]
    assert main([*root, "plan", "--frozen"]) == 0
    assert main([*root, "render", "--check"]) == 0


def test_init_force_keeps_current_locks(tmp_path):
    init_project(tmp_path)
    lock = tmp_path / "plans" / "orders.plan.lock.json"
    text = lock.read_text().replace('"planner": "rules"', '"planner": "agent:some-model"')
    lock.write_text(text)
    init_project(tmp_path, force=True)
    assert '"planner": "agent:some-model"' in lock.read_text()
