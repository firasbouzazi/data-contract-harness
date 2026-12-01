"""The agent loop, driven by a scripted fake client (no network, no API key)."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from harness.planners.agent import AgentPlanningError, plan_with_agent
from harness.validators import validate_plan


def _tool(name: str, call_id: str, **args):
    return SimpleNamespace(type="tool_use", name=name, id=call_id, input=args)


def _response(*content, stop_reason="tool_use"):
    return SimpleNamespace(content=list(content), stop_reason=stop_reason, stop_details=None)


def _text(text: str):
    return SimpleNamespace(type="text", text=text)


class FakeClient:
    """Plays back scripted responses and records every request."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))  # the loop mutates messages in place
        return self._responses.pop(0)


def _tool_results(request):
    return [b for b in request["messages"][-1]["content"] if isinstance(b, dict) and b["type"] == "tool_result"]


ORDERS_SELECTIONS = {
    "ingest": "ingest_autoloader",
    "transform": "transform_auto_cdc_scd2",
    "privacy": "privacy_masking",
    "quality": "quality_expectations",
    "post_check": "post_check_unique_current",
    "orchestrate": "orchestrate_triggered_job",
}


def test_agent_builds_a_valid_plan_and_recovers_from_a_bad_choice(make_contract, catalog):
    contract = make_contract()
    script = [
        _response(_tool("list_candidates", "t1", stage="ingest")),
        # Infeasible: files cannot be ingested with Zerobus. The harness must refuse.
        _response(_tool("select_block", "t2", stage="ingest", block="ingest_zerobus", reason="lowest latency")),
        _response(
            *[
                _tool("select_block", f"s{i}", stage=stage, block=block, reason=f"contract needs {stage}")
                for i, (stage, block) in enumerate(ORDERS_SELECTIONS.items())
            ]
        ),
        _response(_tool("finalize_plan", "f1")),
        _response(_text("Plan: Auto Loader -> SCD2 -> hourly job."), stop_reason="end_turn"),
    ]
    client = FakeClient(script)

    plan = plan_with_agent(contract, catalog, client=client)

    assert {s: sel.block for s, sel in plan.selections.items()} == ORDERS_SELECTIONS
    assert plan.planner == "agent:claude-opus-5-5"
    assert validate_plan(contract, catalog, plan) == []

    [candidates] = _tool_results(client.requests[1])
    assert '"default": "ingest_autoloader"' in candidates["content"]
    assert "ingest_zerobus" in candidates["content"]  # listed under rejected, with the reason
    [rejected] = _tool_results(client.requests[2])
    assert rejected["is_error"] is True
    assert "cannot be used for ingest" in rejected["content"]
    [finalized] = _tool_results(client.requests[4])
    assert finalized == {"type": "tool_result", "tool_use_id": "f1", "content": "ok", "is_error": False}

    first = client.requests[0]
    assert first["model"] == "claude-opus-5-5"
    assert first["fallbacks"] == "default"
    assert all(tool["strict"] for tool in first["tools"])
    stage_enum = first["tools"][0]["input_schema"]["properties"]["stage"]["enum"]
    assert stage_enum == list(ORDERS_SELECTIONS)


def test_agent_must_finalize_before_stopping(make_contract, catalog):
    contract = make_contract()
    client = FakeClient(
        [
            _response(_text("I think we are done."), stop_reason="end_turn"),
            _response(_tool("finalize_plan", "f1")),
        ]
        + [_response(_text("giving up"), stop_reason="end_turn")] * 30
    )
    with pytest.raises(AgentPlanningError, match="did not finalize"):
        plan_with_agent(contract, catalog, client=client)
    nudge = client.requests[1]["messages"][-1]
    assert nudge == {"role": "user", "content": "The plan is not finalized yet. Call finalize_plan."}
    [result] = _tool_results(client.requests[2])
    assert result["is_error"] is True
    assert "has no block" in result["content"]


def test_agent_can_report_infeasible_stage(make_contract, catalog):
    contract = make_contract({"schedule": None, "freshness": "10s"})
    selections = {k: v for k, v in ORDERS_SELECTIONS.items() if k != "ingest"}
    selections["orchestrate"] = "orchestrate_continuous"
    client = FakeClient(
        [
            _response(
                _tool(
                    "report_infeasible",
                    "r1",
                    stage="ingest",
                    explanation="Auto Loader cannot reach 10s freshness",
                    suggested_contract_change="set source.kind: event_push so Zerobus can be used",
                ),
                *[
                    _tool("select_block", f"s{i}", stage=s, block=b, reason="fits")
                    for i, (s, b) in enumerate(selections.items())
                ],
                _tool("finalize_plan", "f1"),
            ),
            _response(_text("ingest is infeasible"), stop_reason="end_turn"),
        ]
    )
    plan = plan_with_agent(contract, catalog, client=client)
    assert [i.suggested_contract_change for i in plan.infeasible] == [
        "set source.kind: event_push so Zerobus can be used"
    ]


def test_refusal_stops_planning(make_contract, catalog):
    client = FakeClient([_response(stop_reason="refusal")])
    with pytest.raises(AgentPlanningError, match="refused"):
        plan_with_agent(make_contract(), catalog, client=client)
