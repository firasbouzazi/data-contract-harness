"""Agent planner: Claude assembles the plan, but only through the harness tools below.

The agent cannot write code, invent blocks or skip validation. Its tools are:

* ``list_candidates(stage)``   - feasible blocks for a stage (filtered in code) and why others were rejected
* ``select_block(stage, block, reason)`` - rejected unless the block is feasible
* ``report_infeasible(stage, explanation, suggested_contract_change)`` - only when nothing fits
* ``finalize_plan()``          - runs the validators; the loop ends only when they pass

The agent's value is judgement among feasible blocks, written reasons for reviewers, and concrete
contract fixes when a constraint cannot be met.
"""

from __future__ import annotations

import json
from typing import Any

from harness.catalog import STAGES, Catalog
from harness.contract import Contract
from harness.plan import Plan, PlanBuilder, PlanError
from harness.validators import validate_plan

MODEL = "claude-opus-5-5"
MAX_TURNS = 25

SYSTEM_PROMPT = """\
You are the planner of a data platform harness. Pipelines are assembled only from a fixed \
catalog of pre-tested Databricks building blocks; you never write code.

For the contract you are given, choose exactly one block for every required stage:
1. Call list_candidates for each required stage. Only blocks listed as feasible can be selected; \
feasibility was decided by code from the contract's constraints.
2. Call select_block with a one-sentence reason a reviewer can check against the contract \
(cite the constraint that drove the choice). Prefer the catalog default unless a contract \
constraint clearly favours another feasible block; say which constraint if you deviate.
3. If a stage has no feasible block, call report_infeasible with the exact contract change that \
would make a block feasible (for example "set source.kind: event_push so Zerobus can be used").
4. Call finalize_plan. If it returns problems, fix them and call it again.
When finalize_plan reports ok, reply with a short summary of the plan for the pull request."""


def _tool_definitions(required_stages: list[str], block_names: list[str]) -> list[dict[str, Any]]:
    stage = {"type": "string", "enum": required_stages}
    return [
        {
            "name": "list_candidates",
            "description": "List feasible and rejected catalog blocks for one required stage.",
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {"stage": stage},
                "required": ["stage"],
                "additionalProperties": False,
            },
        },
        {
            "name": "select_block",
            "description": "Select a feasible block for a stage. Replaces an earlier selection.",
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "stage": stage,
                    "block": {"type": "string", "enum": block_names},
                    "reason": {"type": "string", "description": "One sentence citing the contract."},
                },
                "required": ["stage", "block", "reason"],
                "additionalProperties": False,
            },
        },
        {
            "name": "report_infeasible",
            "description": "Record that no catalog block can satisfy a stage, with a concrete contract fix.",
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "stage": stage,
                    "explanation": {"type": "string"},
                    "suggested_contract_change": {"type": "string"},
                },
                "required": ["stage", "explanation", "suggested_contract_change"],
                "additionalProperties": False,
            },
        },
        {
            "name": "finalize_plan",
            "description": "Validate the plan. Returns ok or the list of problems to fix.",
            "strict": True,
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    ]


class AgentPlanningError(RuntimeError):
    """The agent did not produce a valid plan."""


class _ToolExecutor:
    def __init__(self, builder: PlanBuilder):
        self.builder = builder
        self.finalized = False

    def run(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Return (result text, is_error)."""
        try:
            if name == "list_candidates":
                return json.dumps(self.builder.describe_candidates(args["stage"]), indent=1), False
            if name == "select_block":
                self.finalized = False
                sel = self.builder.select(args["stage"], args["block"], args["reason"])
                note = "" if sel.is_default else " (not the catalog default: reviewers will be asked to confirm)"
                return f"selected {sel.block} v{sel.version} for {args['stage']}{note}", False
            if name == "report_infeasible":
                self.finalized = False
                self.builder.mark_infeasible(args["stage"], args["explanation"], args["suggested_contract_change"])
                return f"recorded: {args['stage']} is infeasible", False
            if name == "finalize_plan":
                problems = validate_plan(self.builder.contract, self.builder.catalog, self.builder.plan)
                blocking = [p for p in problems if not p.startswith("infeasible:")]
                if blocking:
                    return "problems:\n" + "\n".join(blocking), True
                self.finalized = True
                return "ok" + (" (with infeasible stages recorded)" if problems else ""), False
            return f"unknown tool {name}", True
        except (PlanError, KeyError) as e:
            return f"error: {e}", True


def plan_with_agent(contract: Contract, catalog: Catalog, client: Any = None, model: str = MODEL) -> Plan:
    """Run the agent loop. ``client`` is an ``anthropic.Anthropic`` (injectable for tests)."""
    if client is None:
        import anthropic  # optional dependency: pip install 'data-contract-harness[claude]'

        client = anthropic.Anthropic()

    builder = PlanBuilder(contract, catalog, planner=f"agent:{model}")
    executor = _ToolExecutor(builder)
    block_names = sorted(b.name for b in catalog.blocks.values() if b.stage in STAGES)
    tools = _tool_definitions(builder.required_stages, block_names)
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"Contract (normalized):\n{json.dumps(contract.to_dict(), indent=1)}\n\n"
                f"Required stages, in order: {', '.join(builder.required_stages)}"
            ),
        }
    ]

    for _ in range(MAX_TURNS):
        response = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            tools=tools,
            messages=messages,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if response.stop_reason == "refusal":
            raise AgentPlanningError(f"model refused: {getattr(response, 'stop_details', None)}")
        if response.stop_reason == "max_tokens":
            raise AgentPlanningError("model response hit max_tokens")
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason == "pause_turn":
            continue

        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if not tool_uses:
            if executor.finalized:
                return builder.plan
            messages.append({"role": "user", "content": "The plan is not finalized yet. Call finalize_plan."})
            continue

        results = []
        for block in tool_uses:
            text, is_error = executor.run(block.name, dict(block.input))
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": is_error})
        messages.append({"role": "user", "content": results})

    raise AgentPlanningError(f"agent did not finalize a plan within {MAX_TURNS} turns")
