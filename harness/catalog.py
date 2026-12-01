"""The block catalog: the only building blocks a pipeline may be assembled from.

Each block lives in ``blocks/<name>/`` with a ``manifest.yaml`` declaring what it supports and
templates that render it. Feasibility (can this block satisfy the contract?) is decided here, in
code, so neither a human nor the agent can pick a block that cannot meet the contract.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

STAGES = ("ingest", "transform", "privacy", "quality", "post_check", "orchestrate")
_MATURITY_ORDER = {"stable": 0, "experimental": 1}

# requirement key -> (manifest `supports` key, comparison)
_MATCHERS: dict[str, tuple[str, str]] = {
    "source_kind": ("source_kinds", "in"),
    "format": ("formats", "in"),
    "system": ("systems", "in"),
    "freshness_seconds": ("min_latency_seconds", "le"),
    "scd": ("scd", "in"),
    "cdc": ("cdc", "in"),
    "rules": ("rules", "subset"),
    "masks": ("masks", "subset"),
}


class CatalogError(ValueError):
    """Raised for a malformed block manifest."""


@dataclass(frozen=True)
class Block:
    name: str
    stage: str
    version: int
    description: str
    path: Path
    supports: dict[str, Any]
    maturity: str = "stable"
    managed: bool = True
    cost_tier: int = 1
    notes: str = ""
    job_tasks: tuple[dict[str, Any], ...] = ()
    files: tuple[str, ...] = ()

    def rank_key(self) -> tuple[int, int, int, str]:
        """Deterministic tie-break: stable > experimental, managed > custom, cheaper, then name."""
        return (_MATURITY_ORDER[self.maturity], 0 if self.managed else 1, self.cost_tier, self.name)

    def check(self, requirement: dict[str, Any]) -> list[str]:
        """Return the reasons this block cannot satisfy ``requirement`` (empty means feasible)."""
        reasons = []
        for key, wanted in sorted(requirement.items()):
            if wanted is None:
                continue
            supports_key, op = _MATCHERS[key]
            if supports_key not in self.supports:
                continue
            offered = self.supports[supports_key]
            if op == "in" and wanted not in offered:
                reasons.append(f"{key}={wanted!r} not in supported {offered}")
            elif op == "le" and offered > wanted:
                reasons.append(f"needs freshness <= {wanted}s but best achievable is {offered}s")
            elif op == "subset" and not set(wanted) <= set(offered):
                missing = sorted(set(wanted) - set(offered))
                reasons.append(f"{key} {missing} not supported (supports {offered})")
        return reasons

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "supports": self.supports,
            "maturity": self.maturity,
            "managed": self.managed,
            "cost_tier": self.cost_tier,
            "notes": self.notes,
        }


@dataclass
class Candidates:
    stage: str
    requirement: dict[str, Any]
    feasible: list[Block] = field(default_factory=list)
    rejected: dict[str, list[str]] = field(default_factory=dict)

    @property
    def default(self) -> Block | None:
        return self.feasible[0] if self.feasible else None


class Catalog:
    """Blocks from one or more directories: the built-in catalog first, then a project's own blocks.
    A project block may not reuse a built-in block's name."""

    def __init__(self, roots: str | Path | list[str | Path]):
        self.roots = [Path(r) for r in (roots if isinstance(roots, list) else [roots])]
        self.blocks: dict[str, Block] = {}
        for root in self.roots:
            for manifest in sorted(root.glob("*/manifest.yaml")):
                block = _load_block(manifest)
                if block.name in self.blocks:
                    raise CatalogError(
                        f"{manifest}: block {block.name!r} is already defined in {self.blocks[block.name].path}"
                    )
                self.blocks[block.name] = block
        if not self.blocks:
            raise CatalogError(f"no blocks found under {', '.join(map(str, self.roots))}")

    def by_stage(self, stage: str) -> list[Block]:
        return sorted((b for b in self.blocks.values() if b.stage == stage), key=Block.rank_key)

    def candidates(self, stage: str, requirement: dict[str, Any]) -> Candidates:
        result = Candidates(stage=stage, requirement=requirement)
        for block in self.by_stage(stage):
            reasons = block.check(requirement)
            if reasons:
                result.rejected[block.name] = reasons
            else:
                result.feasible.append(block)
        return result

    def sha256(self) -> str:
        """Hash of every catalog file, so a lock goes stale when any block changes."""
        digest = hashlib.sha256()
        for root in self.roots:
            for path in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
                digest.update(path.relative_to(root).as_posix().encode())
                digest.update(b"\0")
                digest.update(path.read_bytes())
        return digest.hexdigest()


def _load_block(manifest: Path) -> Block:
    data = yaml.safe_load(manifest.read_text())
    required = {"name", "stage", "version", "description", "supports"}
    missing = required - data.keys()
    if missing:
        raise CatalogError(f"{manifest}: missing keys {sorted(missing)}")
    if data["name"] != manifest.parent.name:
        raise CatalogError(f"{manifest}: name {data['name']!r} must match directory name")
    if data["stage"] not in STAGES:
        raise CatalogError(f"{manifest}: unknown stage {data['stage']!r}")
    if data.get("maturity", "stable") not in _MATURITY_ORDER:
        raise CatalogError(f"{manifest}: maturity must be one of {sorted(_MATURITY_ORDER)}")
    unknown = set(data["supports"]) - {k for k, _ in _MATCHERS.values()}
    if unknown:
        raise CatalogError(f"{manifest}: unknown supports keys {sorted(unknown)}")
    return Block(
        name=data["name"],
        stage=data["stage"],
        version=int(data["version"]),
        description=data["description"].strip(),
        path=manifest.parent,
        supports=data["supports"],
        maturity=data.get("maturity", "stable"),
        managed=bool(data.get("managed", True)),
        cost_tier=int(data.get("cost_tier", 1)),
        notes=data.get("notes", "").strip(),
        job_tasks=tuple(data.get("job_tasks", ())),
        files=tuple(data.get("files", ())),
    )


def build_requirements(contract) -> dict[str, dict[str, Any]]:
    """What each stage must satisfy for this contract. Stages absent here are not needed."""
    reqs: dict[str, dict[str, Any]] = {
        "ingest": {
            "source_kind": contract.source.kind,
            "format": contract.source.format,
            "system": contract.source.system,
            "freshness_seconds": contract.freshness_seconds,
        },
        "transform": {"scd": contract.target.scd, "cdc": contract.target.cdc},
        "orchestrate": {"freshness_seconds": contract.freshness_seconds},
    }
    if contract.masks:
        reqs["privacy"] = {"masks": sorted(contract.masks)}
    if contract.quality_rules:
        reqs["quality"] = {"rules": sorted(contract.quality_rules)}
    if contract.post_check_rules:
        reqs["post_check"] = {"rules": sorted(contract.post_check_rules), "scd": contract.target.scd}
    return {stage: reqs[stage] for stage in STAGES if stage in reqs}
