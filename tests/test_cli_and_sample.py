from __future__ import annotations

import json
import shutil

import pytest

from harness.cli import main
from harness.sample import generate_rows, write_sample
from tests.conftest import FIXTURES, ROOT


@pytest.fixture
def repo(tmp_path):
    shutil.copytree(FIXTURES / "contracts", tmp_path / "contracts")
    shutil.copytree(ROOT / "blocks", tmp_path / "blocks")
    return tmp_path


def test_build_then_frozen_and_drift_checks(repo, capsys):
    root = ["--root", str(repo)]
    assert main([*root, "build", "--planner", "rules"]) == 0
    assert (repo / "plans" / "orders.plan.lock.json").exists()
    assert (repo / "bundle" / "src" / "orders" / "pipeline.py").exists()
    assert main([*root, "render", "--check"]) == 0
    assert main([*root, "plan", "--frozen"]) == 0  # lock is current: reused, no planner runs

    contract = repo / "contracts" / "orders.yaml"
    contract.write_text(contract.read_text().replace("freshness: 2h", "freshness: 3h"))
    assert main([*root, "check"]) == 1
    assert "contract changed since the plan was locked" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="--frozen"):
        main([*root, "plan", "--frozen"])

    (repo / "bundle" / "src" / "orders" / "extra.py").write_text("# hand edit\n")
    assert main([*root, "plan", "--planner", "rules"]) == 0
    assert main([*root, "render", "--check"]) == 1
    assert "stale src/orders/extra.py" in capsys.readouterr().err


def test_invalid_contract_fails_validate(repo, capsys):
    (repo / "contracts" / "broken.yaml").write_text("source: {location: s3://x/, format: json}\ntarget: {}\n")
    with pytest.raises(SystemExit):
        main(["--root", str(repo), "validate"])
    assert "INVALID" in capsys.readouterr().err


def test_infeasible_plan_exits_nonzero_with_fix(repo, capsys):
    contract = repo / "contracts" / "orders.yaml"
    text = contract.read_text().replace('schedule: "@hourly"', "").replace("freshness: 2h", "freshness: 10s")
    contract.write_text(text)
    assert main(["--root", str(repo), "plan", "--planner", "rules"]) == 1
    assert "INFEASIBLE ingest" in capsys.readouterr().out


def test_report_and_test_commands(repo, capsys):
    root = ["--root", str(repo)]
    main([*root, "build", "--planner", "rules"])
    capsys.readouterr()
    assert main([*root, "report"]) == 0
    report = capsys.readouterr().out
    assert "### `orders` (ready to deploy)" in report
    assert "| ingest | `ingest_autoloader` v1 | yes |" in report
    assert main([*root, "test-commands"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "databricks bundle run --restart --full-refresh-all orders_pipeline",
        "databricks bundle run orders_job --only governance,post_checks",
    ]


def test_sample_data_follows_the_contract(make_contract, tmp_path):
    contract = make_contract()
    rows = generate_rows(contract, keys=40)
    assert rows == generate_rows(contract, keys=40)  # deterministic
    assert {r["status"] for r in rows} <= {"new", "paid", "cancelled"}
    # amount is nullable in the schema but quality.not_null requires it: sample data must respect both.
    for column in contract.not_null_columns():
        assert all(r[column] is not None for r in generate_rows(contract, keys=500)), column
    by_key = {}
    for r in rows:
        by_key.setdefault(r["order_id"], []).append(r["updated_at"])
    assert len(by_key) == 40
    assert any(len(v) > 1 for v in by_key.values())  # change events exercise SCD2
    assert all(v == sorted(set(v)) for v in by_key.values())

    path = write_sample(contract, tmp_path, keys=5)
    assert path == tmp_path / "orders" / "part-00000.json"
    assert all(json.loads(line) for line in path.read_text().splitlines())


def test_planner_outage_has_its_own_exit_code(repo, monkeypatch, capsys):
    from harness.planners import openai_compat
    from harness.planners.agent import AgentPlanningError

    def unavailable(contract, catalog, client=None, model=None):
        raise AgentPlanningError("gemini-3.8-flash request failed: 503 high demand")

    monkeypatch.setattr(openai_compat, "plan_with_openai_compatible", unavailable)
    assert main(["--root", str(repo), "plan", "--planner", "openai"]) == 3
    assert "PLANNER UNAVAILABLE" in capsys.readouterr().err
    assert main(["--root", str(repo), "plan", "--planner", "rules"]) == 0
