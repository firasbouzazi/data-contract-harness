"""Plan validators. A plan only reaches rendering if every check here passes.

* coverage: every contract requirement is handled by exactly one selected block.
* consistency: each selected block exists at the locked version, is in the right stage and is
  still feasible for the contract; the lock matches the contract and catalog it was built from.
"""

from __future__ import annotations

from harness import __version__
from harness.catalog import Catalog, build_requirements
from harness.contract import Contract
from harness.plan import Plan


def check_coverage(contract: Contract, plan: Plan) -> list[str]:
    problems = []
    required = build_requirements(contract)
    for stage in required:
        if stage not in plan.selections and not any(i.stage == stage for i in plan.infeasible):
            problems.append(f"coverage: stage '{stage}' has no block")
    for stage in plan.selections:
        if stage not in required:
            problems.append(f"coverage: stage '{stage}' is selected but the contract does not need it")
    for item in plan.infeasible:
        problems.append(
            f"infeasible: no catalog block can satisfy '{item.stage}': {item.explanation} "
            f"(suggested contract change: {item.suggested_contract_change})"
        )
    return problems


def check_consistency(contract: Contract, catalog: Catalog, plan: Plan) -> list[str]:
    problems = []
    if plan.contract != contract.name:
        problems.append(f"consistency: plan is for contract '{plan.contract}', not '{contract.name}'")
    if plan.contract_sha256 != contract.sha256:
        problems.append("consistency: contract changed since the plan was locked; re-run `harness plan`")
    if plan.catalog_sha256 != catalog.sha256():
        problems.append("consistency: block catalog changed since the plan was locked; re-run `harness plan`")
    if plan.harness_version != __version__:
        problems.append(f"consistency: plan built by harness {plan.harness_version}, current is {__version__}")
    required = build_requirements(contract)
    for stage, sel in plan.selections.items():
        block = catalog.blocks.get(sel.block)
        if block is None:
            problems.append(f"consistency: block '{sel.block}' is not in the catalog")
            continue
        if block.stage != stage:
            problems.append(f"consistency: block '{sel.block}' belongs to '{block.stage}', not '{stage}'")
        if block.version != sel.version:
            problems.append(f"consistency: block '{sel.block}' is v{block.version}, plan locked v{sel.version}")
        if stage in required:
            reasons = block.check(required[stage])
            if reasons:
                problems.append(f"consistency: block '{sel.block}' no longer fits: {'; '.join(reasons)}")
        if not sel.reason.strip():
            problems.append(f"consistency: selection for '{stage}' has no reason")
    return problems


def validate_plan(contract: Contract, catalog: Catalog, plan: Plan) -> list[str]:
    return check_coverage(contract, plan) + check_consistency(contract, catalog, plan)


def plan_warnings(plan: Plan) -> list[str]:
    """Non-blocking findings that reviewers should look at in the PR."""
    return [
        f"review: '{stage}' uses '{sel.block}' instead of the catalog default ({sel.reason})"
        for stage, sel in sorted(plan.selections.items())
        if not sel.is_default
    ]
