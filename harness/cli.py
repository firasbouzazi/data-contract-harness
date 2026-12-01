"""`harness` command line: validate -> plan -> check -> render, plus sample data and reports."""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path

from harness import __version__
from harness.catalog import Catalog, CatalogError
from harness.config import Config, ConfigError, load_config
from harness.contract import Contract, ContractError, find_contracts, load_contract
from harness.plan import Plan, read_lock, write_lock
from harness.planners.rules import plan_with_rules
from harness.render import Unit, build_test_run_commands, render_bundle, write_bundle
from harness.report import render_report
from harness.sample import write_sample
from harness.validators import plan_warnings, validate_plan


class _Paths:
    """Where a project's files live, from its harness.yaml (or defaults)."""

    def __init__(self, config: Config):
        self.config = config
        self.root = config.root
        self.contracts = config.contracts_dir
        self.plans = config.plans_dir
        self.bundle = config.bundle_dir

    def catalog(self) -> Catalog:
        return Catalog(self.config.block_dirs)


def _load_all(paths: list[str], layout: _Paths) -> list[Contract]:
    files = [f for p in (paths or [str(layout.contracts)]) for f in find_contracts(p)]
    contracts, errors = [], []
    for f in files:
        try:
            contracts.append(load_contract(f))
        except ContractError as e:
            errors.append(e)
    for e in errors:
        print(f"INVALID {e.path}", file=sys.stderr)
        for p in e.problems:
            print(f"  - {p}", file=sys.stderr)
    if errors:
        raise SystemExit(1)
    names = [c.name for c in contracts]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise SystemExit(f"duplicate contract names: {duplicates}")
    return contracts


def _plan_one(contract: Contract, catalog: Catalog, layout: _Paths, planner: str, force: bool, frozen: bool) -> Plan:
    existing = read_lock(layout.plans, contract)
    if existing and existing.is_current(contract, catalog) and not force:
        print(f"{contract.name}: lock is current, reusing ({existing.planner})")
        return existing
    if frozen:
        raise SystemExit(f"{contract.name}: plan lock is missing or stale and --frozen is set")
    if planner == "claude":
        from harness.planners.agent import plan_with_agent

        plan = plan_with_agent(contract, catalog)
    elif planner == "openai":
        from harness.planners.openai_compat import plan_with_openai_compatible

        plan = plan_with_openai_compatible(contract, catalog)
    else:
        plan = plan_with_rules(contract, catalog)
    path = write_lock(layout.plans, contract, plan)
    print(f"{contract.name}: wrote {path} ({plan.planner})")
    return plan


def cmd_validate(args, layout: _Paths) -> int:
    for c in _load_all(args.contracts, layout):
        print(f"OK {c.path} ({c.name})")
    return 0


def cmd_plan(args, layout: _Paths) -> int:
    catalog = layout.catalog()
    failed = False
    for c in _load_all(args.contracts, layout):
        plan = _plan_one(c, catalog, layout, args.planner, args.force, args.frozen)
        for item in plan.infeasible:
            failed = True
            print(f"  INFEASIBLE {item.stage}: {item.explanation}\n    fix: {item.suggested_contract_change}")
    return 1 if failed else 0


def _locked_units(args, layout: _Paths, catalog: Catalog) -> tuple[list[Unit], list[str]]:
    units, problems = [], []
    for c in _load_all(args.contracts, layout):
        plan = read_lock(layout.plans, c)
        if plan is None:
            problems.append(f"{c.name}: no plan lock, run `harness plan`")
            continue
        problems += [f"{c.name}: {p}" for p in validate_plan(c, catalog, plan)]
        units.append(Unit(c, plan))
    return units, problems


def cmd_check(args, layout: _Paths) -> int:
    catalog = layout.catalog()
    units, problems = _locked_units(args, layout, catalog)
    for u in units:
        for w in plan_warnings(u.plan):
            print(f"{u.contract.name}: {w}")
    for p in problems:
        print(f"FAIL {p}", file=sys.stderr)
    if not problems:
        print(f"OK {len(units)} plan(s) valid")
    return 1 if problems else 0


def cmd_render(args, layout: _Paths) -> int:
    catalog = layout.catalog()
    # Rendering is always for the whole bundle, so stale outputs of deleted contracts disappear.
    args.contracts = []
    units, problems = _locked_units(args, layout, catalog)
    if problems:
        for p in problems:
            print(f"FAIL {p}", file=sys.stderr)
        return 1
    files = render_bundle(units, catalog, layout.config)
    if args.check:
        drift = _bundle_drift(files, layout.bundle)
        for d in drift:
            print(f"DRIFT {d}", file=sys.stderr)
        if drift:
            print("bundle/ is out of date: run `harness render` and commit the result", file=sys.stderr)
            return 1
        print("OK bundle is up to date")
        return 0
    for path in write_bundle(files, layout.bundle):
        print(f"wrote {path}")
    return 0


def _bundle_drift(files: dict[str, str], bundle: Path) -> list[str]:
    on_disk = {
        p.relative_to(bundle).as_posix()
        for d in ("resources", "src")
        if (bundle / d).exists()
        for p in (bundle / d).rglob("*")
        if p.is_file()
    }
    if (bundle / "databricks.yml").exists():
        on_disk.add("databricks.yml")
    drift = [f"missing {rel}" for rel in sorted(set(files) - on_disk)]
    drift += [f"stale {rel}" for rel in sorted(on_disk - set(files))]
    drift += [f"changed {rel}" for rel in sorted(set(files) & on_disk) if (bundle / rel).read_text() != files[rel]]
    return drift


def cmd_build(args, layout: _Paths) -> int:
    for step in (cmd_plan, cmd_check, cmd_render):
        code = step(args, layout)
        if code:
            return code
    return 0


def cmd_sample(args, layout: _Paths) -> int:
    for c in _load_all(args.contracts, layout):
        print(f"wrote {write_sample(c, args.out, keys=args.keys)}")
    return 0


def cmd_report(args, layout: _Paths) -> int:
    catalog = layout.catalog()
    items = []
    for c in _load_all(args.contracts, layout):
        plan = read_lock(layout.plans, c)
        if plan:
            items.append((c, plan))
    results = Path(args.test_results).read_text() if args.test_results else None
    text = render_report(items, catalog, results)
    if args.out:
        Path(args.out).write_text(text)
    else:
        print(text)
    return 0


def cmd_test_commands(args, layout: _Paths) -> int:
    catalog = layout.catalog()
    units, problems = _locked_units(args, layout, catalog)
    if problems:
        for p in problems:
            print(f"FAIL {p}", file=sys.stderr)
        return 1
    for u in units:
        for command in build_test_run_commands(u, catalog):
            print(shlex.join(command))
    return 0


def cmd_ci_env(args, layout: _Paths) -> int:
    """Print KEY=VALUE lines for $GITHUB_ENV: where a PR's test run deploys and uploads data."""
    config = layout.config
    print(f"SCHEMA_PREFIX=pr_{args.pr}_")
    print(f"TEST_SOURCE_ROOT={config.test_source_root(args.pr)}")
    print(f"BUNDLE_DIR={config.bundle_dir}")
    return 0


def cmd_init(args) -> int:
    from harness.init import InitError, init_project

    try:
        written = init_project(Path(args.directory), project=args.project, force=args.force)
    except InitError as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 1
    for path in written:
        print(f"wrote {path}")
    print(f"\nNext: follow {Path(args.directory) / 'SETUP.md'} to connect GitHub and Databricks.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harness", description=__doc__)
    parser.add_argument("--root", default=".", help="project root holding harness.yaml (default: .)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_text):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("contracts", nargs="*", help="contract files or directories (default: contracts/)")
        p.set_defaults(func=func)
        return p

    add("validate", cmd_validate, "validate contracts against the schema and semantic rules")
    for name, func, text in (
        ("plan", cmd_plan, "build or reuse plan locks"),
        ("build", cmd_build, "plan+check+render"),
    ):
        p = add(name, func, text)
        p.add_argument(
            "--planner",
            choices=("rules", "claude", "openai"),
            default="rules",
            help="rules: catalog defaults, no model; claude: Anthropic API; "
            "openai: any OpenAI-compatible API (Gemini, Groq, ...) configured by PLANNER_* env vars",
        )
        p.add_argument("--force", action="store_true", help="re-plan even if the lock is current")
        p.add_argument("--frozen", action="store_true", help="fail instead of re-planning a stale lock")
        if name == "build":
            p.add_argument("--check", action="store_true", help=argparse.SUPPRESS)
    add("check", cmd_check, "validate plan locks (coverage + consistency)")
    p = add("render", cmd_render, "render the Databricks Asset Bundle from plan locks")
    p.add_argument("--check", action="store_true", help="fail if bundle/ differs from a fresh render")
    p = add("sample", cmd_sample, "write synthetic JSON lines per contract")
    p.add_argument("--out", required=True)
    p.add_argument("--keys", type=int, default=50)
    p = add("report", cmd_report, "markdown report for the pull request")
    p.add_argument("--out")
    p.add_argument("--test-results", help="file with test-environment run output to include")
    add("test-commands", cmd_test_commands, "print the bundle run commands that exercise each contract")
    p = sub.add_parser("ci-env", help="print the test-run settings for a pull request as KEY=VALUE lines")
    p.add_argument("--pr", required=True, type=int, help="pull request number")
    p.set_defaults(func=cmd_ci_env)
    p = sub.add_parser("init", help="create a new contracts repository: settings, example contract, CI workflows")
    p.add_argument("directory", nargs="?", default=".", help="where to create it (default: current directory)")
    p.add_argument("--project", help="bundle name (default: the directory name)")
    p.add_argument("--force", action="store_true", help="overwrite files that already exist")
    return parser


# Exit code when the planner model could not produce a plan (outage, rate limit, refusal), as opposed to
# an invalid or infeasible contract (exit code 1). CI falls back to the rules planner only on this code.
EXIT_PLANNER_UNAVAILABLE = 3


def main(argv: list[str] | None = None) -> int:
    from harness.planners.agent import AgentPlanningError

    args = build_parser().parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    try:
        return args.func(args, _Paths(load_config(args.root)))
    except (ConfigError, CatalogError) as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 1
    except AgentPlanningError as e:
        print(f"PLANNER UNAVAILABLE: {e}", file=sys.stderr)
        return EXIT_PLANNER_UNAVAILABLE


if __name__ == "__main__":
    sys.exit(main())
