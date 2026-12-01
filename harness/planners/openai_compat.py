"""Agent planner for any OpenAI-compatible chat API: Gemini, Groq, OpenRouter, Databricks Model Serving.

Same contract as the Claude planner: the model only gets the four harness tools, every selection
is checked by PlanBuilder, and the loop ends only when finalize_plan passes the validators.

Configuration (environment variables):

* ``PLANNER_BASE_URL`` - e.g. ``https://generativelanguage.googleapis.com/v1beta/openai/`` for Gemini
* ``PLANNER_MODEL``    - e.g. ``gemini-flash-latest``
* ``PLANNER_API_KEY``  - the provider's API key
* ``PLANNER_TIMEOUT_SECONDS`` - per-request timeout (default 90; the SDK default is 10 minutes)
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

from harness.catalog import Catalog
from harness.contract import Contract
from harness.plan import Plan, PlanBuilder
from harness.planners.agent import (
    MAX_TURNS,
    SYSTEM_PROMPT,
    AgentPlanningError,
    _tool_definitions,
    _ToolExecutor,
)

ENV_BASE_URL = "PLANNER_BASE_URL"
ENV_MODEL = "PLANNER_MODEL"
ENV_API_KEY = "PLANNER_API_KEY"
ENV_TIMEOUT = "PLANNER_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_SECONDS = 90.0


def _portable_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Drop JSON Schema keywords some OpenAI-compatible providers reject (Gemini rejects
    ``additionalProperties``). Arguments are validated by the harness itself, so nothing is lost."""
    out = {k: v for k, v in schema.items() if k != "additionalProperties"}
    if "properties" in out:
        out["properties"] = {name: _portable_schema(prop) for name, prop in out["properties"].items()}
    return out


def _openai_tools(required_stages: list[str], block_names: list[str]) -> list[dict[str, Any]]:
    tools = []
    for tool in _tool_definitions(required_stages, block_names):
        function: dict[str, Any] = {"name": tool["name"], "description": tool["description"]}
        # Gemini rejects an object schema with no properties; a tool without arguments omits it.
        if tool["input_schema"].get("properties"):
            function["parameters"] = _portable_schema(tool["input_schema"])
        tools.append({"type": "function", "function": function})
    return tools


def _as_dict(message: Any) -> dict[str, Any]:
    # model_dump keeps provider extras (e.g. Gemini thought signatures on tool calls), which must be
    # sent back unchanged on the next turn.
    if hasattr(message, "model_dump"):
        return message.model_dump(exclude_none=True)
    return dict(message)


def read_config() -> tuple[str, str, str]:
    values = {name: os.environ.get(name, "").strip() for name in (ENV_BASE_URL, ENV_MODEL, ENV_API_KEY)}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise AgentPlanningError(f"openai planner needs environment variables: {', '.join(missing)}")
    return values[ENV_BASE_URL], values[ENV_MODEL], values[ENV_API_KEY]


def plan_with_openai_compatible(
    contract: Contract, catalog: Catalog, client: Any = None, model: str | None = None
) -> Plan:
    """Run the agent loop over the chat completions API. ``client`` is injectable for tests."""
    if client is None:
        from openai import OpenAI  # optional dependency: pip install 'data-contract-harness[openai]'

        base_url, model, api_key = read_config()
        timeout = float(os.environ.get(ENV_TIMEOUT) or DEFAULT_TIMEOUT_SECONDS)
        client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=2)
    if not model:
        raise AgentPlanningError("a model name is required")

    builder = PlanBuilder(contract, catalog, planner=f"agent:{model}")
    executor = _ToolExecutor(builder)
    block_names = sorted(catalog.blocks)
    tools = _openai_tools(builder.required_stages, block_names)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Contract (normalized):\n{json.dumps(contract.to_dict(), indent=1)}\n\n"
                f"Required stages, in order: {', '.join(builder.required_stages)}"
            ),
        },
    ]

    for turn in range(1, MAX_TURNS + 1):
        started = time.monotonic()
        try:
            response = client.chat.completions.create(model=model, messages=messages, tools=tools)
        except Exception as e:  # surface the provider's message; SDK errors hide it in .body
            body = getattr(e, "body", None)
            if body is None:
                raise
            raise AgentPlanningError(f"{model} request failed: {type(e).__name__}: {json.dumps(body)}") from e
        choice = response.choices[0]
        if choice.finish_reason == "length":
            raise AgentPlanningError("model response hit the token limit")
        if choice.finish_reason == "content_filter":
            raise AgentPlanningError("model response was blocked by the provider's content filter")
        message = choice.message
        messages.append(_as_dict(message))

        tool_calls = message.tool_calls or []
        called = ", ".join(c.function.name for c in tool_calls) or "no tool calls"
        print(f"[planner] {contract.name} turn {turn}: {called} ({time.monotonic() - started:.1f}s)", file=sys.stderr)
        if not tool_calls:
            if executor.finalized:
                return builder.plan
            messages.append({"role": "user", "content": "The plan is not finalized yet. Call finalize_plan."})
            continue

        for call in tool_calls:
            try:
                args = json.loads(call.function.arguments or "{}")
                if not isinstance(args, dict):
                    raise ValueError("arguments must be a JSON object")
            except ValueError as e:
                text = f"error: invalid JSON arguments: {e}"
            else:
                text, _ = executor.run(call.function.name, args)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": text})

    raise AgentPlanningError(f"agent did not finalize a plan within {MAX_TURNS} turns")
