"""Rules planner: picks the catalog default (top-ranked feasible block) for every stage.

Used offline, in tests, and as the baseline the agent's choices are compared against.
"""

from __future__ import annotations

from harness.catalog import Catalog
from harness.contract import Contract
from harness.plan import Plan, PlanBuilder


def plan_with_rules(contract: Contract, catalog: Catalog) -> Plan:
    builder = PlanBuilder(contract, catalog, planner="rules")
    for stage in builder.required_stages:
        candidates = builder.candidates(stage)
        if candidates.default is None:
            rejected = "; ".join(f"{name}: {', '.join(r)}" for name, r in candidates.rejected.items())
            builder.mark_infeasible(
                stage,
                f"no block satisfies {candidates.requirement} ({rejected})",
                "relax the constraint or ask the data team for a new block",
            )
            continue
        builder.select(stage, candidates.default.name, "catalog default (top-ranked feasible block)")
    return builder.plan
