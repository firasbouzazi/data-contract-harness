"""Plans and plan lock files.

A plan names one block per required stage. It is written to ``plans/<contract>.plan.lock.json``
and reused as long as the contract and the block catalog are unchanged, so the same contract
always deploys the same pipeline, whichever planner produced it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from harness import __version__
from harness.catalog import STAGES, Catalog, build_requirements
from harness.contract import Contract


class PlanError(ValueError):
    """Raised when a selection or a plan is not acceptable."""


@dataclass
class Selection:
    block: str
    version: int
    reason: str
    is_default: bool


@dataclass
class Infeasible:
    stage: str
    explanation: str
    suggested_contract_change: str


@dataclass
class Plan:
    contract: str
    contract_sha256: str
    catalog_sha256: str
    harness_version: str
    planner: str
    selections: dict[str, Selection] = field(default_factory=dict)
    infeasible: list[Infeasible] = field(default_factory=list)

    def to_json(self) -> str:
        data = asdict(self)
        data["selections"] = {k: data["selections"][k] for k in sorted(data["selections"])}
        return json.dumps(data, indent=2, sort_keys=False) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Plan:
        data = json.loads(text)
        data["selections"] = {k: Selection(**v) for k, v in data["selections"].items()}
        data["infeasible"] = [Infeasible(**i) for i in data.get("infeasible", [])]
        return cls(**data)

    def is_current(self, contract: Contract, catalog: Catalog) -> bool:
        return (
            self.contract_sha256 == contract.sha256
            and self.catalog_sha256 == catalog.sha256()
            and self.harness_version == __version__
            and not self.infeasible
        )

    def block_names(self) -> list[str]:
        """Selected blocks in pipeline stage order, whether the plan is fresh or loaded from a lock."""
        return [self.selections[stage].block for stage in STAGES if stage in self.selections]


def lock_path(plans_dir: str | Path, contract: Contract) -> Path:
    return Path(plans_dir) / f"{contract.name}.plan.lock.json"


def read_lock(plans_dir: str | Path, contract: Contract) -> Plan | None:
    path = lock_path(plans_dir, contract)
    return Plan.from_json(path.read_text()) if path.exists() else None


def write_lock(plans_dir: str | Path, contract: Contract, plan: Plan) -> Path:
    path = lock_path(plans_dir, contract)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plan.to_json())
    return path


class PlanBuilder:
    """Accumulates selections. Every mutation is checked against the catalog, so a planner
    (rules or agent) can only ever produce feasible selections."""

    def __init__(self, contract: Contract, catalog: Catalog, planner: str):
        self.contract = contract
        self.catalog = catalog
        self.requirements = build_requirements(contract)
        self.plan = Plan(
            contract=contract.name,
            contract_sha256=contract.sha256,
            catalog_sha256=catalog.sha256(),
            harness_version=__version__,
            planner=planner,
        )

    @property
    def required_stages(self) -> list[str]:
        return list(self.requirements)

    def candidates(self, stage: str):
        if stage not in self.requirements:
            raise PlanError(f"stage {stage!r} is not needed for this contract")
        return self.catalog.candidates(stage, self.requirements[stage])

    def select(self, stage: str, block_name: str, reason: str) -> Selection:
        candidates = self.candidates(stage)
        feasible = {b.name: b for b in candidates.feasible}
        if block_name not in feasible:
            why = candidates.rejected.get(block_name, ["not a block of this stage"])
            raise PlanError(f"block {block_name!r} cannot be used for {stage}: {'; '.join(why)}")
        if not reason.strip():
            raise PlanError("a reason is required for every selection")
        block = feasible[block_name]
        selection = Selection(
            block=block.name,
            version=block.version,
            reason=reason.strip(),
            is_default=block.name == candidates.default.name,
        )
        self.plan.selections[stage] = selection
        self.plan.infeasible = [i for i in self.plan.infeasible if i.stage != stage]
        return selection

    def mark_infeasible(self, stage: str, explanation: str, suggestion: str) -> None:
        if self.candidates(stage).feasible:
            raise PlanError(f"stage {stage!r} has feasible blocks; select one instead")
        self.plan.infeasible = [i for i in self.plan.infeasible if i.stage != stage]
        self.plan.infeasible.append(Infeasible(stage, explanation.strip(), suggestion.strip()))

    def describe_candidates(self, stage: str) -> dict[str, Any]:
        c = self.candidates(stage)
        return {
            "stage": stage,
            "requirement": c.requirement,
            "default": c.default.name if c.default else None,
            "feasible": [b.summary() for b in c.feasible],
            "rejected": c.rejected,
        }
