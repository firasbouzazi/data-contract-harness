"""Markdown report posted on the contract pull request."""

from __future__ import annotations

import re

from harness.catalog import STAGES, Catalog
from harness.contract import Contract
from harness.plan import Plan
from harness.validators import plan_warnings, validate_plan

# Pull request comments can be public: keep workspace hosts, user IDs and org IDs out of them.
_REDACTIONS = [
    (
        re.compile(r"https://[A-Za-z0-9.-]+\.(?:cloud\.databricks\.com|azuredatabricks\.net|gcp\.databricks\.com)"),
        "https://<workspace>",
    ),
    (re.compile(r"/Workspace/Users/[^/\s]+/"), "/Workspace/Users/<user>/"),
    (re.compile(r"([?&]o=)\d+"), r"\1<org>"),
]


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def render_report(items: list[tuple[Contract, Plan]], catalog: Catalog, test_results: str | None = None) -> str:
    lines = ["## Data contract harness", ""]
    for contract, plan in items:
        problems = validate_plan(contract, catalog, plan)
        status = "ready to deploy" if not problems else "blocked"
        lines += [
            f"### `{contract.name}` ({status})",
            "",
            f"- Target: `{contract.target.table}` ({contract.target.scd}, cdc={str(contract.target.cdc).lower()})",
            f"- Source: {contract.source.kind} `{contract.source.location or contract.source.system}`",
            f"- Freshness: {contract.freshness_seconds or 'n/a'}s, schedule: {contract.schedule or 'derived'}",
            f"- Planner: `{plan.planner}`",
            "",
            "| Stage | Block | Default? | Cost tier | Reason |",
            "|---|---|---|---|---|",
        ]
        for stage in (s for s in STAGES if s in plan.selections):
            sel = plan.selections[stage]
            block = catalog.blocks.get(sel.block)
            tier = block.cost_tier if block else "?"
            lines.append(
                f"| {stage} | `{sel.block}` v{sel.version} | {'yes' if sel.is_default else '**no**'} "
                f"| {tier} | {sel.reason} |"
            )
        notes = [catalog.blocks[s.block].notes for s in plan.selections.values() if s.block in catalog.blocks]
        notes = [n for n in notes if n]
        if notes:
            lines += ["", "**Block notes**", ""] + [f"- {n}" for n in notes]
        findings = problems + plan_warnings(plan)
        if findings:
            lines += ["", "**Findings**", ""] + [f"- {p}" for p in findings]
        lines.append("")
    if test_results:
        lines += ["### Test environment run", "", "```", redact(test_results.strip()), "```", ""]
    return "\n".join(lines)
