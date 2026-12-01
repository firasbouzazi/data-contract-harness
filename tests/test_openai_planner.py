"""The OpenAI-compatible planner (Gemini, Groq, ...), driven by a scripted fake client."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from harness.planners.agent import AgentPlanningError
from harness.planners.openai_compat import plan_with_openai_compatible, read_config
from harness.validators import validate_plan
from tests.test_agent import ORDERS_SELECTIONS

MODEL = "gemini-flash-latest"


class _Message(SimpleNamespace):
    def model_dump(self, exclude_none: bool = True):
        data = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            data["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.function.name, "arguments": c.function.arguments},
                    # Provider extras (Gemini thought signatures) must survive the round trip.
                    "extra_content": {"google": {"thought_signature": f"sig-{c.id}"}},
                }
                for c in self.tool_calls
            ]
        return data


def _call(name: str, call_id: str, arguments: str | None = None, **args):
    raw = arguments if arguments is not None else json.dumps(args)
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=raw))


def _response(*calls, content=None, finish_reason="tool_calls"):
    message = _Message(content=content, tool_calls=list(calls) or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


class FakeOpenAI:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        return self._responses.pop(0)


def _tool_messages(request):
    return [m for m in request["messages"] if m.get("role") == "tool"]


def test_plans_orders_and_recovers_from_bad_arguments(make_contract, catalog):
    contract = make_contract()
    client = FakeOpenAI(
        [
            _response(_call("select_block", "bad-json", arguments="{not json")),
            _response(_call("select_block", "c0", stage="ingest", block="ingest_zerobus", reason="fast")),
            _response(
                *[
                    _call("select_block", f"s{i}", stage=s, block=b, reason=f"contract needs {s}")
                    for i, (s, b) in enumerate(ORDERS_SELECTIONS.items())
                ],
                _call("finalize_plan", "f1"),
            ),
            _response(content="Auto Loader, SCD2, hourly job.", finish_reason="stop"),
        ]
    )

    plan = plan_with_openai_compatible(contract, catalog, client=client, model=MODEL)

    assert {s: sel.block for s, sel in plan.selections.items()} == ORDERS_SELECTIONS
    assert plan.planner == f"agent:{MODEL}"
    assert validate_plan(contract, catalog, plan) == []

    first = client.requests[0]
    assert first["model"] == MODEL
    assert first["messages"][0]["role"] == "system"
    assert [t["function"]["name"] for t in first["tools"]] == [
        "list_candidates",
        "select_block",
        "report_infeasible",
        "finalize_plan",
    ]
    assert first["tools"][1]["function"]["parameters"]["properties"]["stage"]["enum"] == list(ORDERS_SELECTIONS)

    assert _tool_messages(client.requests[1])[-1]["content"].startswith("error: invalid JSON arguments")
    assert "cannot be used for ingest" in _tool_messages(client.requests[2])[-1]["content"]
    last = client.requests[3]
    assert _tool_messages(last)[-1] == {"role": "tool", "tool_call_id": "f1", "content": "ok"}
    assistant_turns = [m for m in last["messages"] if m["role"] == "assistant"]
    assert assistant_turns[0]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig-bad-json"}}


def test_must_finalize_before_stopping(make_contract, catalog):
    client = FakeOpenAI([_response(content="done", finish_reason="stop")] * 30)
    with pytest.raises(AgentPlanningError, match="did not finalize"):
        plan_with_openai_compatible(make_contract(), catalog, client=client, model=MODEL)
    assert client.requests[1]["messages"][-1] == {
        "role": "user",
        "content": "The plan is not finalized yet. Call finalize_plan.",
    }


@pytest.mark.parametrize(("finish_reason", "match"), [("length", "token limit"), ("content_filter", "blocked")])
def test_truncated_or_blocked_responses_stop_planning(make_contract, catalog, finish_reason, match):
    client = FakeOpenAI([_response(content="", finish_reason=finish_reason)])
    with pytest.raises(AgentPlanningError, match=match):
        plan_with_openai_compatible(make_contract(), catalog, client=client, model=MODEL)


def test_config_reports_missing_variables(monkeypatch):
    monkeypatch.setenv("PLANNER_BASE_URL", "https://example.invalid/v1/")
    monkeypatch.delenv("PLANNER_MODEL", raising=False)
    monkeypatch.setenv("PLANNER_API_KEY", "  ")
    with pytest.raises(AgentPlanningError, match="PLANNER_MODEL, PLANNER_API_KEY"):
        read_config()


def test_tool_schemas_are_portable(make_contract, catalog):
    client = FakeOpenAI([_response(content="", finish_reason="length")])
    with pytest.raises(AgentPlanningError):
        plan_with_openai_compatible(make_contract(), catalog, client=client, model=MODEL)
    tools = {t["function"]["name"]: t["function"] for t in client.requests[0]["tools"]}
    assert "parameters" not in tools["finalize_plan"]
    assert "additionalProperties" not in json.dumps(client.requests[0]["tools"])


class _ProviderError(Exception):
    body = {"error": {"code": 400, "message": "properties: should be non-empty for OBJECT type"}}


def test_provider_error_message_is_surfaced(make_contract, catalog):
    client = FakeOpenAI([])
    client.chat.completions.create = lambda **_: (_ for _ in ()).throw(_ProviderError("400"))
    with pytest.raises(AgentPlanningError, match="should be non-empty for OBJECT type"):
        plan_with_openai_compatible(make_contract(), catalog, client=client, model=MODEL)
